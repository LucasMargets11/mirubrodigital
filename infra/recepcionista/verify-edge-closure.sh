#!/usr/bin/env bash
# PROD-13D — Verifica DESDE AFUERA que la API del agente no es pública.
#
#   bash infra/recepcionista/verify-edge-closure.sh https://www.mirubro.com [https://otro-nombre-de-mi-rubro ...]
#   CONTROL_PATH=/webhooks/whatsapp bash ... https://recepcionista.mirubro.com   (el / ahí es 404)
#
# Para cada base: las rutas de /api/v1/integrations/agent/ (y variantes
# codificadas) deben dar 404 en el borde. Django nunca da 404 en esas rutas
# (sin HMAC responde 401, apagado 503): un 404 significa que nginx la cerró.
# Control: CONTROL_PATH (default /) debe seguir respondiendo (no 404 ni 5xx).
# Solo lectura: no envía credenciales ni firmas. CURL_OPTS se agrega a curl
# (p. ej. "--resolve www.mirubro.com:443:127.0.0.1" o "-k" en pruebas locales).
set -uo pipefail

[ $# -ge 1 ] || { echo "uso: $0 https://www.mirubro.com [base ...]" >&2; exit 2; }
CONTROL_PATH="${CONTROL_PATH:-/}"
UUID=00000000-0000-4000-8000-000000000000
ok=0; fail=0

status() { # método url
  # shellcheck disable=SC2086
  curl -sS -o /dev/null -w '%{http_code}' --max-time 10 --path-as-is ${CURL_OPTS:-} -X "$1" \
    -H 'Content-Type: application/json' "$2" 2>/dev/null || echo 000
}
expect_404() {
  local code; code="$(status "$1" "$2")"
  if [ "$code" = 404 ]; then echo "  OK   $1 $2 → 404"; ok=$((ok+1))
  else echo "  FAIL $1 $2 → $code (debe ser 404 en el borde)"; fail=$((fail+1)); fi
}

for base in "$@"; do
  base="${base%/}"
  echo "== $base"
  for path in \
    /api/v1/integrations/agent/ \
    /api/v1/integrations/agent \
    /api/v1/integrations/agent/ai-executions/ \
    "/api/v1/integrations/agent/leads/$UUID/" \
    "/api/v1/integrations/agent/leads/$UUID/appointment-context/" \
    /api/v1/integrations/agent/channels/1/whatsapp-credential/ \
    /api/v1/integrations/agent/businesses/1/channels/1/receptionist-config/ \
    //api/v1/integrations/agent/ai-executions/ \
    /api/v1/integrations/%61gent/ai-executions/ \
    /api/v1/integrations%2Fagent/ai-executions/ \
    /api/v1/./integrations/agent/ai-executions/ \
    /api/v1/x/../integrations/agent/ai-executions/; do
    expect_404 GET "$base$path"
  done
  expect_404 PUT "$base/api/v1/integrations/agent/leads/$UUID/"
  expect_404 POST "$base/api/v1/integrations/agent/ai-executions/"
  code="$(status GET "$base$CONTROL_PATH")"
  if [ "$code" != 404 ] && [ "$code" != 000 ] && [ "${code:0:1}" != 5 ]; then
    echo "  OK   control GET $base$CONTROL_PATH → $code"; ok=$((ok+1))
  else
    echo "  FAIL control GET $base$CONTROL_PATH → $code (Mi Rubro debe seguir respondiendo)"; fail=$((fail+1))
  fi
done
echo "== $ok OK, $fail FAIL"
[ "$fail" = 0 ]
