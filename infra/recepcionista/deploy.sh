#!/usr/bin/env bash
# PROD-13B — Despliegue stop-first del recepcionista (una sola instancia).
#
#   bash infra/recepcionista/deploy.sh deploy <sha12>   imagen nueva (stop-first)
#   bash infra/recepcionista/deploy.sh status           qué corre y qué versión
#   bash infra/recepcionista/deploy.sh mirubro-ca-bundle [imagen-api-mirubro]
#
# deploy:
#   0. Verifica: tag sha12, imágenes LOCALES agenterecep[-migrate]:<sha12> del
#      mismo commit (nunca pull ni latest), env/tls presentes, red de Mi Rubro,
#      `compose config`.
#   1. PostgreSQL propio y TLS interno arriba y sanos (no se recrean si no
#      cambiaron).
#   2. STOP-FIRST: SIGTERM al bot actual (drenaje ≤ 40 s), se elimina, y se
#      comprueba que no quede ninguno corriendo.
#   3. Migraciones de la versión nueva, una vez. Si fallan: el bot queda
#      DETENIDO (exit 1) y nada nuevo arranca. Prisma bloquea migraciones
#      fallidas: ver runbook antes de reintentar o volver atrás.
#   4. Arranca la versión nueva y espera healthy.
#   5. Verifica exactamente 1 contenedor del bot corriendo, con la imagen nueva,
#      y que el proyecto no publique nada fuera de 127.0.0.1 (PROD-13C: solo
#      el webhook en loopback, para el nginx del host).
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
  # shellcheck disable=SC1090
  local net; net="$(. "$COMPOSE_ENV"; echo "${MIRUBRO_NETWORK:-infra_default}")"
  docker network inspect "$net" >/dev/null 2>&1 \
    || die "no existe la red de Mi Rubro '$net' (¿está arriba infra/docker-compose.yml?)"
  RECEPCIONISTA_TAG="$tag" compose config --quiet || die "compose config inválido"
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

  log "1/5 PostgreSQL y TLS interno"
  compose up -d --wait --wait-timeout 120 recepcionista-postgres recepcionista-tls

  log "2/5 stop-first: deteniendo la versión actual"
  compose stop -t 40 "$BOT" >/dev/null 2>&1 || true
  docker rm -f mirubro-recepcionista >/dev/null 2>&1 || true
  [ -z "$(running_bots)" ] || die "sigue corriendo un bot: $(running_bots | tr '\n' ' ')"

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
  echo "$tag $(date -u +%Y-%m-%dT%H:%M:%SZ) previous=$previous" >> "$HERE/.deployed"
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

case "${1:-}" in
  deploy) shift; deploy "$@" ;;
  status) status ;;
  mirubro-ca-bundle) shift; mirubro_ca_bundle "$@" ;;
  *) echo "uso: deploy.sh deploy <sha12> | status | mirubro-ca-bundle [imagen]" >&2; exit 2 ;;
esac
