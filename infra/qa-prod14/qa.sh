#!/usr/bin/env bash
# PROD-14 PR 4.3 — Orquestación del entorno descartable `prod14-qa`.
#
#   bash infra/qa-prod14/qa.sh images            # capa QA fiscal sobre mirubro-api:<sha12>
#   bash infra/qa-prod14/qa.sh up                # runtime + migraciones + servicios
#   bash infra/qa-prod14/qa.sh fresh             # bases limpias + semilla + agente + C vinculado
#   bash infra/qa-prod14/qa.sh flags <etapa>     # off | whatsapp | consulta | ejecucion | todo (solo este entorno)
#   bash infra/qa-prod14/qa.sh shell-script <f>  # driver/<f> dentro de manage.py shell (QA_MON_STAGE pasa)
#   bash infra/qa-prod14/qa.sh driver <script>   # corre driver/<script> en la red interna
#   bash infra/qa-prod14/qa.sh manage <args>     # manage.py de Mi Rubro (one-shot)
#   bash infra/qa-prod14/qa.sh psql-mr|psql-bot [-c SQL]
#   bash infra/qa-prod14/qa.sh down              # baja y BORRA volúmenes (descartable)
#
# Variables: MR_SHA (default ef1cd6ab9032), BOT_SHA (default 501b0aa43198).
set -euo pipefail
export MSYS_NO_PATHCONV=1
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"
MR_SHA="${MR_SHA:-ef1cd6ab9032}"
BOT_SHA="${BOT_SHA:-501b0aa43198}"
export MR_IMAGE="mirubro-api:${MR_SHA}-qa-parche-fiscal"
export BOT_IMAGE="agenterecep:${BOT_SHA}"
export BOT_MIGRATE_IMAGE="agenterecep-migrate:${BOT_SHA}"
dc() { docker compose -f docker-compose.yml "$@"; }

flags() {
  local mr="$HERE/.runtime/overrides.env" bot="$HERE/.runtime/overrides-bot.env"
  : > "$mr"; : > "$bot"
  case "$1" in
    off) ;;
    consulta)  # sobre las de WhatsApp: privacidad solo consulta/simulación
      printf 'WHATSAPP_EMBEDDED_SIGNUP_ENABLED=true\nMETA_DATA_CALLBACKS_ENABLED=true\nWHATSAPP_OPS_ALERTS_ENABLED=true\n' >> "$mr"
      echo 'WHATSAPP_PRIVACY_REMOTE_ENABLED=true' >> "$mr"
      echo 'MIRUBRO_PRIVACY_ENABLED=true' >> "$bot" ;;
    ejecucion)  # sobre las de WhatsApp: privacidad con ejecución destructiva (datos ficticios)
      printf 'WHATSAPP_EMBEDDED_SIGNUP_ENABLED=true\nMETA_DATA_CALLBACKS_ENABLED=true\nWHATSAPP_OPS_ALERTS_ENABLED=true\n' >> "$mr"
      printf 'WHATSAPP_PRIVACY_REMOTE_ENABLED=true\nWHATSAPP_PRIVACY_DELETION_EXECUTION_ENABLED=true\n' >> "$mr"
      printf 'MIRUBRO_PRIVACY_ENABLED=true\nMIRUBRO_PRIVACY_ERASURE_EXECUTION_ENABLED=true\n' >> "$bot" ;;
    whatsapp)  # alta/desconexión/callbacks/alertas, sin privacidad
      printf 'WHATSAPP_EMBEDDED_SIGNUP_ENABLED=true\nMETA_DATA_CALLBACKS_ENABLED=true\nWHATSAPP_OPS_ALERTS_ENABLED=true\n' >> "$mr" ;;
    todo)
      printf 'WHATSAPP_EMBEDDED_SIGNUP_ENABLED=true\nMETA_DATA_CALLBACKS_ENABLED=true\nWHATSAPP_OPS_ALERTS_ENABLED=true\n' >> "$mr"
      printf 'WHATSAPP_PRIVACY_REMOTE_ENABLED=true\nWHATSAPP_PRIVACY_DELETION_EXECUTION_ENABLED=true\n' >> "$mr"
      printf 'MIRUBRO_PRIVACY_ENABLED=true\nMIRUBRO_PRIVACY_ERASURE_EXECUTION_ENABLED=true\n' >> "$bot" ;;
    *) echo "etapa desconocida: $1" >&2; exit 2 ;;
  esac
  echo "banderas ($1) — Mi Rubro:"; cat "$mr"; echo "bot:"; cat "$bot"
  dc up -d --force-recreate mr-api mr-worker mr-beat bot >/dev/null
}

case "${1:-}" in
  images)
    docker image inspect "mirubro-api:$MR_SHA" >/dev/null
    docker build -f patches/Dockerfile.qa-fiscal --build-arg "BASE=mirubro-api:$MR_SHA" -t "$MR_IMAGE" patches ;;
  fresh)  # bases nuevas (solo las de este proyecto descartable) + mundo ficticio + C vinculado (plataforma)
    dc stop mr-api mr-worker mr-beat bot >/dev/null
    dc rm -sf mr-postgres bot-postgres >/dev/null
    docker volume rm prod14-qa_mr-pgdata prod14-qa_bot-pgdata >/dev/null
    dc restart mock redis >/dev/null
    dc up -d --wait mr-postgres bot-postgres
    dc run --rm bot-migrate | tail -1
    dc run --rm mr-migrate | tail -1
    dc up -d mr-api mr-worker mr-beat bot
    bash "$HERE/qa.sh" shell-script seed_world.py | tail -1
    set -a; . "$HERE/.runtime/secrets.env"; set +a
    dc run --rm --no-deps -e AGENT_PROVISION_SECRET="$QA_AGENT_SECRET" --entrypoint python mr-api manage.py \
      provision_agent --external-id qa-recepcionista --name 'Recepcionista QA' --key-id qa-agent-k1 | grep -v WARNING
    dc run --rm --no-deps -e WHATSAPP_PROVISION_TOKEN=qa-token-platform-c-00000000000000000003 --entrypoint python mr-api \
      manage.py provision_agent --external-id qa-recepcionista --business-id 3 --phone-number-id 820000000000003 \
      --waba-id 810000000000003 --create-whatsapp-authorization --platform-whatsapp-authorization \
      --actor-email qa-superadmin@qa.test | grep -v WARNING ;;
  up)
    bash gen-runtime.sh
    mkdir -p .runtime/backups .runtime/evidence; touch .runtime/overrides.env .runtime/overrides-bot.env
    dc up -d mr-postgres bot-postgres redis mailpit mock edge
    dc run --rm bot-migrate
    dc run --rm mr-migrate
    dc up -d mr-api mr-worker mr-beat bot
    dc ps ;;
  flags) flags "${2:?etapa}" ;;
  driver) shift; dc run --rm driver "$@" ;;
  manage) shift; dc run --rm --no-deps -v "$HERE/.runtime:/runtime" --entrypoint python mr-api manage.py "$@" ;;
  shell-script)  # manage.py shell con driver/<script>
    dc run --rm --no-deps -e QA_MON_STAGE="${QA_MON_STAGE:-}" -v "$HERE/driver:/driver:ro" -v "$HERE/.runtime:/runtime" --entrypoint python mr-api \
      manage.py shell -c "exec(open('/driver/$2').read())" ;;
  psql-mr) shift; dc exec -T mr-postgres psql -U mirubro -d mirubro -v ON_ERROR_STOP=1 "$@" ;;
  psql-bot) shift; dc exec -T bot-postgres psql -U recepcionista -d recepcionista -v ON_ERROR_STOP=1 "$@" ;;
  logs) shift; dc logs --no-color "$@" ;;
  dc) shift; dc "$@" ;;
  down) dc --profile migrate --profile driver down -v --remove-orphans ;;
  *) sed -n 2,13p "$0"; exit 2 ;;
esac
