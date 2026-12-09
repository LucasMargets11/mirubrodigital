#!/usr/bin/env bash
# Construye las imágenes de Mi Rubro FUERA del host de producción, desde un commit.
#
#   bash infra/build-images.sh <ref> api
#   bash infra/build-images.sh <ref> web <archivo-next-public>   # valores reales del entorno
#   bash infra/build-images.sh <ref> web --ensayo                # URLs ficticias (no desplegable)
#
# - Contexto: `git archive` del commit (nunca el árbol de trabajo ni archivos sin
#   seguimiento) y sin conversión de fin de línea (core.autocrlf=false).
# - API: una sola imagen para api, celery-worker, celery-beat y migrate. Incluye
#   generated/pricing.json del mismo commit (contexto con nombre «generated»);
#   su sha256 queda en el label mirubro.pricing_json_sha256.
# - Web: el archivo de valores tiene líneas CLAVE=valor; solo se aceptan las
#   claves de ALLOWED_WEB_ARGS. Con --ensayo la etiqueta termina en
#   -ensayo-no-desplegar y lleva mirubro.desplegable=false.
# - Builds de a uno (correr api y web por separado, nunca en paralelo).
# - Plataforma: linux/amd64 (la del EC2). Cambiable con PLATFORM=...
set -euo pipefail
export MSYS_NO_PATHCONV=1

REF="${1:?Falta el commit/ref}"
WHAT="${2:?Falta qué construir: api | web}"
REPO="$(git rev-parse --show-toplevel)"
SHA="$(git -C "$REPO" rev-parse --verify "$REF^{commit}")"
TAG="${SHA:0:12}"
PLATFORM="${PLATFORM:-linux/amd64}"
CREATED="$(date -u +%FT%TZ)"
ALLOWED_WEB_ARGS="NEXT_PUBLIC_API_URL NEXT_PUBLIC_BASE_URL API_HOSTNAME NEXT_PUBLIC_NEW_ONBOARDING_ENABLED NEXT_PUBLIC_GOOGLE_OAUTH_CLIENT_ID NEXT_PUBLIC_AUTH_BETA_GOOGLE_ONLY NEXT_PUBLIC_GOOGLE_MAPS_API_KEY"

# Rutas para el docker de Windows (Git Bash) o de Linux.
hostpath() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi; }

OUT="$(mktemp -d "${TMPDIR:-/tmp}/mirubro-build-$TAG.XXXXXX")"
trap 'rm -rf "$OUT"' EXIT
git -C "$REPO" -c core.autocrlf=false archive --format=tar "$SHA" services/api apps/web generated \
  | tar -x -C "$OUT"

common=(--platform "$PLATFORM" --pull --progress=plain --load
        --label "org.opencontainers.image.revision=$SHA"
        --label "org.opencontainers.image.created=$CREATED"
        --label "org.opencontainers.image.source=https://github.com/LucasMargets11/mirubrodigital")

case "$WHAT" in
  api)
    PRICING_SHA="$(git -C "$REPO" cat-file blob "$SHA:generated/pricing.json" | sha256sum | cut -d' ' -f1)"
    IMAGE="mirubro-api:$TAG"
    docker buildx build "${common[@]}" --target runtime \
      --build-context "generated=$(hostpath "$OUT/generated")" \
      --label "mirubro.pricing_json_sha256=$PRICING_SHA" \
      -t "$IMAGE" "$(hostpath "$OUT/services/api")"
    ;;
  web)
    SRC="${3:?Falta el archivo de valores NEXT_PUBLIC_* o --ensayo}"
    args=()
    if [ "$SRC" = "--ensayo" ]; then
      IMAGE="mirubro-web:$TAG-ensayo-no-desplegar"
      args+=(--build-arg NEXT_PUBLIC_API_URL=http://api.ensayo.invalid
             --build-arg NEXT_PUBLIC_BASE_URL=http://web.ensayo.invalid
             --build-arg API_HOSTNAME=api.ensayo.invalid
             --build-arg NEXT_PUBLIC_NEW_ONBOARDING_ENABLED=true
             --build-arg NEXT_PUBLIC_GOOGLE_OAUTH_CLIENT_ID=ensayo-no-valido
             --build-arg NEXT_PUBLIC_AUTH_BETA_GOOGLE_ONLY=false
             --build-arg NEXT_PUBLIC_GOOGLE_MAPS_API_KEY=ensayo-no-valido
             --label mirubro.desplegable=false)
    else
      [ -f "$SRC" ] || { echo "No existe $SRC" >&2; exit 2; }
      IMAGE="mirubro-web:$TAG"
      while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        case "$line" in ''|'#'*) continue;; esac
        key="${line%%=*}"
        case " $ALLOWED_WEB_ARGS " in
          *" $key "*) args+=(--build-arg "$line");;
          *) echo "Clave no permitida en $SRC: $key" >&2; exit 2;;
        esac
      done < "$SRC"
      args+=(--label mirubro.desplegable=true)
    fi
    docker buildx build "${common[@]}" --target runner "${args[@]}" \
      -t "$IMAGE" "$(hostpath "$OUT/apps/web")"
    ;;
  *) echo "Uso: $0 <ref> api | web <archivo|--ensayo>" >&2; exit 2;;
esac

echo "imagen=$IMAGE"
echo "id=$(docker image inspect -f '{{.Id}}' "$IMAGE")"
echo "revision=$SHA"
