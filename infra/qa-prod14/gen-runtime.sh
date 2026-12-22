#!/usr/bin/env bash
# PROD-14 PR 4.3 — Genera .runtime/ del entorno descartable: CA de prueba,
# certificado del edge y archivos de entorno con secretos EXCLUSIVOS de prueba
# (aleatorios en cada corrida; nunca valores reales; .runtime/ no se versiona).
#
#   bash infra/qa-prod14/gen-runtime.sh          # crea si no existe
#   bash infra/qa-prod14/gen-runtime.sh --force  # regenera todo
set -euo pipefail
export MSYS_NO_PATHCONV=1
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RT="$HERE/.runtime"
hostpath() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi; }

if [ -d "$RT" ] && [ "${1:-}" != "--force" ]; then echo "ya existe $RT (usar --force)"; exit 0; fi
rm -rf "$RT"; mkdir -p "$RT/certs"

# CA y certificado del edge (SAN: hosts simulados e internos). Validez corta.
docker run --rm --entrypoint sh -v "$(hostpath "$RT/certs"):/c" alpine/openssl -c '
  set -e; cd /c
  openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj "/CN=PROD14 QA CA (descartable)" \
    -keyout ca.key -out ca.crt 2>/dev/null
  printf "subjectAltName=DNS:graph.facebook.com,DNS:api.openai.com,DNS:recepcionista.qa.test,DNS:api.qa.test\n" > san.ext
  openssl req -newkey rsa:2048 -nodes -subj "/CN=edge.qa.test" -keyout edge.key -out edge.csr 2>/dev/null
  openssl x509 -req -in edge.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 30 -extfile san.ext -out edge.crt 2>/dev/null
  rm -f edge.csr san.ext ca.srl ca.key; chmod 644 *'

rand() { python -c "import secrets,sys;print(secrets.token_urlsafe(int(sys.argv[1])))" "$1"; }
fernet() { python -c "import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())"; }

APP_SECRET="qa-app-secret-$(rand 24)"
TAKEOVER_SECRET="$(rand 48)"
AGENT_SECRET="$(rand 48)"
DB_MR="qa-mr-$(rand 12)"
DB_BOT="qa-bot-$(rand 12)"

cat > "$RT/secrets.env" <<EOF
# Valores de prueba generados $(date -u +%FT%TZ). Solo este entorno.
QA_APP_SECRET=$APP_SECRET
QA_AGENT_SECRET=$AGENT_SECRET
QA_TAKEOVER_SECRET=$TAKEOVER_SECRET
QA_SUPERADMIN_PASSWORD=Qa-$(rand 12)
QA_OPERATIONS_PASSWORD=Qa-$(rand 12)
QA_OWNER_PASSWORD=Qa-$(rand 12)
EOF

cat > "$RT/postgres-mr.env" <<EOF
POSTGRES_DB=mirubro
POSTGRES_USER=mirubro
POSTGRES_PASSWORD=$DB_MR
EOF
cat > "$RT/postgres-bot.env" <<EOF
POSTGRES_DB=recepcionista
POSTGRES_USER=recepcionista
POSTGRES_PASSWORD=$DB_BOT
EOF

# Mi Rubro: DEBUG=False (como producción). Banderas PROD-14 apagadas; las
# pruebas las encienden solo con overrides de este entorno (ver README).
cat > "$RT/mirubro.env" <<EOF
DJANGO_DEBUG=False
DJANGO_SECRET_KEY=qa-$(rand 40)
DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1,mr-api,api.qa.test
CORS_ALLOWED_ORIGINS=http://localhost:13000
CSRF_TRUSTED_ORIGINS=http://localhost:13000
FRONTEND_URL=http://localhost:13000
SECURE_SSL_REDIRECT=false
SESSION_COOKIE_SECURE=false
CSRF_COOKIE_SECURE=false
SECURE_HSTS_SECONDS=0
POSTGRES_HOST=mr-postgres
POSTGRES_DB=mirubro
POSTGRES_USER=mirubro
POSTGRES_PASSWORD=$DB_MR
REDIS_URL=redis://redis:6379/0
CELERY_BROKER_URL=redis://redis:6379/0
EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
EMAIL_HOST=mailpit
EMAIL_PORT=1025
EMAIL_USE_TLS=False
DEFAULT_FROM_EMAIL=qa@qa.test
OPERATIONS_EMAIL=ops-qa@qa.test
MFA_ENCRYPTION_KEY=$(fernet)
AGENT_SECRET_ENCRYPTION_KEY=$(fernet)
AGENT_INTEGRATION_ENABLED=true
AI_USAGE_METERING_ENABLED=true
AGENT_TAKEOVER_ENABLED=true
AGENT_TAKEOVER_BASE_URL=https://recepcionista.qa.test
AGENT_TAKEOVER_KEY_ID=qa-takeover-k1
AGENT_TAKEOVER_SECRET=$TAKEOVER_SECRET
WHATSAPP_APP_ID=900000000000001
WHATSAPP_APP_SECRET=$APP_SECRET
WHATSAPP_GRAPH_VERSION=v23.0
WHATSAPP_LINK_AGENT_INSTANCE_ID=qa-recepcionista
WHATSAPP_EMBEDDED_SIGNUP_ENABLED=false
WHATSAPP_EMBEDDED_SIGNUP_CONFIG_ID=900000000000777
WHATSAPP_COEXISTENCE_ENABLED=false
META_DATA_CALLBACKS_ENABLED=false
WHATSAPP_OPS_ALERTS_ENABLED=false
WHATSAPP_PRIVACY_REMOTE_ENABLED=false
WHATSAPP_PRIVACY_DELETION_EXECUTION_ENABLED=false
REQUESTS_CA_BUNDLE=/qa-certs/ca.crt
SSL_CERT_FILE=/qa-certs/ca.crt
EOF

# Bot: imagen productiva, NODE_ENV=production (TLS obligatorio hacia/desde Mi Rubro).
cat > "$RT/recepcionista.env" <<EOF
NODE_ENV=production
PORT=3000
DATABASE_URL=postgresql://recepcionista:$DB_BOT@bot-postgres:5432/recepcionista
BOT_ENABLED=true
WHATSAPP_REPLY_MODE=openai
WHATSAPP_VERIFY_TOKEN=qa-verify-$(rand 24)
WHATSAPP_APP_SECRET=$APP_SECRET
WHATSAPP_GRAPH_VERSION=v23.0
OPENAI_API_KEY=sk-qa-fake-$(rand 24)
OPENAI_MODEL=gpt-4.1-mini
DEBOUNCE_MS=500
MAX_WAIT_MS=2000
MIRUBRO_SYNC_ENABLED=true
MIRUBRO_BASE_URL=https://api.qa.test
MIRUBRO_AGENT_INSTANCE_ID=qa-recepcionista
MIRUBRO_AGENT_KEY_ID=qa-agent-k1
MIRUBRO_AGENT_SECRET=$AGENT_SECRET
MIRUBRO_CONVERSATION_ID_KEY=$(rand 48)
MIRUBRO_OUTBOX_INTERVAL_MS=2000
AI_USAGE_METERING_ENABLED=true
MIRUBRO_AI_TELEMETRY_ENABLED=false
MIRUBRO_TAKEOVER_ENABLED=true
MIRUBRO_INBOUND_KEY_ID=qa-takeover-k1
MIRUBRO_INBOUND_SECRET=$TAKEOVER_SECRET
MIRUBRO_HUMAN_MESSAGES_ENABLED=true
MIRUBRO_PRIVACY_ENABLED=false
MIRUBRO_PRIVACY_ERASURE_EXECUTION_ENABLED=false
NODE_EXTRA_CA_CERTS=/qa-certs/ca.crt
EOF
echo "listo: $RT"
