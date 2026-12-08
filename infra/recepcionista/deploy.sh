#!/usr/bin/env bash
# PROD-13B — Despliegue stop-first del recepcionista (una sola instancia).
#
#   bash infra/recepcionista/deploy.sh deploy <sha12>   imagen nueva (stop-first)
#   bash infra/recepcionista/deploy.sh status           qué corre y qué versión
#   bash infra/recepcionista/deploy.sh mirubro-ca-bundle [imagen-api-mirubro]
#   bash infra/recepcionista/deploy.sh check-secrets    solo la verificación de secretos (13D)
#   bash infra/recepcionista/deploy.sh restart          stop-first con la MISMA imagen
#                                                       (tras rotar un secreto del .env)
#   bash infra/recepcionista/deploy.sh stop             detiene el bot (restauración, 13E)
#
# deploy:
#   0. Verifica: tag sha12, imágenes LOCALES agenterecep[-migrate]:<sha12> del
#      mismo commit (nunca pull ni latest), env/tls presentes, red de Mi Rubro,
#      secretos (check-secrets, PROD-13D) y `compose config`.
#   1. PostgreSQL propio y TLS interno arriba y sanos (no se recrean si no
#      cambiaron).
#   1b. PROD-13E.1: si la base del bot es una restauración (backup.sh
#      restore-state): `restored` → no arranca nada (falta reconcile-apply);
#      `reconciled` → el bot SOLO arranca en cuarentena
#      (restore-quarantine.override.yml, verificado en `compose config` antes de
#      detener nada y en el contenedor después) hasta `backup.sh restore-release`.
#   2. STOP-FIRST: SIGTERM al bot actual (drenaje ≤ 40 s), se elimina, y se
#      comprueba que no quede ninguno corriendo.
#   2b. PROD-13E: backup pre-deploy (backup.sh data pre-deploy-<sha12>) con el
#      bot ya detenido: Mi Rubro + bot cifrados, verificables, antes de migrar.
#      Si falla, el bot queda DETENIDO y nada migra. Solo se omite con
#      RECEPCIONISTA_PREDEPLOY_BACKUP=skip (queda registrado en .deployed).
#   3. Migraciones de la versión nueva, una vez. Si fallan: el bot queda
#      DETENIDO (exit 1) y nada nuevo arranca. Prisma bloquea migraciones
#      fallidas: ver runbook antes de reintentar o volver atrás.
#   4. Arranca la versión nueva y espera healthy.
#   5. Verifica exactamente 1 contenedor del bot corriendo, con la imagen nueva,
#      que el proyecto no publique nada fuera de 127.0.0.1 (PROD-13C: solo
#      el webhook en loopback, para el nginx del host) y que el bot no esté en
#      ninguna red con salida a Internet (PROD-13D: solo por el egress).
# Un lock (mkdir atómico) impide dos despliegues simultáneos.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_ENV="${RECEPCIONISTA_COMPOSE_ENV:-$HERE/compose.env}"
PROJECT=mirubro-recepcionista
BOT=recepcionista
LABEL=com.mirubro.recepcionista.role=bot
LOCK="$HERE/.deploy.lock"

log() { echo "recepcionista-deploy: $*" >&2; }
die() { log "ERROR: $*"; exit 1; }

# RECEPCIONISTA_COMPOSE_OVERRIDES: overrides extra separados por ':' (opcional;
# p. ej. el de validación sin salida a Internet)
compose() {
  local files=(-f "$HERE/docker-compose.yml") extra
  if [ -n "${RECEPCIONISTA_COMPOSE_OVERRIDES:-}" ]; then
    IFS=':' read -r -a extra <<< "$RECEPCIONISTA_COMPOSE_OVERRIDES"
    for f in "${extra[@]}"; do files+=(-f "$f"); done
  fi
  docker compose -p "$PROJECT" --env-file "$COMPOSE_ENV" "${files[@]}" "$@"
}

running_bots() { # ids de contenedores del bot corriendo (cualquier proyecto)
  docker ps -q --filter "label=$LABEL"
}

# PROD-13C: el único puerto publicado del proyecto es el webhook, en loopback
assert_loopback_only() {
  local bad
  bad="$(docker ps --filter "label=com.docker.compose.project=$PROJECT" \
    --format '{{.Names}} {{.Ports}}' | tr ',' '\n' | grep -- '->' \
    | grep -vE '^( *|[^ ]+ +)127\.0\.0\.1:[0-9]+->' || true)"
  [ -z "$bad" ] || die "puerto publicado fuera de loopback: $bad"
}

# ── PROD-13D: verificación de secretos ─────────────────────────────────────
# Lee los archivos sin evaluarlos (nunca `source`) y NUNCA imprime un valor:
# los errores nombran archivo, variable y regla. Sale con error ante el primer
# grupo de problemas. No usa Docker: corre igual en el servidor y en una
# copia para validar.

# Valor de KEY en un archivo env (última definición, como docker compose)
env_get() { awk -v k="$2" 'index($0, k "=") == 1 { v = substr($0, length(k) + 2) } END { print v }' "$1"; }
env_has() { grep -q "^$2=" "$1"; }

secret_problems=()
problem() { secret_problems+=("$*"); }

check_mode() { # archivo modos-permitidos...
  local f="$1" mode owner; shift
  [ -L "$f" ] && { problem "$f es un enlace simbólico (debe ser un archivo propio)"; return; }
  mode="$(stat -c '%a' "$f")"; owner="$(stat -c '%u' "$f")"
  [[ " $* " == *" $mode "* ]] || problem "$f tiene permisos $mode (permitido: $*)"
  # Dueño: quien despliega o root (los .key: el uid de Caddy, = quien corrió gen-internal-tls.sh)
  [ "$owner" = "$(id -u)" ] || [ "$owner" = 0 ] || problem "$f pertenece al uid $owner (ni a $(id -u) ni a root)"
}

check_secrets() {
  local env="$HERE/recepcionista.env" pg="$HERE/recepcionista-postgres.env" tls="$HERE/tls"
  local f k v
  secret_problems=()
  for f in "$env" "$pg" "$COMPOSE_ENV" "$tls/ca.crt" "$tls/recepcionista.crt" "$tls/recepcionista.key" \
    "$tls/mirubro-api.crt" "$tls/mirubro-api.key"; do
    [ -f "$f" ] || problem "falta $f"
  done
  [ ${#secret_problems[@]} = 0 ] || { printf 'recepcionista-deploy: SECRETO: %s\n' "${secret_problems[@]}" >&2; die "check-secrets: ${#secret_problems[@]} problema(s)"; }

  # 1. Permisos. Git Bash/Windows no tiene modos POSIX: ahí solo se avisa
  case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*) log "AVISO: $(uname -s) sin permisos POSIX; permisos NO verificados (en Linux sí)" ;;
    *)
      for f in "$env" "$pg" "$tls/recepcionista.key" "$tls/mirubro-api.key"; do check_mode "$f" 600 400; done
      [ ! -e "$HERE/backup-keys/signer.key" ] || check_mode "$HERE/backup-keys/signer.key" 600 400
      check_mode "$COMPOSE_ENV" 600 400 640 644
      for f in "$tls/ca.crt" "$tls/recepcionista.crt" "$tls/mirubro-api.crt"; do check_mode "$f" 644 444 640; done
      check_mode "$tls" 700 750 755
      ;;
  esac

  # 2. La clave de la CA interna NUNCA en el servidor: ningún otro archivo con
  #    clave privada en el directorio de despliegue. Excepción (13E.1): la clave
  #    de FIRMA de backups (EC, solo firma; las de descifrado viven en la bóveda)
  while IFS= read -r f; do
    if [ "$f" = "$HERE/backup-keys/signer.key" ]; then
      openssl pkey -in "$f" -passin pass: -noout -text 2>/dev/null | grep -q 'ASN1 OID: prime256v1' \
        || problem "backup-keys/signer.key no es una clave de firma EC P-256 (¿clave de descifrado en el servidor?)"
      continue
    fi
    case "$f" in "$tls/recepcionista.key"|"$tls/mirubro-api.key") ;; *) problem "clave privada fuera de lugar: $f (¿ca.key? guardarla fuera del servidor)" ;; esac
  done < <(grep -rlIE --exclude-dir=.git -e '-----BEGIN [A-Z ]*PRIVATE KEY-----' "$HERE" 2>/dev/null || true)
  [ ! -e "$tls/ca.key" ] || problem "$tls/ca.key presente: la clave de la CA vive fuera del servidor"

  # 3. Certificados: emitidos por la CA interna, con su clave, no vencidos en 30 días
  if command -v openssl >/dev/null 2>&1; then
    for k in recepcionista mirubro-api; do
      openssl verify -CAfile "$tls/ca.crt" "$tls/$k.crt" >/dev/null 2>&1 || problem "tls/$k.crt no lo firmó tls/ca.crt"
      openssl x509 -checkend 2592000 -noout -in "$tls/$k.crt" >/dev/null 2>&1 || problem "tls/$k.crt vence en menos de 30 días"
      [ "$(openssl x509 -in "$tls/$k.crt" -noout -pubkey 2>/dev/null | openssl sha256)" = \
        "$(openssl pkey -in "$tls/$k.key" -pubout 2>/dev/null | openssl sha256)" ] || problem "tls/$k.key no corresponde a tls/$k.crt"
    done
    openssl x509 -in "$tls/ca.crt" -noout -text 2>/dev/null | grep -q 'Permitted:' \
      || problem "tls/ca.crt sin nameConstraints (usar gen-internal-tls.sh)"
  else
    log "AVISO: sin openssl en el host; certificados NO verificados"
  fi

  # 4. Formato de los archivos env: sin CRLF (el \r quedaría en el valor) ni placeholders <...>
  for f in "$env" "$pg" "$COMPOSE_ENV"; do
    [ "$(tr -dc '\r' < "$f" | wc -c)" -eq 0 ] || problem "$(basename "$f") tiene finales de línea CRLF"
    v="$(grep -E '^[A-Za-z_][A-Za-z0-9_]*=.*<[^<>]*>' "$f" | cut -d= -f1 | paste -sd, - || true)"
    [ -z "$v" ] || problem "$(basename "$f"): placeholder <...> sin reemplazar en $v"
  done
  # compose.env no lleva secretos (sus valores aparecen en `compose config`)
  v="$(grep -E '^[A-Za-z_]*(SECRET|TOKEN|PASSWORD|API_KEY|_KEY)[A-Za-z0-9_]*=' "$COMPOSE_ENV" | cut -d= -f1 | paste -sd, - || true)"
  [ -z "$v" ] || problem "compose.env no debe tener secretos: $v (van en recepcionista.env)"

  # 5. recepcionista.env: obligatorios, prohibidos y fuerza
  for k in DATABASE_URL WHATSAPP_APP_SECRET WHATSAPP_VERIFY_TOKEN OPENAI_API_KEY MIRUBRO_BASE_URL; do
    [ -n "$(env_get "$env" "$k")" ] || problem "recepcionista.env: falta $k"
  done
  # Tokens de WhatsApp: son por comercio y los entrega Mi Rubro cifrados
  # (WhatsAppAuthorization), nunca en un archivo. Lo demás lo fija el compose
  for k in WHATSAPP_ACCESS_TOKEN OPENAI_BASE_URL NODE_ENV NODE_OPTIONS NODE_TLS_REJECT_UNAUTHORIZED NODE_EXTRA_CA_CERTS BOT_ENABLED; do
    ! env_has "$env" "$k" || problem "recepcionista.env: $k no debe definirse"
  done
  v="$(env_get "$env" WHATSAPP_VERIFY_TOKEN)"
  [ "${#v}" -ge 32 ] || problem "recepcionista.env: WHATSAPP_VERIFY_TOKEN < 32 caracteres"
  for k in MIRUBRO_AGENT_SECRET MIRUBRO_INBOUND_SECRET MIRUBRO_CONVERSATION_ID_KEY; do
    v="$(env_get "$env" "$k")"
    [ -z "$v" ] || [ "${#v}" -ge 32 ] || problem "recepcionista.env: $k < 32 caracteres"
  done
  v="$(env_get "$env" MIRUBRO_AGENT_SECRET)"
  [ -z "$v" ] || [ "$v" != "$(env_get "$env" MIRUBRO_INBOUND_SECRET)" ] \
    || problem "recepcionista.env: MIRUBRO_INBOUND_SECRET igual a MIRUBRO_AGENT_SECRET (cada sentido su credencial)"
  [[ "$(env_get "$env" MIRUBRO_BASE_URL)" == https://* ]] || problem "recepcionista.env: MIRUBRO_BASE_URL no es https"

  # 6. Base de datos: la URL del bot usa el rol de la app (no el superusuario)
  #    con la contraseña de recepcionista-postgres.env
  local url db_user db_pass
  url="$(env_get "$env" DATABASE_URL)"
  db_user="$(env_get "$pg" RECEPCIONISTA_DB_USER)"; db_pass="$(env_get "$pg" RECEPCIONISTA_DB_PASSWORD)"
  [[ "$url" == "postgresql://$db_user:$db_pass@recepcionista-postgres:5432/"* ]] \
    || problem "DATABASE_URL no coincide con RECEPCIONISTA_DB_USER/PASSWORD @recepcionista-postgres:5432"
  [ "$db_user" != "$(env_get "$pg" POSTGRES_USER)" ] || problem "recepcionista-postgres.env: el rol de la app es el superusuario"
  for k in POSTGRES_PASSWORD RECEPCIONISTA_DB_PASSWORD; do
    v="$(env_get "$pg" "$k")"; [ "${#v}" -ge 24 ] || problem "recepcionista-postgres.env: $k < 24 caracteres"
  done
  [ "$(env_get "$pg" POSTGRES_PASSWORD)" != "$db_pass" ] || problem "recepcionista-postgres.env: misma contraseña para admin y app"

  # 7. Coherencia con Mi Rubro (si su .env está en este host): misma app de
  #    Meta y misma credencial del sentido Mi Rubro → bot
  local mr="${RECEPCIONISTA_MIRUBRO_ENV:-$HERE/../../services/api/.env}"
  if [ -f "$mr" ]; then
    v="$(env_get "$mr" WHATSAPP_APP_SECRET)"
    [ -z "$v" ] || [ "$v" = "$(env_get "$env" WHATSAPP_APP_SECRET)" ] || problem "WHATSAPP_APP_SECRET distinto en Mi Rubro y en el bot (una sola app de Meta)"
    if [ "$(env_get "$mr" AGENT_TAKEOVER_ENABLED | tr '[:upper:]' '[:lower:]')" = true ]; then
      [ "$(env_get "$mr" AGENT_TAKEOVER_KEY_ID)" = "$(env_get "$env" MIRUBRO_INBOUND_KEY_ID)" ] \
        && [ "$(env_get "$mr" AGENT_TAKEOVER_SECRET)" = "$(env_get "$env" MIRUBRO_INBOUND_SECRET)" ] \
        || problem "AGENT_TAKEOVER_KEY_ID/SECRET de Mi Rubro ≠ MIRUBRO_INBOUND_KEY_ID/SECRET del bot"
    fi
  else
    log "AVISO: sin $mr; coherencia con Mi Rubro NO verificada (RECEPCIONISTA_MIRUBRO_ENV)"
  fi

  # 8. Nada de esto versionado
  if git -C "$HERE" rev-parse --git-dir >/dev/null 2>&1; then
    for f in "$env" "$pg" "$COMPOSE_ENV" "$tls"/*; do
      ! git -C "$HERE" ls-files --error-unmatch "$f" >/dev/null 2>&1 || problem "$f está versionado en git"
    done
  fi
  unset url db_pass v

  if [ ${#secret_problems[@]} -gt 0 ]; then
    printf 'recepcionista-deploy: SECRETO: %s\n' "${secret_problems[@]}" >&2
    die "check-secrets: ${#secret_problems[@]} problema(s); nada se desplegó"
  fi
  log "check-secrets: OK"
}

# Mismo tag que corre ahora: para que el bot lea un .env con un secreto rotado
restart() {
  local current
  current="$(docker container inspect -f '{{.Config.Image}}' mirubro-recepcionista 2>/dev/null)" \
    || die "no hay bot desplegado (usar deploy <sha12>)"
  [[ "$current" =~ ^agenterecep:([0-9a-f]{12})$ ]] || die "imagen inesperada: $current"
  deploy "${BASH_REMATCH[1]}"
}

# PROD-13D: el bot solo está en redes internas (Meta/OpenAI por el egress)
assert_bot_without_egress() {
  local net
  for net in $(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$1"); do
    [ "$(docker network inspect -f '{{.Internal}}' "$net")" = true ]       || die "el bot está en la red con salida '$net' (solo el egress puede)"
  done
}

# PROD-13E.1: los 6 interruptores de envío en false en el servicio del bot
QUARANTINE_SWITCHES='BOT_ENABLED MIRUBRO_SYNC_ENABLED MIRUBRO_AI_TELEMETRY_ENABLED AI_USAGE_METERING_ENABLED MIRUBRO_TAKEOVER_ENABLED MIRUBRO_HUMAN_MESSAGES_ENABLED'
quarantine_rendered() { # yes | no según el compose efectivo (con los overrides)
  compose config 2>/dev/null | awk -v sw="$QUARANTINE_SWITCHES" '
    BEGIN { n = split(sw, a, " "); for (i = 1; i <= n; i++) want[a[i] ":"] = 1 }
    /^[^ ]/ { top = $0 } /^  [^ ]/ { svc = $0 }
    top == "services:" && svc == "  recepcionista:" && ($1 in want) && $2 ~ /^"?false"?$/ { got[$1] = 1 }
    END { for (k in want) if (!(k in got)) { print "no"; exit } print "yes" }'
}
quarantine_running() { # el contenedor que corre tiene los 6 interruptores en false
  local envs k
  envs="$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$1")"
  for k in $QUARANTINE_SWITCHES; do grep -qx "$k=false" <<< "$envs" || return 1; done
}

restore_gate() { # → RESTORE_STATE; muere si hace falta cuarentena y no está
  RESTORE_STATE="$(bash "$HERE/backup.sh" restore-state)" || die "no se pudo leer el estado de restauración de la base del bot"
  case "$RESTORE_STATE" in
    none|released) ;;
    restored) die "la base del bot es una restauración SIN reconciliar: backup.sh reconcile + reconcile-apply antes de arrancar nada (runbook §6)" ;;
    reconciled)
      [ "$(quarantine_rendered)" = yes ] \
        || die "la base del bot es una restauración ($RESTORE_STATE): solo arranca en cuarentena (RECEPCIONISTA_COMPOSE_OVERRIDES=.../restore-quarantine.override.yml) hasta backup.sh restore-release (runbook §6)"
      log "restauración $RESTORE_STATE: despliegue EN CUARENTENA (6 interruptores en false)" ;;
    *) die "marca de restauración inválida en la base del bot ($RESTORE_STATE): revisar antes de arrancar nada" ;;
  esac
}

preflight() {
  local tag="$1"
  [[ "$tag" =~ ^[0-9a-f]{12}$ ]] || die "tag inválido '$tag' (sha12 de ops/prod-image/build.sh)"
  [ -f "$COMPOSE_ENV" ] || die "falta $COMPOSE_ENV (copiar compose.env.example)"
  for f in recepcionista.env recepcionista-postgres.env tls/ca.crt \
    tls/recepcionista.crt tls/recepcionista.key tls/mirubro-api.crt tls/mirubro-api.key; do
    [ -f "$HERE/$f" ] || die "falta $HERE/$f"
  done
  local rev_app rev_mig
  rev_app="$(docker image inspect -f '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "agenterecep:$tag" 2>/dev/null)" \
    || die "no existe la imagen local agenterecep:$tag (construir con ops/prod-image/build.sh)"
  rev_mig="$(docker image inspect -f '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "agenterecep-migrate:$tag" 2>/dev/null)" \
    || die "no existe la imagen local agenterecep-migrate:$tag"
  [ "$rev_app" = "$rev_mig" ] && [ "${rev_app:0:12}" = "$tag" ] \
    || die "las imágenes no son del commit $tag (runtime=$rev_app migrate=$rev_mig)"
  # Construidas fuera del host para el EC2 (ops/prod-image/build.sh fija linux/amd64)
  local img plat
  for img in "agenterecep:$tag" "agenterecep-migrate:$tag"; do
    plat="$(docker image inspect -f '{{.Os}}/{{.Architecture}}' "$img")"
    [ "$plat" = linux/amd64 ] || die "$img es $plat, se espera linux/amd64"
  done
  # shellcheck disable=SC1090
  local net; net="$(. "$COMPOSE_ENV"; echo "${MIRUBRO_NETWORK:-infra_default}")"
  docker network inspect "$net" >/dev/null 2>&1 \
    || die "no existe la red de Mi Rubro '$net' (¿está arriba infra/docker-compose.yml?)"
  check_secrets
  RECEPCIONISTA_TAG="$tag" compose config --quiet || die "compose config inválido"
  # PROD-13E: la configuración de backup se valida ANTES de detener nada
  case "${RECEPCIONISTA_PREDEPLOY_BACKUP:-required}" in
    required) bash "$HERE/backup.sh" check || die "backup pre-deploy no disponible (o RECEPCIONISTA_PREDEPLOY_BACKUP=skip)" ;;
    skip) log "AVISO: RECEPCIONISTA_PREDEPLOY_BACKUP=skip: se despliega SIN backup previo" ;;
    *) die "RECEPCIONISTA_PREDEPLOY_BACKUP debe ser required o skip" ;;
  esac
  # PROD-13F: con el lock de deploy ya tomado, un backup (programado) en curso
  # frena el deploy ANTES de detener nada; el programado, a su vez, cede ante
  # este lock (backup.sh scheduled)
  local bdir
  bdir="$(env_get "${RECEPCIONISTA_BACKUP_ENV:-$HERE/backup.env}" BACKUP_DIR 2>/dev/null || true)"
  [ -z "$bdir" ] || [ ! -d "$bdir/.lock" ] || die "hay un backup en curso ($bdir/.lock): reintentar el deploy cuando termine"
}

deploy() {
  local tag="${1:-}"
  [ -n "$tag" ] || die "uso: deploy.sh deploy <sha12>"
  mkdir "$LOCK" 2>/dev/null || die "hay otro despliegue en curso ($LOCK); si no, borrar el directorio"
  trap 'rmdir "$LOCK" 2>/dev/null || true' EXIT
  export RECEPCIONISTA_TAG="$tag"

  preflight "$tag"
  local previous
  previous="$(docker container inspect -f '{{.Config.Image}}' mirubro-recepcionista 2>/dev/null)" || previous=ninguna
  log "versión actual: $previous → nueva: agenterecep:$tag"

  log "1/5 PostgreSQL, TLS interno y egress"
  compose up -d --wait --wait-timeout 120 recepcionista-postgres recepcionista-tls recepcionista-egress
  restore_gate

  log "2/5 stop-first: deteniendo la versión actual"
  compose stop -t 40 "$BOT" >/dev/null 2>&1 || true
  docker rm -f mirubro-recepcionista >/dev/null 2>&1 || true
  [ -z "$(running_bots)" ] || die "sigue corriendo un bot: $(running_bots | tr '\n' ' ')"

  local backup_set=skipped
  if [ "${RECEPCIONISTA_PREDEPLOY_BACKUP:-required}" = required ]; then
    log "2b/5 backup pre-deploy (bot detenido)"
    backup_set="$(bash "$HERE/backup.sh" data "pre-deploy-$tag")" \
      || die "backup pre-deploy fallido: el bot queda DETENIDO y nada migró. Corregir y reintentar el deploy"
    bash "$HERE/backup.sh" verify "$backup_set" || die "backup pre-deploy no verificable: el bot queda DETENIDO"
  fi

  log "3/5 migraciones (prisma migrate deploy)"
  if ! compose run --rm --no-deps recepcionista-migrate; then
    die "migraciones fallidas: el bot queda DETENIDO. Ver runbook §Reversión"
  fi

  log "4/5 arrancando agenterecep:$tag"
  compose up -d --no-deps --wait --wait-timeout 120 "$BOT" \
    || die "la versión nueva no quedó healthy (docker logs mirubro-recepcionista)"

  log "5/5 verificación de instancia única"
  local ids count image
  ids="$(running_bots)"; count="$(printf '%s\n' "$ids" | grep -c . || true)"
  [ "$count" = 1 ] || die "se esperaba 1 bot corriendo, hay $count"
  image="$(docker inspect -f '{{.Config.Image}}' "$ids")"
  [ "$image" = "agenterecep:$tag" ] || die "corre $image, se esperaba agenterecep:$tag"
  assert_loopback_only
  assert_bot_without_egress "$ids"
  if [ "$RESTORE_STATE" = reconciled ]; then
    quarantine_running "$ids" || { docker stop -t 5 "$ids" >/dev/null; die "el bot arrancó SIN cuarentena sobre una restauración: detenido"; }
  fi
  echo "$tag $(date -u +%Y-%m-%dT%H:%M:%SZ) previous=$previous backup=$(basename "$backup_set")" >> "$HERE/.deployed"
  log "OK: agenterecep:$tag (única instancia, healthy). Anterior: $previous"
}

status() {
  docker ps -a --filter "label=com.docker.compose.project=$PROJECT" \
    --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'
  log "bots corriendo: $(running_bots | grep -c . || true)"
  docker ps --filter "label=com.docker.compose.project=$PROJECT" --format '{{.Names}} {{.Ports}}'     | grep -- '->' | sed 's/^/recepcionista-deploy: publicado: /' >&2 || true
  [ -f "$HERE/.deployed" ] && tail -n 3 "$HERE/.deployed" || true
}

mirubro_ca_bundle() {
  # certifi de la imagen de la API de Mi Rubro + CA interna. Regenerar si se
  # actualiza la imagen de Mi Rubro (certifi nuevo) o la CA
  local image="${1:-infra-api:latest}" out="$HERE/tls/mirubro-ca-bundle.pem"
  [ -f "$HERE/tls/ca.crt" ] || die "falta tls/ca.crt (gen-internal-tls.sh)"
  docker run --rm --network none --entrypoint python "$image" \
    -c 'import certifi,sys; sys.stdout.write(open(certifi.where()).read())' > "$out.tmp" \
    || die "no se pudo leer certifi de $image"
  grep -q 'BEGIN CERTIFICATE' "$out.tmp" || die "bundle de certifi vacío"
  { cat "$out.tmp"; printf '\n# Mi Rubro Internal CA (PROD-13B)\n'; cat "$HERE/tls/ca.crt"; } > "$out"
  rm -f "$out.tmp"
  chmod 644 "$out"
  log "bundle: $out ($(grep -c 'BEGIN CERTIFICATE' "$out") certificados)"
}

# PROD-13E: antes de restaurar o reconciliar (SIGTERM → drenaje, como el deploy)
stop_bot() {
  compose stop -t 40 "$BOT" >/dev/null 2>&1 || true
  docker rm -f mirubro-recepcionista >/dev/null 2>&1 || true
  [ -z "$(running_bots)" ] || die "sigue corriendo un bot: $(running_bots | tr '\n' ' ')"
  log "bot detenido (ninguna instancia corriendo)"
}

case "${1:-}" in
  deploy) shift; deploy "$@" ;;
  stop) stop_bot ;;
  status) status ;;
  mirubro-ca-bundle) shift; mirubro_ca_bundle "$@" ;;
  check-secrets) check_secrets ;;
  restart) restart ;;
  *) echo "uso: deploy.sh deploy <sha12> | restart | stop | status | check-secrets | mirubro-ca-bundle [imagen]" >&2; exit 2 ;;
esac
