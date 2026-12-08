#!/usr/bin/env bash
# PROD-13E / 13E.1 — Backups y recuperación del recepcionista junto con Mi Rubro.
# Runbook: docs/deploy/PROD13E_BACKUPS_RECUPERACION_RECEPCIONISTA.md
#
# Datos (en el servidor; nunca imprime valores de secretos ni datos personales):
#   backup.sh data [etiqueta]        pg_dump de Mi Rubro y del bot → cifrado, manifiesto,
#                                    checksums y FIRMA (clave de firma del servidor)
#   backup.sh verify <set> [--key k] [--signer-pub p]
#                                    sin clave: estructura estricta, firma, checksums, manifiesto;
#                                    con clave: además descifra en memoria y compara el SHA-256
#   backup.sh prune [--dry-run]      retención configurable (solo sets completos de BACKUP_DIR)
#   backup.sh list                   sets con estado, etiqueta y tamaño
#   backup.sh check                  configuración lista (lo usa deploy.sh antes de detener nada)
#   backup.sh scheduled              PROD-13F: data + verify + prune del timer (omite durante deploy/restauración)
#   backup.sh signer-init            crea la clave de FIRMA del servidor (una vez)
#
# Restauración (NUNCA sobre una base con datos; nada arranca solo después):
#   backup.sh restore <set> --key k [--bot-image img] [--mirubro-image img] [--signer-pub p]
#        → instancia PostgreSQL DESCARTABLE nueva (sin red)
#   backup.sh restore <set> --key k --into-empty-production --bot-image img --mirubro-image img
#        → pérdida del servidor / base perdida: solo bases destino VACÍAS, bot y Mi Rubro detenidos,
#          imágenes compatibles verificadas ANTES de escribir
#        [--only bot|mirubro --confirm-partial <set>]  restauración parcial explícita
#   backup.sh restore-state [--container c]     none | restored | reconciled | released
#   backup.sh restore-release --confirm <restore_id> [--container c]   fin de la cuarentena
#   backup.sh restore-cleanup <contenedor>      borra una instancia descartable (y su volumen)
#   backup.sh verify-credentials <contenedor> --mirubro-image img --env-file .env-recuperado
#   backup.sh reconcile [--container c] [--agent-instance id] [--plan archivo]
#        → compara bot ↔ Mi Rubro por comercio/canal/instancia (solo lectura) y escribe un plan
#          de OPERACIONES (datos, no SQL) atado a la restauración y al estado de ambas bases
#   backup.sh reconcile-apply <plan> --confirm <sha256> [--container c]
#
# Secretos (separados de los datos: otra clave, otro destino; firmados):
#   backup.sh secrets
#   backup.sh secrets-restore <archivo> --key k [--signer-pub p] <dir-nuevo>
#
# Estación del operador / almacenamiento externo:
#   backup.sh keygen <dir-nuevo>     pares de cifrado de datos y de secretos (privadas → bóveda)
#   backup.sh pull <ssh-origen>:<dir> <dir-local> --signer-pub p
#        → staging + verificación + publicación atómica; nunca sobrescribe un set válido
#
# Configuración: infra/recepcionista/backup.env (copiar backup.env.example).
set -euo pipefail
umask 077

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKUP_ENV="${RECEPCIONISTA_BACKUP_ENV:-$HERE/backup.env}"
FORMAT_VERSION=2
SET_RE='^[0-9]{8}T[0-9]{6}Z-[a-z0-9][a-z0-9-]{0,62}$'
SET_FILES=(manifest.txt mirubro.dump.cms recepcionista.dump.cms mirubro.migrations recepcionista.migrations)
SET_SIG_CONTEXT='mirubro-recepcionista-backup-set v2'
SECRETS_SIG_CONTEXT='mirubro-recepcionista-secrets v2'
MARKER_RE='^mirubro-restore v1 set=([0-9]{8}T[0-9]{6}Z-[a-z0-9-]+) restore_id=([0-9a-f]{32}) scope=(both|bot|mirubro) state=(restored|reconciled|released) at=([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z)$'
INSTANCE_RE='^[a-z0-9][a-z0-9-]{2,63}$'
RESTORE_LABEL=com.mirubro.backup.restore-target
BOT_LABEL=com.mirubro.recepcionista.role=bot

log() { echo "recepcionista-backup: $*" >&2; }
die() { log "ERROR: $*"; exit 1; }
now_utc() { date -u +%Y-%m-%dT%H:%M:%SZ; }
sha256_of() { sha256sum "$1" | cut -d' ' -f1; }
in_list() { local x="$1" y; shift; for y in "$@"; do [ "$x" = "$y" ] && return 0; done; return 1; }

# Limpieza al salir (también por error o señal): comandos ya citados con %q
CLEANUP=()
on_exit() { local i; for (( i = ${#CLEANUP[@]} - 1; i >= 0; i-- )); do eval "${CLEANUP[$i]}" >/dev/null 2>&1 || true; done; }
trap on_exit EXIT
trap 'exit 130' INT TERM
add_cleanup() { CLEANUP+=("$1"); }

# Directorio temporal privado; en memoria (/dev/shm) si existe: ahí pueden
# quedar secretos descifrados mientras dura el comando
private_tmpdir() {
  local base="${BACKUP_TMPDIR:-}"
  [ -n "$base" ] || { [ -d /dev/shm ] && [ -w /dev/shm ] && base=/dev/shm; } || base="${TMPDIR:-/tmp}"
  mktemp -d "$base/mirubro-backup.XXXXXX" 2>/dev/null || mktemp -d "${TMPDIR:-/tmp}/mirubro-backup.XXXXXX"
}

# Valor de KEY en un archivo env, sin evaluarlo (mismo criterio que deploy.sh)
env_get() { awk -v k="$2" 'index($0, k "=") == 1 { v = substr($0, length(k) + 2) } END { print v }' "$1"; }
config_value() { [ -f "$BACKUP_ENV" ] && env_get "$BACKUP_ENV" "$1" || true; }

load_config() {
  [ -f "$BACKUP_ENV" ] || die "falta $BACKUP_ENV (copiar backup.env.example)"
  local k
  for k in BACKUP_DIR BACKUP_RECIPIENT_CERT BOT_PG_CONTAINER MIRUBRO_PG_CONTAINER RESTORE_IMAGE \
    BACKUP_RETENTION_DAYS BACKUP_KEEP_MIN BACKUP_PREDEPLOY_RETENTION_DAYS BACKUP_PREDEPLOY_KEEP_MIN; do
    printf -v "$k" '%s' "$(env_get "$BACKUP_ENV" "$k")"
    [ -n "${!k}" ] || die "backup.env: falta $k"
  done
  SECRETS_RECIPIENT_CERT="$(env_get "$BACKUP_ENV" SECRETS_RECIPIENT_CERT)"
  SECRETS_OUT_DIR="$(env_get "$BACKUP_ENV" SECRETS_OUT_DIR)"
  MIRUBRO_ENV_FILE="$(env_get "$BACKUP_ENV" MIRUBRO_ENV_FILE)"
  MIRUBRO_APP_CONTAINERS="$(env_get "$BACKUP_ENV" MIRUBRO_APP_CONTAINERS)"
  BACKUP_SIGNING_KEY="$(env_get "$BACKUP_ENV" BACKUP_SIGNING_KEY)"
  : "${MIRUBRO_ENV_FILE:=$HERE/../../services/api/.env}"
  : "${MIRUBRO_APP_CONTAINERS:=mirubro-api mirubro-celery-worker mirubro-celery-beat}"
  for k in BACKUP_RETENTION_DAYS BACKUP_KEEP_MIN BACKUP_PREDEPLOY_RETENTION_DAYS BACKUP_PREDEPLOY_KEEP_MIN; do
    [[ "${!k}" =~ ^[0-9]+$ ]] || die "backup.env: $k no es un entero"
  done
  [ "$BACKUP_KEEP_MIN" -ge 1 ] || die "backup.env: BACKUP_KEEP_MIN debe ser ≥ 1"
  [[ "$RESTORE_IMAGE" == *@sha256:* ]] || die "backup.env: RESTORE_IMAGE debe ir fijada por digest"
}

# ── claves ─────────────────────────────────────────────────────────────────
# Huellas (SHA-256 de la clave pública DER) de un certificado, una pública,
# una privada con passphrase (BACKUP_KEY_PASS) y una privada sin passphrase
cert_fp() { openssl x509 -in "$1" -noout -pubkey | openssl pkey -pubin -outform DER | sha256sum | cut -d' ' -f1; }
pub_fp() { openssl pkey -pubin -in "$1" -outform DER 2>/dev/null | sha256sum | cut -d' ' -f1; }
key_fp() { openssl pkey -in "$1" -passin env:BACKUP_KEY_PASS -pubout -outform DER 2>/dev/null | sha256sum | cut -d' ' -f1; }
signkey_fp() { openssl pkey -in "$1" -passin pass: -pubout -outform DER 2>/dev/null | sha256sum | cut -d' ' -f1; }
EMPTY_FP="$(printf '' | sha256sum | cut -d' ' -f1)"

check_cert() {
  [ -f "$1" ] || die "falta el certificado destinatario $1"
  openssl x509 -in "$1" -noout -checkend 2592000 >/dev/null 2>&1 || die "$1 vence en menos de 30 días (keygen nuevo)"
  ! grep -q 'PRIVATE KEY' "$1" || die "$1 contiene una clave privada: en el servidor solo va el certificado"
}

# Ancla de confianza para VERIFICAR: --signer-pub (estación del operador,
# copia de la bóveda) o BACKUP_TRUSTED_SIGNER_PUB. Nunca se toma del set.
SIGNER_PUB_ARG=""
require_trusted_pub() {
  TRUSTED_PUB="${SIGNER_PUB_ARG:-$(config_value BACKUP_TRUSTED_SIGNER_PUB)}"
  [ -n "$TRUSTED_PUB" ] || die "falta la clave pública de firma de confianza (--signer-pub o BACKUP_TRUSTED_SIGNER_PUB)"
  [ -f "$TRUSTED_PUB" ] || die "no existe $TRUSTED_PUB"
  ! grep -q 'PRIVATE KEY' "$TRUSTED_PUB" || die "$TRUSTED_PUB contiene una clave privada"
  TRUSTED_FP="$(pub_fp "$TRUSTED_PUB")"
  [ "$TRUSTED_FP" != "$EMPTY_FP" ] || die "$TRUSTED_PUB no es una clave pública válida"
}

# Clave de FIRMA (servidor): sin passphrase (cron), modo 600, distinta de las
# de cifrado y correspondiente a la pública de confianza configurada
require_signing_key() {
  [ -n "${BACKUP_SIGNING_KEY:-}" ] || die "backup.env: falta BACKUP_SIGNING_KEY (backup.sh signer-init)"
  [ -f "$BACKUP_SIGNING_KEY" ] || die "no existe la clave de firma $BACKUP_SIGNING_KEY (backup.sh signer-init)"
  if [ "$(uname -s)" = Linux ]; then
    [ "$(stat -c %a "$BACKUP_SIGNING_KEY")" = 600 ] || die "$BACKUP_SIGNING_KEY debe tener modo 600"
  fi
  require_trusted_pub
  local fp; fp="$(signkey_fp "$BACKUP_SIGNING_KEY")"
  [ "$fp" != "$EMPTY_FP" ] || die "clave de firma ilegible (¿con passphrase?)"
  [ "$fp" = "$TRUSTED_FP" ] || die "la clave de firma no corresponde a BACKUP_TRUSTED_SIGNER_PUB"
  [ "$fp" != "$(cert_fp "$BACKUP_RECIPIENT_CERT")" ] || die "firma y cifrado deben usar claves distintas"
}

# Firma separada por dominio: contexto + contenido (un set no vale como juego
# de secretos ni al revés)
sign_stdin() { openssl dgst -sha256 -sign "$BACKUP_SIGNING_KEY" -out "$1"; }
# Firma estricta: un único SEQUENCE DER ECDSA P-256 sin bytes sobrantes (openssl
# dgst tolera basura al final) y luego la verificación criptográfica
sig_strict() {
  local size hdr
  size="$(wc -c < "$1" | tr -d ' ')"
  [ "$size" -ge 8 ] && [ "$size" -le 72 ] || return 1
  hdr="$(od -An -tu1 -N2 "$1" | tr -s ' ' | sed 's/^ //;s/ $//')"
  [ "$hdr" = "48 $((size - 2))" ]
}
verify_stdin() { sig_strict "$1" && openssl dgst -sha256 -verify "$TRUSTED_PUB" -signature "$1" >/dev/null 2>&1; }

# Passphrase de la clave privada: env BACKUP_KEY_PASS (pruebas) o se pide una vez
ask_key_pass() {
  local key="$1"
  [ -f "$key" ] || die "no existe la clave $key"
  if [ -z "${BACKUP_KEY_PASS+x}" ]; then
    [ -t 0 ] || die "sin terminal: definir BACKUP_KEY_PASS para $key"
    read -r -s -p "passphrase de $(basename "$key"): " BACKUP_KEY_PASS; echo >&2
  fi
  export BACKUP_KEY_PASS
  openssl pkey -in "$key" -passin env:BACKUP_KEY_PASS -noout 2>/dev/null || die "clave o passphrase incorrecta ($key)"
}

cms_encrypt() { openssl cms -encrypt -binary -stream -aes-256-gcm -recip "$1" -outform DER; }
cms_decrypt() { openssl cms -decrypt -binary -inform DER -inkey "$1" -passin env:BACKUP_KEY_PASS -in "$2"; }

# ── PostgreSQL ─────────────────────────────────────────────────────────────
# psql/pg_dump DENTRO del contenedor de PostgreSQL: las credenciales salen del
# entorno del propio contenedor (nunca de argumentos del host). $2 = variable
# de entorno del contenedor con el nombre de la base
in_pg() { # contenedor var-db comando [args...]
  local c="$1" dbvar="$2"; shift 2
  docker exec -i "$c" sh -c 'export PGPASSWORD="$POSTGRES_PASSWORD"; db="$(printenv "$0")"; cmd="$1"; shift; exec "$cmd" -h 127.0.0.1 -U "$POSTGRES_USER" -d "$db" "$@"' "$dbvar" "$@"
}
psql_q() { local c="$1" v="$2"; shift 2; in_pg "$c" "$v" psql -X -q -A -t -v ON_ERROR_STOP=1 "$@"; }
db_table_count() { psql_q "$1" "$2" -c "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public';"; }
# Identidad física de una base: cluster (system_identifier) + oid + nombre
db_identity() { psql_q "$1" "$2" -c "SELECT (SELECT system_identifier FROM pg_control_system()) || ':' || oid || ':' || datname FROM pg_database WHERE datname = current_database();"; }
# Marca de restauración: comentario de la base (no toca el esquema ni los datos)
db_marker() { psql_q "$1" "$2" -c "SELECT coalesce(shobj_description(oid, 'pg_database'), '') FROM pg_database WHERE datname = current_database();"; }
set_marker() { psql_q "$1" "$2" -v m="$3" <<< "SELECT format('COMMENT ON DATABASE %I IS %L', current_database(), :'m') \\gexec" >/dev/null; }
make_marker() { echo "mirubro-restore v1 set=$1 restore_id=$2 scope=$3 state=$4 at=$5"; }

# Conteo exacto de filas por tabla (una línea "tabla=n ...") y metadatos, en
# la MISMA instantánea que exporta la transacción (pg_dump --snapshot)
COUNTS_SQL="SELECT coalesce(string_agg(t.n || '=' || (xpath('/row/c/text()', query_to_xml(format('SELECT count(*) AS c FROM public.%I', t.n), false, true, '')))[1]::text, ' ' ORDER BY t.n), 'sin_tablas') FROM (SELECT table_name::text AS n FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE') t;"
BOT_META_SQL="SELECT 'migrations=' || count(*) FILTER (WHERE finished_at IS NOT NULL AND rolled_back_at IS NULL) || ' failed_migrations=' || count(*) FILTER (WHERE finished_at IS NULL AND rolled_back_at IS NULL) || ' last_migration=' || coalesce(max(migration_name) FILTER (WHERE finished_at IS NOT NULL AND rolled_back_at IS NULL), '-') || ' migrations_sha256=' || encode(sha256(convert_to(coalesce(string_agg(migration_name, ',' ORDER BY migration_name) FILTER (WHERE finished_at IS NOT NULL AND rolled_back_at IS NULL), ''), 'UTF8')), 'hex') FROM _prisma_migrations;
SELECT 'watermark_message=' || coalesce(to_char(max(\"timestamp\") AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'), '-') FROM \"Message\";
SELECT 'watermark_lead=' || coalesce(to_char(max(\"updatedAt\") AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'), '-') FROM \"Lead\";"
BOT_MIG_SQL="SELECT 'mig:' || migration_name FROM _prisma_migrations WHERE finished_at IS NOT NULL AND rolled_back_at IS NULL ORDER BY migration_name;"
BOT_EMPTY_META_SQL="SELECT 'migrations=0 failed_migrations=0 last_migration=- migrations_sha256=' || encode(sha256(''::bytea), 'hex') || ' watermark_message=- watermark_lead=-';"
MR_META_SQL="SELECT 'migrations=' || count(*) || ' migrations_sha256=' || encode(sha256(convert_to(coalesce(string_agg(app || '.' || name, ',' ORDER BY app, name), ''), 'UTF8')), 'hex') || ' last_leads_migration=' || coalesce(max(name) FILTER (WHERE app = 'leads'), '-') FROM django_migrations;
SELECT 'watermark_lead_sync=' || coalesce(to_char(max(last_synced_at) AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'), '-') FROM leads_leadagentstate;"
MR_MIG_SQL="SELECT 'mig:' || app || '.' || name FROM django_migrations ORDER BY app, name;"
MR_EMPTY_META_SQL="SELECT 'migrations=0 migrations_sha256=' || encode(sha256(''::bytea), 'hex') || ' last_leads_migration=- watermark_lead_sync=-';"
EMPTY_MIG_SQL="SELECT 'mig:' WHERE false;"

# Claves del manifiesto: exactamente estas, una vez cada una
MANIFEST_COMMON_KEYS="format_version set_id label created_at host recipient_cert_sha256 recipient_pubkey_sha256 signer_pubkey_sha256 bot_image bot_running mirubro_api_image order duration_seconds complete"
MANIFEST_DB_KEYS="container server_version pg_dump_version database empty dump_started_at dump_ended_at plain_sha256 plain_bytes encrypted_bytes row_counts migrations migrations_sha256"
MANIFEST_MR_KEYS="last_leads_migration watermark_lead_sync"
MANIFEST_BOT_KEYS="failed_migrations last_migration watermark_message watermark_lead"
manifest_allowed_keys() {
  local k out="$MANIFEST_COMMON_KEYS"
  for k in $MANIFEST_DB_KEYS; do out+=" mirubro_$k recepcionista_$k"; done
  for k in $MANIFEST_MR_KEYS; do out+=" mirubro_$k"; done
  for k in $MANIFEST_BOT_KEYS; do out+=" recepcionista_$k"; done
  echo "$out"
}

# Un dump consistente de una base: instantánea exportada (REPEATABLE READ),
# conteos + metadatos + lista de migraciones en esa instantánea, pg_dump
# --snapshot, cifrado en streaming. El texto plano nunca toca el disco.
# Corre DENTRO del contenedor de PostgreSQL (sh de Alpine/Debian): una sesión
# psql por FIFOs abre la transacción y exporta la instantánea; los metadatos
# van a un archivo de /tmp del contenedor (sin datos personales) y pg_dump
# --snapshot escribe el dump en stdout. Local al contenedor: no depende de
# cómo el host reenvía stdin (Git Bash, ssh, cron).
SNAPSHOT_DUMP_SH='
set -eu
export PGPASSWORD="$POSTGRES_PASSWORD"
db="$(printenv "$1")"; meta="/tmp/mirubro-backup-$2.meta"
d="$(mktemp -d)"; trap "rm -rf \"$d\"" EXIT
mkfifo "$d/in" "$d/out"
psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$db" -X -q -A -t -v ON_ERROR_STOP=1 <"$d/in" >"$d/out" 2>&1 &
psql_pid=$!
exec 3>"$d/in" 4<"$d/out"
printf "%s\n" "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;" "SELECT pg_export_snapshot();" >&3
read -r snap <&4 || { echo "sin instantánea" >&2; exit 3; }
case "$snap" in ""|*[!0-9A-F-]*) echo "instantánea inválida" >&2; exit 3 ;; esac
printf "%s\n%s\n%s\nSELECT %s;\n" "$COUNTS_SQL" "$META_SQL" "$MIG_SQL" "'"'"'__END__'"'"'" >&3
: > "$meta"; chmod 600 "$meta"; ok=no
while read -r line <&4; do [ "$line" = __END__ ] && { ok=yes; break; }; printf "%s\n" "$line" >> "$meta"; done
[ "$ok" = yes ] || { echo "metadatos incompletos" >&2; exit 3; }
pg_dump -h 127.0.0.1 -U "$POSTGRES_USER" -d "$db" --snapshot="$snap" -Fc -Z 6 --no-owner --no-privileges
printf "%s\n" "COMMIT;" >&3; exec 3>&-
wait "$psql_pid"
'

dump_one() { # nombre contenedor var-db meta-sql mig-sql empty-meta-sql destino-dir
  local name="$1" c="$2" dbvar="$3" meta_sql="$4" mig_sql="$5" empty_sql="$6" dir="$7"
  local counts meta started ended plain_sha plain_size i empty=no

  docker container inspect -f '{{.State.Running}}' "$c" 2>/dev/null | grep -qx true \
    || die "$name: el contenedor $c no está corriendo"
  # Base sin tablas (primer deploy, antes de migrar): metadatos vacíos explícitos
  if [ "$(db_table_count "$c" "$dbvar")" = 0 ]; then
    meta_sql="$empty_sql"; mig_sql="$EMPTY_MIG_SQL"; empty=yes
  fi

  started="$(now_utc)"
  docker exec -e COUNTS_SQL="$COUNTS_SQL" -e META_SQL="$meta_sql" -e MIG_SQL="$mig_sql" "$c" sh -c "$SNAPSHOT_DUMP_SH" sh "$dbvar" "$name" \
    | tee >(sha256sum | cut -d' ' -f1 > "$dir/.$name.plain.sha") >(wc -c | tr -d ' ' > "$dir/.$name.plain.size") \
    | cms_encrypt "$BACKUP_RECIPIENT_CERT" > "$dir/$name.dump.cms" \
    || die "$name: pg_dump o el cifrado fallaron (el set queda incompleto y no se publica)"
  ended="$(now_utc)"
  # Las sustituciones de proceso (sha256/wc) terminan al cerrarse su entrada
  for i in $(seq 1 300); do
    [ -s "$dir/.$name.plain.sha" ] && [ -s "$dir/.$name.plain.size" ] && break; sleep 0.2
  done
  meta="$(docker exec "$c" sh -c 'f="/tmp/mirubro-backup-$0.meta"; cat "$f"; rm -f "$f"' "$name")"
  counts="$(head -n 1 <<< "$meta")"
  [ -n "$counts" ] || die "$name: sin conteos de filas"
  [ "$empty" = no ] || [ "$counts" = sin_tablas ] || die "$name: la base dejó de estar vacía durante el backup"
  grep '^mig:' <<< "$meta" | cut -c5- > "$dir/$name.migrations" || true

  plain_sha="$(cat "$dir/.$name.plain.sha")"; plain_size="$(cat "$dir/.$name.plain.size")"
  rm -f "$dir/.$name.plain.sha" "$dir/.$name.plain.size"
  [[ "$plain_sha" =~ ^[0-9a-f]{64}$ ]] && [ "${plain_size:-0}" -gt 0 ] || die "$name: dump vacío"

  {
    echo "${name}_container=$c"
    echo "${name}_server_version=$(psql_q "$c" "$dbvar" -c 'SHOW server_version;' | awk '{print $1}')"
    echo "${name}_pg_dump_version=$(docker exec "$c" pg_dump --version | awk '{print $NF}')"
    echo "${name}_database=$(docker exec "$c" printenv "$dbvar")"
    echo "${name}_empty=$empty"
    echo "${name}_dump_started_at=$started"
    echo "${name}_dump_ended_at=$ended"
    echo "${name}_plain_sha256=$plain_sha"
    echo "${name}_plain_bytes=$plain_size"
    echo "${name}_encrypted_bytes=$(wc -c < "$dir/$name.dump.cms" | tr -d ' ')"
    echo "${name}_row_counts=$counts"
    local kv; for kv in $(sed 1d <<< "$meta" | grep -v '^mig:'); do echo "${name}_$kv"; done
  } >> "$dir/manifest.txt"
}

# ── data ───────────────────────────────────────────────────────────────────
cmd_data() {
  local label="${1:-manual}"
  [[ "$label" =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]] || die "etiqueta inválida '$label' ([a-z0-9-])"
  load_config
  check_cert "$BACKUP_RECIPIENT_CERT"
  require_signing_key
  mkdir -p "$BACKUP_DIR"; chmod 700 "$BACKUP_DIR"
  mkdir "$BACKUP_DIR/.lock" 2>/dev/null || die "hay otro backup en curso ($BACKUP_DIR/.lock)"
  local id partial t0 bytes free f
  id="$(date -u +%Y%m%dT%H%M%SZ)-$label"
  partial="$BACKUP_DIR/.partial-$id"
  add_cleanup "rmdir $(printf %q "$BACKUP_DIR/.lock")"
  add_cleanup "rm -rf $(printf %q "$partial")"
  # PROD-13F: el backup programado cede ante un deploy. Cada lado toma su lock
  # y LUEGO mira el del otro (deploy.sh preflight): al menos uno ve al otro
  if [ "${BACKUP_REFUSE_IF_DEPLOYING:-}" = 1 ] && [ -d "$HERE/.deploy.lock" ]; then
    die "deploy en curso: backup programado omitido"
  fi
  [ ! -e "$BACKUP_DIR/$id" ] || die "ya existe $id"

  # Espacio: el tamaño de las dos bases es una cota superior holgada del cifrado
  bytes=$(( $(psql_q "$BOT_PG_CONTAINER" RECEPCIONISTA_DB_NAME -c 'SELECT pg_database_size(current_database());') \
          + $(psql_q "$MIRUBRO_PG_CONTAINER" POSTGRES_DB -c 'SELECT pg_database_size(current_database());') ))
  free=$(( $(df -Pk "$BACKUP_DIR" | awk 'NR==2 {print $4}') * 1024 ))
  [ "$free" -gt "$bytes" ] || die "espacio insuficiente en $BACKUP_DIR ($free < $bytes bytes)"

  mkdir "$partial"
  t0=$(date +%s)
  {
    echo "format_version=$FORMAT_VERSION"
    echo "set_id=$id"
    echo "label=$label"
    echo "created_at=$(now_utc)"
    echo "host=$(hostname)"
    echo "recipient_cert_sha256=$(sha256_of "$BACKUP_RECIPIENT_CERT")"
    echo "recipient_pubkey_sha256=$(cert_fp "$BACKUP_RECIPIENT_CERT")"
    echo "signer_pubkey_sha256=$TRUSTED_FP"
    local img; img="$(docker container inspect -f '{{.Config.Image}}' mirubro-recepcionista 2>/dev/null || true)"
    echo "bot_image=${img:-ninguna}"
    echo "bot_running=$([ -n "$(docker ps -q --filter "label=$BOT_LABEL")" ] && echo yes || echo no)"
    img="$(docker container inspect -f '{{.Image}}' mirubro-api 2>/dev/null || true)"
    echo "mirubro_api_image=${img:-ninguna}"
    echo "order=mirubro,recepcionista"
  } > "$partial/manifest.txt"
  # Orden deliberado: primero Mi Rubro, después el bot. Si difieren, el bot
  # queda "adelante" (revisiones que Mi Rubro no tiene): `reconcile` las
  # re-encola. Al revés el bot generaría revisiones ya usadas. Runbook §4.
  log "1/2 Mi Rubro ($MIRUBRO_PG_CONTAINER)"
  dump_one mirubro "$MIRUBRO_PG_CONTAINER" POSTGRES_DB "$MR_META_SQL" "$MR_MIG_SQL" "$MR_EMPTY_META_SQL" "$partial"
  log "2/2 recepcionista ($BOT_PG_CONTAINER)"
  dump_one recepcionista "$BOT_PG_CONTAINER" RECEPCIONISTA_DB_NAME "$BOT_META_SQL" "$BOT_MIG_SQL" "$BOT_EMPTY_META_SQL" "$partial"
  echo "duration_seconds=$(( $(date +%s) - t0 ))" >> "$partial/manifest.txt"
  echo "complete=yes" >> "$partial/manifest.txt"
  for f in "${SET_FILES[@]}"; do echo "$(sha256_of "$partial/$f")  $f"; done > "$partial/SHA256SUMS"
  { printf '%s\nset_id=%s\n' "$SET_SIG_CONTEXT" "$id"; cat "$partial/SHA256SUMS"; } | sign_stdin "$partial/SHA256SUMS.sig"
  chmod 600 "$partial"/*
  # Antes de publicar, el set debe pasar la MISMA verificación que en restauración
  ( verify_set "$partial" "" "$id" ) || die "el set generado no pasa su propia verificación"
  mv "$partial" "$BACKUP_DIR/$id"   # publicación atómica: o está completo o no está
  log "OK: $BACKUP_DIR/$id ($(du -sh "$BACKUP_DIR/$id" | cut -f1), $(( $(date +%s) - t0 )) s)"
  echo "$BACKUP_DIR/$id"
}

# ── verificación estricta ──────────────────────────────────────────────────
M=""   # directorio del que se lee el manifiesto (copia privada en restore)
mget() { env_get "$M/manifest.txt" "$1"; }

# Exactamente los archivos del set, todos regulares (ni enlaces ni otra cosa)
check_set_entries() {
  local dir="$1" e b n=0
  local want=("${SET_FILES[@]}" SHA256SUMS SHA256SUMS.sig)
  for e in "$dir"/* "$dir"/.[!.]* "$dir"/..?*; do
    [ -e "$e" ] || [ -L "$e" ] || continue
    b="${e##*/}"
    in_list "$b" "${want[@]}" || die "entrada inesperada en el set: '$b'"
    [ -f "$e" ] && [ ! -L "$e" ] || die "'$b' no es un archivo regular (¿enlace simbólico?)"
    n=$((n + 1))
  done
  [ "$n" = "${#want[@]}" ] || die "set incompleto: $n de ${#want[@]} archivos"
}

check_set_signature() { # dir-con-SHA256SUMS id
  local dir="$1" id="$2"
  [ -f "$dir/SHA256SUMS" ] && [ ! -L "$dir/SHA256SUMS" ] && [ -f "$dir/SHA256SUMS.sig" ] && [ ! -L "$dir/SHA256SUMS.sig" ] \
    || die "set sin SHA256SUMS firmado"
  [ "$(wc -c < "$dir/SHA256SUMS.sig")" -le 1024 ] && [ "$(wc -c < "$dir/SHA256SUMS")" -le 4096 ] || die "SHA256SUMS o firma de tamaño inesperado"
  { printf '%s\nset_id=%s\n' "$SET_SIG_CONTEXT" "$id"; cat "$dir/SHA256SUMS"; } | verify_stdin "$dir/SHA256SUMS.sig" \
    || die "FIRMA INVÁLIDA: el set no fue generado por el servidor de confianza o fue modificado (¿sustituido?)"
}

# SHA256SUMS: exactamente una línea por archivo, en orden, formato estricto.
# $3 = "small": solo los archivos pequeños (copia privada sin los dumps)
check_sums() { # dir-sums dir-archivos [small]
  local sums="$1/SHA256SUMS" files="$2" scope="${3:-all}" i line want got
  local lines=(); mapfile -t lines < "$sums"
  [ "${#lines[@]}" = "${#SET_FILES[@]}" ] || die "SHA256SUMS con ${#lines[@]} líneas (se esperaban ${#SET_FILES[@]})"
  [ "$(tail -c 1 "$sums" | od -An -c | tr -d ' ')" = '\n' ] || die "SHA256SUMS sin fin de línea"
  for i in "${!SET_FILES[@]}"; do
    line="${lines[$i]}"
    [[ "$line" =~ ^([0-9a-f]{64})\ \ (.+)$ ]] && [ "${BASH_REMATCH[2]}" = "${SET_FILES[$i]}" ] \
      || die "SHA256SUMS: línea $((i + 1)) inválida o fuera de orden"
    want="${BASH_REMATCH[1]}"
    [ "$scope" = all ] || [[ "${SET_FILES[$i]}" != *.dump.cms ]] || continue
    got="$(sha256_of "$files/${SET_FILES[$i]}")"
    [ "$got" = "$want" ] || die "checksum inválido: ${SET_FILES[$i]} (set corrupto o alterado)"
  done
}

check_manifest() { # dir-manifiesto dir-dumps id
  local mdir="$1" ddir="$2" id="$3" out name n sha f
  [ "$(wc -c < "$mdir/manifest.txt")" -le 65536 ] || die "manifiesto demasiado grande"
  # Sin retornos de carro en ningún archivo de texto (algunos awk/grep los ocultan)
  for f in manifest.txt SHA256SUMS mirubro.migrations recepcionista.migrations; do
    [ "$(tr -dc '\r' < "$mdir/$f" | wc -c)" = 0 ] || die "$f con retornos de carro (ambiguo)"
  done
  out="$(awk -v allowed="$(manifest_allowed_keys)" '
    BEGIN { n = split(allowed, a, " "); for (i = 1; i <= n; i++) ok[a[i]] = 1 }
    /\r/ { print "retorno de carro en la línea " NR; exit 1 }
    !/^[a-z][a-z0-9_]*=/ { print "línea " NR " inválida"; exit 1 }
    { k = substr($0, 1, index($0, "=") - 1)
      if (!(k in ok)) { print "clave desconocida " k; exit 1 }
      if (k in seen) { print "clave duplicada " k; exit 1 }
      seen[k] = 1; last = $0 }
    END { for (k in ok) if (!(k in seen)) { print "falta " k; exit 1 }
          if (last != "complete=yes") { print "complete=yes no es la última línea"; exit 1 } }' "$mdir/manifest.txt")" \
    || die "manifiesto ambiguo o inválido: $out"
  M="$mdir"
  [ "$(mget format_version)" = "$FORMAT_VERSION" ] || die "formato de set no soportado"
  [ "$(mget set_id)" = "$id" ] || die "el manifiesto es de otro set"
  [ "$(mget signer_pubkey_sha256)" = "$TRUSTED_FP" ] || die "el manifiesto declara otra clave de firma"
  for name in mirubro recepcionista; do
    [[ "$(mget "${name}_plain_sha256")" =~ ^[0-9a-f]{64}$ ]] || die "$name: plain_sha256 inválido"
    [[ "$(mget "${name}_plain_bytes")" =~ ^[1-9][0-9]*$ ]] || die "$name: plain_bytes inválido"
    [[ "$(mget "${name}_migrations")" =~ ^(0|[1-9][0-9]*)$ ]] || die "$name: migrations inválido"
    [[ "$(mget "${name}_server_version")" =~ ^[0-9]+(\.[0-9]+)*$ ]] && [[ "$(mget "${name}_pg_dump_version")" =~ ^[0-9]+(\.[0-9]+)*$ ]] \
      || die "$name: versiones de PostgreSQL inválidas"
    if [ -n "$ddir" ]; then
      [ "$(wc -c < "$ddir/$name.dump.cms" | tr -d ' ')" = "$(mget "${name}_encrypted_bytes")" ] || die "$name: tamaño distinto del manifiesto"
    fi
    # Lista de migraciones: formato, cantidad y hash iguales a los del manifiesto
    n="$(grep -c . "$mdir/$name.migrations" || true)"
    [ "$n" = "$(mget "${name}_migrations")" ] || die "$name: lista de migraciones distinta del manifiesto"
    ! grep -qvE '^[A-Za-z0-9_.-]+$' "$mdir/$name.migrations" || die "$name: lista de migraciones con formato inválido"
    sha="$(paste -sd, "$mdir/$name.migrations" | tr -d '\n' | sha256sum | cut -d' ' -f1)"
    [ "$sha" = "$(mget "${name}_migrations_sha256")" ] || die "$name: hash de migraciones distinto del manifiesto"
    case "$(mget "${name}_empty")" in
      yes) [ "$(mget "${name}_row_counts")" = sin_tablas ] && [ "$n" = 0 ] || die "$name: base vacía incoherente" ;;
      no) ;;
      *) die "$name: empty inválido" ;;
    esac
  done
  [ "$(mget recepcionista_failed_migrations)" = 0 ] || die "recepcionista: el backup tiene migraciones de Prisma fallidas"
}

verify_set() { # dir [clave] [id esperado; default: nombre del dir]
  local dir="$1" key="${2:-}" id="${3:-}" name expected got rc
  require_trusted_pub
  [ -d "$dir" ] && [ ! -L "$dir" ] || die "no existe el set $dir (o es un enlace)"
  [ -n "$id" ] || id="$(basename "$dir")"
  [[ "$id" =~ $SET_RE ]] || die "$id no es un set (¿.partial-? = backup interrumpido)"
  check_set_entries "$dir"
  check_set_signature "$dir" "$id"
  check_sums "$dir" "$dir"
  check_manifest "$dir" "$dir" "$id"
  [ -n "$key" ] || { log "verify: $id íntegro y firmado (sin descifrar)"; return 0; }

  ask_key_pass "$key"
  [ "$(key_fp "$key")" = "$(mget recipient_pubkey_sha256)" ] \
    || die "la clave no corresponde al destinatario de este set (clave incorrecta)"
  for name in mirubro recepcionista; do
    expected="$(mget "${name}_plain_sha256")"
    # Descifra a un hash (nada a disco). OpenSSL emite el texto antes de
    # validar el tag GCM: el código de salida Y el hash deben dar bien
    set +e
    got="$(cms_decrypt "$key" "$dir/$name.dump.cms" | sha256sum | cut -d' ' -f1; exit "${PIPESTATUS[0]}")"
    rc=$?; set -e
    [ "$rc" = 0 ] || die "$name: no se pudo descifrar (clave incorrecta o cifrado alterado)"
    [ "$got" = "$expected" ] || die "$name: SHA-256 del dump distinto del manifiesto (corrupto)"
  done
  log "verify: $id íntegro, firmado y descifrable con la clave dada"
}

cmd_verify() {
  local dir="${1:-}" key=""; shift || true
  [ -n "$dir" ] || die "uso: verify <set> [--key clave.pem] [--signer-pub firma.pub]"
  while [ $# -gt 0 ]; do
    case "$1" in --key) key="$2"; shift 2 ;; --signer-pub) SIGNER_PUB_ARG="$2"; shift 2 ;; *) die "opción desconocida $1" ;; esac
  done
  verify_set "$dir" "$key"
}

# ── list / prune ───────────────────────────────────────────────────────────
complete_sets() { # sets completos (por nombre ⇒ orden cronológico), uno por línea
  local d
  for d in "$BACKUP_DIR"/*/; do
    d="${d%/}"; [ -d "$d" ] && [ ! -L "$d" ] || continue
    [[ "$(basename "$d")" =~ $SET_RE ]] && [ -f "$d/manifest.txt" ] && [ "$(env_get "$d/manifest.txt" complete)" = yes ] && echo "$d"
  done | sort
}

cmd_list() {
  load_config
  local d
  for d in "$BACKUP_DIR"/*/ "$BACKUP_DIR"/.partial-*/; do
    d="${d%/}"; [ -d "$d" ] || continue
    printf '%-48s %-10s %s\n' "$(basename "$d")" \
      "$([ -f "$d/manifest.txt" ] && [ "$(env_get "$d/manifest.txt" complete)" = yes ] && echo completo || echo INCOMPLETO)" \
      "$(du -sh "$d" | cut -f1)"
  done
}

cmd_prune() {
  local dry=no; [ "${1:-}" = --dry-run ] && dry=yes
  load_config
  [ -d "$BACKUP_DIR" ] || die "no existe $BACKUP_DIR"
  local now d id label age keep_days keep_min kept_sched=0 kept_pre=0 removed=0
  now=$(date -u +%s)
  # Del más nuevo al más viejo: los N más nuevos de cada clase se conservan siempre
  while IFS= read -r d; do
    id="$(basename "$d")"; label="${id#*Z-}"
    age=$(( (now - $(date -u -d "$(echo "${id%%Z-*}" | sed -E 's/^(....)(..)(..)T(..)(..)(..)$/\1-\2-\3 \4:\5:\6/')" +%s)) / 86400 ))
    if [[ "$label" == pre-deploy* || "$label" == pre-migrate* || "$label" == pre-restore* ]]; then
      keep_days=$BACKUP_PREDEPLOY_RETENTION_DAYS; keep_min=$BACKUP_PREDEPLOY_KEEP_MIN; kept_pre=$((kept_pre + 1))
      [ "$kept_pre" -le "$keep_min" ] && continue
    else
      keep_days=$BACKUP_RETENTION_DAYS; keep_min=$BACKUP_KEEP_MIN; kept_sched=$((kept_sched + 1))
      [ "$kept_sched" -le "$keep_min" ] && continue
    fi
    [ "$age" -gt "$keep_days" ] || continue
    log "retención: $id ($age días) $([ $dry = yes ] && echo '[dry-run]' || echo eliminado)"
    [ $dry = yes ] || rm -rf -- "$d"
    removed=$((removed + 1))
  done < <(complete_sets | sort -r)
  # Backups interrumpidos (.partial-*) de más de un día: solo cifrado parcial
  while IFS= read -r d; do
    log "retención: $(basename "$d") interrumpido $([ $dry = yes ] && echo '[dry-run]' || echo eliminado)"
    [ $dry = yes ] || rm -rf -- "$d"
  done < <(find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name '.partial-*' -mmin +1440)
  log "retención: $removed set(s) $([ $dry = yes ] && echo 'a eliminar' || echo eliminados); quedan $(( $(complete_sets | grep -c . || true) - $([ $dry = yes ] && echo "$removed" || echo 0) )) completos"
}

# ── restore ────────────────────────────────────────────────────────────────
app_running() { # contenedores que no deben correr durante una restauración en el destino real
  local out="" c
  [ -z "$(docker ps -aq --filter "label=$BOT_LABEL" --filter status=running)$(docker ps -aq --filter "label=$BOT_LABEL" --filter status=restarting)" ] || out+="bot "
  for c in $MIRUBRO_APP_CONTAINERS; do
    case "$(docker container inspect -f '{{.State.Status}}' "$c" 2>/dev/null)" in running|restarting) out+="$c " ;; esac
  done
  echo "$out"
}

# Datos nunca más nuevos que el código: toda migración del backup debe existir
# en la imagen que va a correr sobre ellos. Se comprueba con la lista FIRMADA
# del set, antes de escribir nada
check_image_compat() { # nombre imagen
  local name="$1" image="$2" missing
  [ "$(mget "${name}_migrations")" != 0 ] || { log "compatibilidad: $name vacío en el backup (sin migraciones que exigir)"; return 0; }
  if [ "$name" = recepcionista ]; then
    image="${image/#agenterecep:/agenterecep-migrate:}"   # las migraciones están en la imagen de migrate
    docker image inspect "$image" >/dev/null 2>&1 || die "no existe la imagen local $image"
    missing="$(LC_ALL=C comm -23 <(LC_ALL=C sort "$M/$name.migrations") \
      <(docker run --rm --network none --entrypoint sh "$image" -c 'ls /app/prisma/migrations' | grep -E '^[0-9]{14}_' | LC_ALL=C sort -u))"
  else
    docker image inspect "$image" >/dev/null 2>&1 || die "no existe la imagen local $image"
    missing="$(LC_ALL=C comm -23 <(LC_ALL=C sort "$M/$name.migrations") \
      <(docker run --rm --network none --entrypoint python "$image" -c '
import pathlib, sysconfig
for root in ("/app", sysconfig.get_paths()["purelib"]):
    for p in pathlib.Path(root).rglob("migrations/[0-9]*.py"):
        print(p.parent.parent.name + "." + p.stem)' | LC_ALL=C sort -u))"
  fi
  [ -z "$missing" ] || die "la imagen $image no conoce migraciones del backup de $name: $(echo $missing | head -c 600) (nada se escribió)"
  log "compatibilidad: $image conoce todas las migraciones del backup de $name"
}

check_pg_versions() { # nombre contenedor var-db
  local name="$1" c="$2" dbvar="$3" dump srv tsrv trest
  dump="$(mget "${name}_pg_dump_version")"; dump="${dump%%.*}"
  srv="$(mget "${name}_server_version")"; srv="${srv%%.*}"
  tsrv=$(( $(psql_q "$c" "$dbvar" -c 'SHOW server_version_num;') / 10000 ))
  trest="$(docker exec "$c" pg_restore --version | awk '{print $NF}' | cut -d. -f1)"
  [[ "$trest" =~ ^[0-9]+$ ]] || die "$name: no se pudo leer la versión de pg_restore en $c"
  [ "$trest" -ge "$dump" ] || die "$name: pg_restore $trest en $c no lee dumps de pg_dump $dump (nada se escribió)"
  [ "$tsrv" -ge "$srv" ] || die "$name: PostgreSQL $tsrv en $c es más viejo que el origen ($srv) (nada se escribió)"
}

# Descifra el dump DENTRO del contenedor destino (archivo 600 en su /tmp) y
# verifica que esos bytes, los que leerá pg_restore, sean exactamente los del
# manifiesto firmado. Un fallo de descifrado o de hash aborta antes de restaurar
staged_path() { echo "/tmp/mirubro-restore-$1-$2.dump"; }
stage_plain() { # set nombre contenedor clave rid
  local dir="$1" name="$2" c="$3" key="$4" rid="$5" free got rc
  free=$(( $(docker exec "$c" sh -c 'df -Pk /tmp' | awk 'NR==2 {print $4}') * 1024 ))
  [ "$free" -gt $(( $(mget "${name}_plain_bytes") + 67108864 )) ] || die "$name: espacio insuficiente en /tmp de $c"
  add_cleanup "docker exec -e RC_RID=$(printf %q "$rid") -e RC_NAME=$(printf %q "$name") $(printf %q "$c") sh -c 'rm -f \"/tmp/mirubro-restore-\$RC_RID-\$RC_NAME.dump\"'"
  set +e
  cms_decrypt "$key" "$dir/$name.dump.cms" \
    | docker exec -i -e RC_RID="$rid" -e RC_NAME="$name" "$c" sh -c 'umask 077; cat > "/tmp/mirubro-restore-$RC_RID-$RC_NAME.dump"'
  rc=("${PIPESTATUS[@]}"); set -e
  [ "${rc[0]}" = 0 ] || die "$name: no se pudo descifrar (clave incorrecta o cifrado alterado): nada se restauró"
  [ "${rc[1]}" = 0 ] || die "$name: no se pudo escribir el dump en $c"
  got="$(docker exec -e RC_RID="$rid" -e RC_NAME="$name" "$c" sh -c 'sha256sum "/tmp/mirubro-restore-$RC_RID-$RC_NAME.dump"' | cut -d' ' -f1)"
  [ "$got" = "$(mget "${name}_plain_sha256")" ] || die "$name: el dump descifrado no coincide con el manifiesto firmado: nada se restauró"
  log "$name: dump descifrado y verificado en $c ($(mget "${name}_plain_bytes") bytes)"
}

restore_one() { # nombre contenedor var-db rid [rol]
  local name="$1" c="$2" dbvar="$3" rid="$4" role="${5:-}" t0
  local args="--exit-on-error --single-transaction --no-owner --no-privileges"
  [ -z "$role" ] || args+=" --role=$role"
  t0=$(date +%s)
  docker exec -e RC_RID="$rid" -e RC_NAME="$name" -e RC_ARGS="$args" "$c" sh -c \
    'export PGPASSWORD="$POSTGRES_PASSWORD"; db="$(printenv "$0")"; exec pg_restore -h 127.0.0.1 -U "$POSTGRES_USER" -d "$db" $RC_ARGS "/tmp/mirubro-restore-$RC_RID-$RC_NAME.dump"' \
    "$dbvar" >/dev/null || { log "$name: pg_restore falló; transacción revertida, la base quedó vacía"; return 1; }
  echo "${name}_restore_seconds=$(( $(date +%s) - t0 ))"
}

check_counts() { # nombre contenedor var-db
  local name="$1" c="$2" dbvar="$3" want got
  want="$(mget "${name}_row_counts")"
  got="$(psql_q "$c" "$dbvar" -c "$COUNTS_SQL")"
  [ "$want" = "$got" ] || { diff <(tr ' ' '\n' <<< "$want") <(tr ' ' '\n' <<< "$got") >&2 || true; die "$name: conteos de filas distintos del manifiesto"; }
  log "$name: $( [ "$got" = sin_tablas ] && echo 0 || tr ' ' '\n' <<< "$got" | grep -c .) tablas, conteos idénticos al manifiesto"
}

check_migrations() { # nombre contenedor var-db
  local name="$1" c="$2" dbvar="$3" sql got k want
  [ "$(mget "${name}_empty")" = no ] || return 0
  if [ "$name" = recepcionista ]; then sql="$BOT_META_SQL"; else sql="$MR_META_SQL"; fi
  got="$(psql_q "$c" "$dbvar" -c "$sql" | tr '\n' ' ')"
  for k in migrations migrations_sha256; do
    want="$(mget "${name}_$k")"
    [[ " $got " == *" $k=$want "* ]] || die "$name: $k restaurado distinto del manifiesto"
  done
}

cmd_restore() {
  local dir="" key="" bot_image="" mr_image="" mode=disposable only="" confirm_partial="" name
  dir="${1:-}"; shift || true
  while [ $# -gt 0 ]; do
    case "$1" in
      --key) key="$2"; shift 2 ;;
      --bot-image) bot_image="$2"; shift 2 ;;
      --mirubro-image) mr_image="$2"; shift 2 ;;
      --into-empty-production) mode=production; shift ;;
      --only) only="$2"; shift 2 ;;
      --confirm-partial) confirm_partial="$2"; shift 2 ;;
      --signer-pub) SIGNER_PUB_ARG="$2"; shift 2 ;;
      *) die "opción desconocida $1" ;;
    esac
  done
  [ -n "$dir" ] && [ -n "$key" ] || die "uso: restore <set> --key clave.pem [...]"
  dir="${dir%/}"
  local id; id="$(basename "$dir")"
  case "$only" in
    "") ;;
    bot|mirubro) [ "$confirm_partial" = "$id" ] \
      || die "--only $only restaura UNA sola base: confirmar con --confirm-partial $id (runbook §7)" ;;
    *) die "--only bot|mirubro" ;;
  esac
  load_config

  # 1. Estructura, firma y checksums del set; luego copia PRIVADA de los
  #    archivos pequeños (manifiesto, listas, firma) re-verificada: todo lo
  #    que sigue se lee de esa copia, no del almacenamiento
  verify_set "$dir"
  local stage; stage="$(private_tmpdir)"; add_cleanup "rm -rf $(printf %q "$stage")"
  cp "$dir/manifest.txt" "$dir/SHA256SUMS" "$dir/SHA256SUMS.sig" "$dir/mirubro.migrations" "$dir/recepcionista.migrations" "$stage/"
  check_set_signature "$stage" "$id"
  check_sums "$stage" "$stage" small
  check_manifest "$stage" "$dir" "$id"
  M="$stage"

  ask_key_pass "$key"
  [ "$(key_fp "$key")" = "$(mget recipient_pubkey_sha256)" ] || die "la clave no corresponde al destinatario de este set"

  local names=() scope=both
  [ "$only" = bot ] || names+=(mirubro)
  [ "$only" = mirubro ] || names+=(recepcionista)
  [ -z "$only" ] || scope="$only"

  # 2. Compatibilidad de imágenes ANTES de escribir (obligatoria en producción)
  if [ "$mode" = production ]; then
    in_list mirubro "${names[@]}" && { [ -n "$mr_image" ] || die "producción: falta --mirubro-image (compatibilidad antes de escribir)"; }
    in_list recepcionista "${names[@]}" && { [ -n "$bot_image" ] || die "producción: falta --bot-image (compatibilidad antes de escribir)"; }
  fi
  if in_list mirubro "${names[@]}" && [ -n "$mr_image" ]; then check_image_compat mirubro "$mr_image"; fi
  if in_list recepcionista "${names[@]}" && [ -n "$bot_image" ]; then check_image_compat recepcionista "$bot_image"; fi

  # 3. Destino
  local bot_c mr_c mr_dbvar bot_role
  bot_role="$(mget recepcionista_database)"   # el rol de la app se llama como su base (13B)
  if [ "$mode" = disposable ]; then
    name="mirubro-restore-$(date -u +%Y%m%dt%H%M%Sz)"
    log "instancia descartable $name ($RESTORE_IMAGE, sin red)"
    docker volume create --label "$RESTORE_LABEL=true" "$name" >/dev/null
    docker run -d --name "$name" --label "$RESTORE_LABEL=true" --label "com.mirubro.backup.set=$id" \
      --network none -v "$name:/var/lib/postgresql/data" \
      -e POSTGRES_USER=restore_admin -e POSTGRES_DB=postgres \
      -e POSTGRES_PASSWORD="$(openssl rand -hex 24)" \
      -e RECEPCIONISTA_DB_NAME="$bot_role" -e MIRUBRO_DB_NAME="$(mget mirubro_database)" \
      "$RESTORE_IMAGE" >/dev/null
    local i; for i in $(seq 1 60); do
      psql_q "$name" POSTGRES_DB -c 'SELECT 1' >/dev/null 2>&1 && break; sleep 1
    done
    sleep 2; psql_q "$name" POSTGRES_DB -c 'SELECT 1' >/dev/null || die "la instancia descartable no arrancó"
    # Rol de la app sin login (dueño de los objetos del bot, como en producción)
    psql_q "$name" POSTGRES_DB -v r="$bot_role" -v db="$bot_role" -v mdb="$(mget mirubro_database)" <<'SQL'
CREATE ROLE :"r" NOLOGIN;
CREATE DATABASE :"db" OWNER :"r";
CREATE DATABASE :"mdb";
SQL
    psql_q "$name" RECEPCIONISTA_DB_NAME -v r="$bot_role" <<< 'ALTER SCHEMA public OWNER TO :"r";'
    bot_c="$name"; mr_c="$name"; mr_dbvar=MIRUBRO_DB_NAME
    echo "restore_target=$name"
  else
    local running; running="$(app_running)"
    [ -z "$running" ] || die "detener antes de restaurar en producción: $running(runbook §7)"
    bot_c="$BOT_PG_CONTAINER"; mr_c="$MIRUBRO_PG_CONTAINER"; mr_dbvar=POSTGRES_DB
    if in_list recepcionista "${names[@]}"; then
      [ "$(db_table_count "$bot_c" RECEPCIONISTA_DB_NAME)" = 0 ] \
        || die "la base del bot en $bot_c NO está vacía: nunca se sobrescribe (crear volumen nuevo, runbook §7)"
      [ "$(docker exec "$bot_c" printenv RECEPCIONISTA_DB_USER)" = "$bot_role" ] || die "rol de la app distinto del manifiesto"
    fi
    if in_list mirubro "${names[@]}"; then
      [ "$(db_table_count "$mr_c" POSTGRES_DB)" = 0 ] \
        || die "la base de Mi Rubro en $mr_c NO está vacía: nunca se sobrescribe (runbook §7)"
    fi
    echo "restore_target=production"
  fi
  for name in "${names[@]}"; do
    if [ "$name" = mirubro ]; then check_pg_versions mirubro "$mr_c" "$mr_dbvar"
    else check_pg_versions recepcionista "$bot_c" RECEPCIONISTA_DB_NAME; fi
  done

  # 4. Ambos dumps descifrados y verificados ANTES de restaurar cualquiera:
  #    un dump dañado no deja una base restaurada y la otra no
  local rid; rid="$(openssl rand -hex 16)"
  for name in "${names[@]}"; do
    if [ "$name" = mirubro ]; then stage_plain "$dir" mirubro "$mr_c" "$key" "$rid"
    else stage_plain "$dir" recepcionista "$bot_c" "$key" "$rid"; fi
  done

  # 5. Restauración (una transacción por base) y comprobaciones
  local at; at="$(now_utc)"
  if in_list mirubro "${names[@]}"; then
    log "restaurando Mi Rubro en $mr_c"
    restore_one mirubro "$mr_c" "$mr_dbvar" "$rid" || die "Mi Rubro no se restauró (nada quedó escrito)"
    check_counts mirubro "$mr_c" "$mr_dbvar"
    check_migrations mirubro "$mr_c" "$mr_dbvar"
  fi
  if in_list recepcionista "${names[@]}"; then
    log "restaurando recepcionista en $bot_c"
    restore_one recepcionista "$bot_c" RECEPCIONISTA_DB_NAME "$rid" "$bot_role" \
      || die "recepcionista: falló DESPUÉS de restaurar Mi Rubro: reintentar solo el bot con --only bot --confirm-partial $id (el bot no arranca hasta reconciliar)"
    check_counts recepcionista "$bot_c" RECEPCIONISTA_DB_NAME
    check_migrations recepcionista "$bot_c" RECEPCIONISTA_DB_NAME
  fi
  # 6. Marca de restauración en AMBAS bases (también en la no restaurada):
  #    ata reconcile a esta restauración y bloquea el arranque normal del bot
  local marker; marker="$(make_marker "$id" "$rid" "$scope" restored "$at")"
  set_marker "$bot_c" RECEPCIONISTA_DB_NAME "$marker"
  set_marker "$mr_c" "$mr_dbvar" "$marker"
  echo "restore_id=$rid"
  echo "restore_scope=$scope"
  log "OK: set $id restaurado (restore_id $rid). Nada se inició. Siguiente: reconcile → reconcile-apply → arranque en cuarentena (runbook §6)"
}

cmd_restore_cleanup() {
  local name="${1:-}"
  [[ "$name" =~ ^mirubro-restore-[0-9a-z]+$ ]] || die "uso: restore-cleanup mirubro-restore-<id>"
  [ "$(docker container inspect -f "{{ index .Config.Labels \"$RESTORE_LABEL\" }}" "$name" 2>/dev/null)" = true ] \
    || die "$name no es una instancia descartable de restauración: no se borra"
  [ "$(docker volume inspect -f "{{ index .Labels \"$RESTORE_LABEL\" }}" "$name" 2>/dev/null)" = true ] \
    || die "el volumen $name no tiene la etiqueta de restauración: no se borra"
  docker rm -f "$name" >/dev/null
  docker volume rm "$name" >/dev/null
  log "eliminados contenedor y volumen $name (datos restaurados descartados)"
}

# Destinos de reconcile / estado: instancia descartable (--container) o producción
resolve_targets() { # [contenedor]
  if [ -n "${1:-}" ]; then
    [ "$(docker container inspect -f "{{ index .Config.Labels \"$RESTORE_LABEL\" }}" "$1" 2>/dev/null)" = true ] \
      || die "$1 no es una instancia de restauración"
    BC="$1"; MC="$1"; MV=MIRUBRO_DB_NAME
  else
    BC="${BOT_PG_CONTAINER:-$(config_value BOT_PG_CONTAINER)}"; : "${BC:=mirubro-recepcionista-postgres}"
    MC="${MIRUBRO_PG_CONTAINER:-$(config_value MIRUBRO_PG_CONTAINER)}"; : "${MC:=mirubro-postgres}"
    MV=POSTGRES_DB
  fi
}

# restore-state: lo usa deploy.sh (no requiere backup.env)
cmd_restore_state() {
  local container=""
  while [ $# -gt 0 ]; do case "$1" in --container) container="$2"; shift 2 ;; *) die "opción desconocida $1" ;; esac; done
  resolve_targets "$container"
  local m; m="$(db_marker "$BC" RECEPCIONISTA_DB_NAME)" || die "no se pudo leer la base del bot en $BC"
  if [ -z "$m" ]; then echo none
  elif [[ "$m" =~ $MARKER_RE ]]; then echo "${BASH_REMATCH[4]}"
  else echo invalid
  fi
}

cmd_restore_release() {
  local container="" confirm=""
  while [ $# -gt 0 ]; do
    case "$1" in --container) container="$2"; shift 2 ;; --confirm) confirm="$2"; shift 2 ;; *) die "opción desconocida $1" ;; esac
  done
  resolve_targets "$container"
  local bm mm
  bm="$(db_marker "$BC" RECEPCIONISTA_DB_NAME)"; mm="$(db_marker "$MC" "$MV")"
  [[ "$bm" =~ $MARKER_RE ]] || die "la base del bot no tiene una restauración pendiente"
  local set="${BASH_REMATCH[1]}" rid="${BASH_REMATCH[2]}" scope="${BASH_REMATCH[3]}" state="${BASH_REMATCH[4]}" at="${BASH_REMATCH[5]}"
  [ "$state" = reconciled ] || die "estado '$state': primero reconcile-apply"
  [ "$confirm" = "$rid" ] || die "confirmar con --confirm $rid"
  local new; new="$(make_marker "$set" "$rid" "$scope" released "$at")"
  set_marker "$BC" RECEPCIONISTA_DB_NAME "$new"
  [[ "$mm" =~ $MARKER_RE ]] && [ "${BASH_REMATCH[2]}" = "$rid" ] && set_marker "$MC" "$MV" "$new"
  log "restauración $rid liberada: el bot puede desplegarse sin cuarentena"
}

# ── verify-credentials ─────────────────────────────────────────────────────
# ¿La clave Fernet RECUPERADA (juego de secretos) descifra las credenciales
# de la base RESTAURADA? Corre la imagen de Mi Rubro dentro del espacio de red
# de la instancia descartable (sigue sin red) con el .env recuperado;
# `provision_agent --verify-secrets` es de solo lectura e informa cantidades.
cmd_verify_credentials() {
  local c="${1:-}" image="" envf=""; shift || true
  while [ $# -gt 0 ]; do
    case "$1" in --mirubro-image) image="$2"; shift 2 ;; --env-file) envf="$2"; shift 2 ;; *) die "opción desconocida $1" ;; esac
  done
  [ -n "$c" ] && [ -n "$image" ] && [ -f "$envf" ] \
    || die "uso: verify-credentials <instancia> --mirubro-image img --env-file services-api.env-recuperado"
  [ "$(docker container inspect -f "{{ index .Config.Labels \"$RESTORE_LABEL\" }}" "$c" 2>/dev/null)" = true ] \
    || die "$c no es una instancia de restauración"
  [ -n "$(env_get "$envf" AGENT_SECRET_ENCRYPTION_KEY)" ] || die "$envf sin AGENT_SECRET_ENCRYPTION_KEY"
  docker exec "$c" sh -c 'printf "POSTGRES_PASSWORD=%s\nPOSTGRES_USER=%s\nPOSTGRES_DB=%s\n" "$POSTGRES_PASSWORD" "$POSTGRES_USER" "$MIRUBRO_DB_NAME"' \
    | docker run --rm -i --network "container:$c" --env-file "$envf" \
        -e POSTGRES_HOST=127.0.0.1 -e AGENT_TAKEOVER_ENABLED=false -e AGENT_INTEGRATION_ENABLED=false \
        --entrypoint sh "$image" -c 'set -a; . /dev/stdin; set +a; exec python manage.py provision_agent --verify-secrets' \
    || die "las credenciales restauradas NO se descifran con la clave recuperada"
}

# ── reconcile ──────────────────────────────────────────────────────────────
# Solo lectura sobre ambas bases. Exporta identificadores, dueños (comercio,
# número, instancia) y versiones —ningún texto de mensajes, nombre ni
# teléfono— ordenados, para que el mismo estado dé el mismo hash.
#
# Identidades auditadas (13E.1):
#   Mi Rubro LeadAgentState: único por (agent_instance, external_lead_id)
#   Mi Rubro ConversationControl: único por (business, external_conversation_id)
#   Mi Rubro LeadStaffMessage.client_message_id: único global
#   Mi Rubro AgentAIExecution: único por (agent_instance, event_id)
#   Bot: una base por instancia; Lead.id / clientMessageId / eventId /
#        externalConversationId únicos en la base
# Por eso Mi Rubro se filtra por la instancia del bot y cada cruce exige
# además el mismo comercio, número y conversación; si no coinciden, MANUAL.
reconcile_export() { # bc mc mv instancia dir
  local bc="$1" mc="$2" mv="$3" inst="$4" t="$5" wm
  [ "$(psql_q "$mc" "$mv" -v inst="$inst" <<< "SELECT count(*) FROM leads_agentinstance WHERE external_id = :'inst';")" = 1 ] \
    || die "Mi Rubro no tiene la instancia de agente '$inst'"
  {
    echo "bot_identity=$(db_identity "$bc" RECEPCIONISTA_DB_NAME)"
    echo "bot_marker=$(db_marker "$bc" RECEPCIONISTA_DB_NAME)"
    echo "mr_identity=$(db_identity "$mc" "$mv")"
    echo "mr_marker=$(db_marker "$mc" "$mv")"
  } > "$t/ids"
  psql_q "$bc" RECEPCIONISTA_DB_NAME -F, > "$t/bot_leads" <<'SQL'
SELECT l.id, coalesce(c."businessId"::text, '-'), coalesce(l."phoneNumberId", '-'), coalesce(l."externalConversationId", '-'),
  coalesce(l."syncRevision", 0), coalesce(o."targetVersion", 0), coalesce(o."ackedVersion", 0),
  CASE WHEN o.id IS NULL THEN 'none' WHEN o."deadAt" IS NULL THEN 'live' ELSE 'dead' END
FROM "Lead" l JOIN "Conversation" c ON c.id = l."conversationId"
LEFT JOIN "IntegrationOutbox" o ON o."leadId" = l.id AND o.target = 'mirubro'
ORDER BY l.id;
SQL
  psql_q "$bc" RECEPCIONISTA_DB_NAME -F, > "$t/bot_hmd" <<'SQL'
SELECT h.id, h."clientMessageId", CASE WHEN h."acceptedAt" IS NOT NULL THEN 'accepted' WHEN h."deadAt" IS NOT NULL THEN 'dead' ELSE 'pending' END,
  coalesce(c."businessId"::text, '-')
FROM "HumanMessageDelivery" h JOIN "Conversation" c ON c.id = h."conversationId" ORDER BY h.id;
SQL
  psql_q "$bc" RECEPCIONISTA_DB_NAME -F, > "$t/bot_conv" <<'SQL'
SELECT c.id, coalesce(c."businessId"::text, '-'), c."externalConversationId", c."botPauseVersion",
  CASE WHEN c."botPausedAt" IS NULL THEN 'active' ELSE 'paused' END
FROM "Conversation" c WHERE c."externalConversationId" IS NOT NULL ORDER BY c.id;
SQL
  psql_q "$bc" RECEPCIONISTA_DB_NAME -F, -v inst="$inst" > "$t/bot_tel" <<'SQL'
SELECT t.id, t."eventId", t.state, CASE WHEN t."agentInstanceId" = :'inst' THEN 'own' ELSE 'other' END
FROM "AIExecutionTelemetry" t ORDER BY t.id;
SQL
  psql_q "$bc" RECEPCIONISTA_DB_NAME > "$t/bot_msgs" <<'SQL'
SELECT 'pending=' || count(*) FILTER (WHERE role = 'user' AND "handledAt" IS NULL)
  || ' watermark=' || coalesce(to_char(max("timestamp"), 'YYYY-MM-DD"T"HH24:MI:SS.MS'), '-') FROM "Message";
SQL
  wm="$(sed -E 's/.*watermark=//' "$t/bot_msgs")"; [ "$wm" != - ] || wm=-infinity
  psql_q "$mc" "$mv" -F, -v inst="$inst" > "$t/mr_leads" <<'SQL'
SELECT s.external_lead_id, s.applied_version, l.business_id, ch.phone_number_id, s.external_conversation_id
FROM leads_leadagentstate s JOIN leads_agentinstance i ON i.id = s.agent_instance_id
JOIN leads_agentchannel ch ON ch.id = s.channel_id JOIN leads_lead l ON l.id = s.lead_id
WHERE i.external_id = :'inst' ORDER BY 1, 3;
SQL
  psql_q "$mc" "$mv" -F, -v inst="$inst" > "$t/mr_staff" <<'SQL'
SELECT m.client_message_id, m.status, l.business_id FROM leads_leadstaffmessage m JOIN leads_lead l ON l.id = m.lead_id
WHERE EXISTS (SELECT 1 FROM leads_leadagentstate s JOIN leads_agentinstance i ON i.id = s.agent_instance_id
  WHERE s.lead_id = m.lead_id AND i.external_id = :'inst') ORDER BY 1;
SQL
  psql_q "$mc" "$mv" -F, -v inst="$inst" > "$t/mr_ctrl" <<'SQL'
SELECT c.business_id, c.external_conversation_id, c.agent_applied_version, c.state FROM leads_conversationcontrol c
WHERE c.business_id IN (SELECT ch.business_id FROM leads_agentchannel ch JOIN leads_agentinstance i ON i.id = ch.agent_instance_id
  WHERE i.external_id = :'inst') ORDER BY 1, 2;
SQL
  psql_q "$mc" "$mv" -F, -v inst="$inst" > "$t/mr_ai" <<'SQL'
SELECT e.event_id FROM leads_agentaiexecution e JOIN leads_agentinstance i ON i.id = e.agent_instance_id
WHERE i.external_id = :'inst' ORDER BY 1;
SQL
  # Recibos de consumo (autorizaciones de IA por interacción) posteriores al
  # último mensaje del bot restaurado: operaciones que el bot ya no conoce
  psql_q "$mc" "$mv" -v inst="$inst" -v wm="$wm" > "$t/mr_receipts" <<'SQL'
SELECT 'receipts_after_bot_watermark=' || count(*) FROM appointments_appointmentaiusageauthorization a
WHERE a.business_id IN (SELECT ch.business_id FROM leads_agentchannel ch JOIN leads_agentinstance i ON i.id = ch.agent_instance_id
  WHERE i.external_id = :'inst') AND a.occurred_at > (:'wm' || CASE WHEN :'wm' = '-infinity' THEN '' ELSE 'Z' END)::timestamptz;
SQL
}

state_hash() { # dir
  local t="$1" f
  for f in ids bot_leads bot_hmd bot_conv bot_tel bot_msgs mr_leads mr_staff mr_ctrl mr_ai mr_receipts; do
    printf '== %s\n' "$f"; cat "$t/$f"
  done | sha256sum | cut -d' ' -f1
}

# Clasificación (awk). Escribe operaciones con su estado esperado (precondición)
# y casos MANUAL; nunca SQL. Ante cualquier duda (formato, dueño, identidad
# repetida, falta de outbox): MANUAL, sin operación.
RECONCILE_AWK="$(cat <<'AWK'
function isuuid(s) { return s ~ /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/ }
function isint(s) { return s ~ /^[0-9]+$/ }
function op(type, id, a, b, c, d) { nops++; printf "op\t%d\t%s\t%s\t%s\t%s\t%s\t%s\n", nops, type, id, a, b, c, d > opsfile }
function manual(cat, id, detail) { nman++; cnt[cat]++; printf "manual\t%s\t%s\t%s\n", cat, id, detail > opsfile }
BEGIN { FS = ","; printf "" > opsfile }
FILENAME ~ /\/mr_leads$/ { k = $1; mrn[k]++; if (mrn[k] == 1) mlist[++nm] = k; mv[k] = $2; mb[k] = $3; mp[k] = $4; mc[k] = $5; next }
FILENAME ~ /\/bot_leads$/ { k = $1; bn[k]++; if (bn[k] == 1) blist[++nb] = k; bb[k] = $2; bp[k] = $3; bc[k] = $4; brev[k] = $5; btv[k] = $6; back[k] = $7; bost[k] = $8; next }
FILENAME ~ /\/mr_staff$/ { k = $1; if (!(k in ms)) mslist[++nms] = k; ms[k] = $2; next }
FILENAME ~ /\/bot_hmd$/ { hlist[++nh] = $1; hcm[$1] = $2; hst[$1] = $3; bcm[$2] = 1; next }
FILENAME ~ /\/mr_ctrl$/ { k = $1 SUBSEP $2; mclist[++nmc] = k; mcv[k] = $3; mcs[k] = $4; next }
FILENAME ~ /\/bot_conv$/ { k = $2 SUBSEP $3; bcn[k]++; bcid[k] = $1; bcv[k] = $4; bcs[k] = $5; bext[$3] = 1; next }
FILENAME ~ /\/mr_ai$/ { mai[$1] = 1; next }
FILENAME ~ /\/bot_tel$/ { tlist[++nt] = $1; tev[$1] = $2; tst[$1] = $3; town[$1] = $4; next }
END {
  # Leads: revisión del bot (rev) vs versión aplicada en Mi Rubro (ma), mismo dueño
  for (i = 1; i <= nb; i++) {
    id = blist[i]
    if (!isuuid(id) || !isint(brev[id]) || !isint(btv[id]) || !isint(back[id])) { manual("L_malformed_MANUAL", "lead-" i, "identificador o versiones con formato inesperado"); continue }
    if (bn[id] > 1 || ((id in mrn) && mrn[id] > 1)) { manual("L_ambiguous_MANUAL", id, "identidad repetida"); continue }
    if (bb[id] == "-") { manual("L_unowned_MANUAL", id, "conversación sin comercio verificado (PROD-05A)"); continue }
    rev = brev[id] + 0; tv = btv[id] + 0; ack = back[id] + 0; ost = bost[id]
    if (!(id in mrn)) {
      if (rev > 0 && ack > 0) {
        if (ost == "none") { manual("L_bot_only_no_outbox_MANUAL", id, "revisión confirmada sin fila de outbox"); continue }
        op("outbox_resend", id, rev, tv, ack, 0); cnt["L_bot_only_acked_RESEND"]++
      } else cnt["L_bot_only_pending"]++
      continue
    }
    if (mb[id] != bb[id] || mp[id] != bp[id] || mc[id] != bc[id]) { manual("L_ownership_mismatch_MANUAL", id, "comercio, número o conversación distintos en Mi Rubro"); continue }
    if (!isint(mv[id])) { manual("L_malformed_MANUAL", id, "versión de Mi Rubro inválida"); continue }
    ma = mv[id] + 0
    if (rev == ma) { cnt["L_equal"]++; continue }
    if (ost == "none") { manual("L_no_outbox_MANUAL", id, "versiones distintas y sin fila de outbox"); continue }
    if (rev > ma) {
      if (ack > ma) { op("outbox_resend", id, rev, tv, ack, ma); cnt["L_bot_ahead_acked_RESEND"]++ }
      else cnt["L_bot_ahead_pending"]++
      continue
    }
    # Mi Rubro adelante: su versión viene de revisiones posteriores del MISMO
    # lead (snapshots acumulativos), perdidas con el backup del bot. Se adopta
    # la versión (no se reenvía contenido viejo ni se reusan revisiones)
    if (rev == 0) { manual("L_mr_ahead_never_synced_MANUAL", id, "Mi Rubro v" ma ", el bot nunca lo sincronizó"); continue }
    op("lead_adopt", id, rev, tv, ack, ma); cnt["L_mr_ahead_ADOPT"]++
  }
  for (i = 1; i <= nm; i++) { id = mlist[i]; if (!(id in bn)) manual("L_mr_only_MANUAL", id, "en Mi Rubro (v" mv[id] ") y no en el bot") }
  # Mensajes humanos: lo pendiente en el bot pudo salir después del backup
  # (Meta no deduplica) → nunca se envía; el equipo lo reescribe si hace falta
  for (i = 1; i <= nh; i++) {
    id = hlist[i]
    if (hst[id] == "pending") {
      if (!isuuid(id)) { manual("H_malformed_MANUAL", "hmd-" i, "identificador inválido: entrega pendiente sin cuarentena"); continue }
      op("hmd_quarantine", id, "-", "-", "-", "-"); cnt["H_bot_pending_QUARANTINE"]++
    } else cnt["H_bot_" hst[id]]++
  }
  for (i = 1; i <= nms; i++) {
    k = mslist[i]; if (k in bcm) continue
    if (ms[k] == "delivered" || ms[k] == "queued") manual("H_mr_queued_missing_in_bot_MANUAL", k, "Mi Rubro lo cree encolado y el bot no lo tiene (reescribir)")
    else cnt["H_mr_" ms[k] "_not_in_bot"]++
  }
  # Toma humana: identidad (comercio, conversación). Si Mi Rubro la tiene
  # tomada y el bot no, se pausa en el bot (dirección segura: el bot calla)
  for (i = 1; i <= nmc; i++) {
    k = mclist[i]; split(k, kk, SUBSEP); taken = (mcs[k] == "taken" || mcs[k] == "takeover_pending")
    if (!(k in bcn)) {
      if (taken && (kk[2] in bext)) manual("T_business_mismatch_MANUAL", kk[1] ":" kk[2], "tomada en Mi Rubro; en el bot la conversación es de otro comercio o no tiene comercio")
      else cnt["T_mr_only"]++
      continue
    }
    if (bcn[k] > 1 || !isuuid(bcid[k]) || !isint(bcv[k])) { manual("T_ambiguous_MANUAL", kk[1] ":" kk[2], "identidad repetida o inválida"); continue }
    if (taken && bcs[k] == "active") { op("conv_pause", bcid[k], bcv[k], "-", "-", "-"); cnt["T_mr_taken_bot_active_PAUSE"]++ }
    else if (!taken && bcs[k] == "paused") cnt["T_bot_paused_mr_active_REVIEW"]++
    else if (mcv[k] + 0 != bcv[k] + 0) cnt["T_version_differs_selfheals"]++
    else cnt["T_equal"]++
  }
  # Telemetría / consumo: idempotente por (instancia, event_id) en Mi Rubro.
  # 'sent' que Mi Rubro no tiene (Mi Rubro más viejo) se re-encola: sin eso
  # el consumo quedaría sin registrar; reenviarla no duplica
  for (i = 1; i <= nt; i++) {
    id = tlist[i]
    if (town[id] != "own") { cnt["A_other_instance_IGNORED"]++; continue }
    if (tev[id] in mai) { cnt["A_in_both"]++; continue }
    if (tst[id] == "sent") {
      if (!isuuid(id)) { manual("A_malformed_MANUAL", "tel-" i, "identificador inválido"); continue }
      op("telemetry_resend", id, "-", "-", "-", "-"); cnt["A_sent_missing_in_mr_RESEND"]++
    } else if (tst[id] == "dead") cnt["A_dead"]++
    else cnt["A_pending_will_send"]++
  }
  printf "%d %d\n", nops, nman > countsfile
  n = 0; for (k in cnt) keys[++n] = k
  for (i = 1; i <= n; i++) for (j = i + 1; j <= n; j++) if (keys[j] < keys[i]) { s = keys[i]; keys[i] = keys[j]; keys[j] = s }
  for (i = 1; i <= n; i++) printf "%-40s %d\n", keys[i], cnt[keys[i]]
}
AWK
)"

# Marcas de restauración de ambas bases: deben ser de la MISMA restauración
read_markers() { # bc mc mv → RM_SET RM_RID RM_SCOPE RM_STATE RM_AT RM_BOT RM_MR
  RM_BOT="$(db_marker "$1" RECEPCIONISTA_DB_NAME)"; RM_MR="$(db_marker "$2" "$3")"
  [[ "$RM_BOT" =~ $MARKER_RE ]] || die "la base del bot no tiene marca de restauración de backup.sh (¿no es una restauración?)"
  RM_SET="${BASH_REMATCH[1]}"; RM_RID="${BASH_REMATCH[2]}"; RM_SCOPE="${BASH_REMATCH[3]}"; RM_STATE="${BASH_REMATCH[4]}"; RM_AT="${BASH_REMATCH[5]}"
  [[ "$RM_MR" =~ $MARKER_RE ]] && [ "${BASH_REMATCH[2]}" = "$RM_RID" ] \
    || die "Mi Rubro y el bot no son de la misma restauración (restauración mezclada o parcial sin completar): no se reconcilia"
}

agent_instance_default() {
  local f="$HERE/recepcionista.env"
  [ -f "$f" ] && env_get "$f" MIRUBRO_AGENT_INSTANCE_ID || true
}

cmd_reconcile() {
  local container="" plan="" inst=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --container) container="$2"; shift 2 ;; --plan) plan="$2"; shift 2 ;; --agent-instance) inst="$2"; shift 2 ;;
      *) die "opción desconocida $1" ;;
    esac
  done
  load_config
  resolve_targets "$container"
  [ -n "$inst" ] || inst="$(agent_instance_default)"
  [[ "$inst" =~ $INSTANCE_RE ]] || die "falta --agent-instance (MIRUBRO_AGENT_INSTANCE_ID del bot) o es inválido"
  read_markers "$BC" "$MC" "$MV"
  [ -z "$plan" ] || [ ! -e "$plan" ] || die "$plan ya existe (nunca se sobrescribe)"
  local t; t="$(private_tmpdir)"; add_cleanup "rm -rf $(printf %q "$t")"
  reconcile_export "$BC" "$MC" "$MV" "$inst" "$t"
  awk -v opsfile="$t/ops" -v countsfile="$t/counts" "$RECONCILE_AWK" \
    "$t/mr_leads" "$t/bot_leads" "$t/mr_staff" "$t/bot_hmd" "$t/mr_ctrl" "$t/bot_conv" "$t/mr_ai" "$t/bot_tel"
  echo "restauración: set $RM_SET restore_id $RM_RID alcance $RM_SCOPE estado $RM_STATE"
  echo "mensajes del bot: $(cat "$t/bot_msgs") (con BOT_ENABLED=false los entrantes pendientes pasan a recepción; nunca se responden)"
  echo "consumo: $(cat "$t/mr_receipts") (interacciones autorizadas en Mi Rubro que el bot restaurado no conoce: no se cobran de nuevo, interaction_id es determinístico)"
  local nops nman; read -r nops nman < "$t/counts"
  [ -n "$plan" ] || { log "sin --plan: solo informe ($nops operación(es), $nman manual)"; return 0; }
  {
    echo "# PROD-13E.1 plan de reconciliación: operaciones con su estado esperado (no SQL)."
    echo "# Revisar; aplicar con el bot detenido: backup.sh reconcile-apply <plan> --confirm <sha256>"
    echo "plan_format=2"
    echo "plan_id=$(openssl rand -hex 16)"
    echo "created_at=$(now_utc)"
    echo "set_id=$RM_SET"
    echo "restore_id=$RM_RID"
    echo "agent_instance=$inst"
    echo "bot_target=$BC"
    echo "bot_identity=$(env_get "$t/ids" bot_identity)"
    echo "mr_target=$MC"
    echo "mr_identity=$(env_get "$t/ids" mr_identity)"
    echo "state_sha256=$(state_hash "$t")"
    echo "ops=$nops"
    echo "manual=$nman"
    cat "$t/ops"
  } > "$plan"
  chmod 600 "$plan"
  log "plan: $plan ($nops operación(es), $nman manual) sha256=$(sha256_of "$plan")"
  log "aplicar (bot detenido): backup.sh reconcile-apply $plan --confirm $(sha256_of "$plan")$([ -n "$container" ] && echo " --container $container")"
}

# Validación estricta del plan → encabezado + datos TSV para COPY (sin SQL)
PLAN_AWK="$(cat <<'AWK'
function isuuid(s) { return s ~ /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/ }
function isint(s) { return s ~ /^(0|[1-9][0-9]{0,9})$/ }
function bad(m) { print "plan inválido (línea " NR "): " m > "/dev/stderr"; err = 1; exit 1 }
BEGIN { FS = "\t"; nh = split("plan_format plan_id created_at set_id restore_id agent_instance bot_target bot_identity mr_target mr_identity state_sha256 ops manual", hk, " ") }
/\r/ { bad("retorno de carro") }
/^# / { next }
hi < nh {
  hi++; if (index($0, hk[hi] "=") != 1) bad("se esperaba " hk[hi])
  v = substr($0, length(hk[hi]) + 2); if (v ~ /[\t ]/ && hk[hi] != "created_at") bad("valor inválido en " hk[hi])
  print hk[hi] "=" v > headfile; hv[hk[hi]] = v; next
}
$1 == "op" {
  if (NF != 8) bad("operación con " NF " campos")
  if ($2 != nops + 1) bad("secuencia fuera de orden"); nops++
  if (!isuuid($4)) bad("identificador inválido"); key = $3 SUBSEP $4; if (key in seen) bad("operación repetida"); seen[key] = 1
  if ($3 == "outbox_resend") { if (!(isint($5) && isint($6) && isint($7) && isint($8)) || $8 + 0 >= $7 + 0 || $7 + 0 > $6 + 0) bad("outbox_resend inválida") }
  else if ($3 == "lead_adopt") { if (!(isint($5) && isint($6) && isint($7) && isint($8)) || $8 + 0 <= $5 + 0 || $5 + 0 < 1) bad("lead_adopt inválida") }
  else if ($3 == "conv_pause") { if (!isint($5) || $6 != "-" || $7 != "-" || $8 != "-") bad("conv_pause inválida") }
  else if ($3 == "hmd_quarantine" || $3 == "telemetry_resend") { if ($5 != "-" || $6 != "-" || $7 != "-" || $8 != "-") bad($3 " inválida") }
  else bad("operación desconocida '" $3 "'")
  for (i = 5; i <= 8; i++) if ($i == "-") $i = "\\N"
  printf "%d\t%s\t%s\t%s\t%s\t%s\t%s\n", $2, $3, $4, $5, $6, $7, $8 > datafile; next
}
$1 == "manual" { if (NF != 4 || $2 !~ /^[A-Za-z_]+_MANUAL$/) bad("línea manual inválida"); nman++; next }
{ bad("línea inesperada") }
END {
  if (err) exit 1
  if (hi != nh) { print "plan inválido: encabezado incompleto" > "/dev/stderr"; exit 1 }
  if (hv["ops"] !~ /^[0-9]+$/ || hv["manual"] !~ /^[0-9]+$/ || hv["ops"] + 0 != nops + 0 || hv["manual"] + 0 != nman + 0) { print "plan inválido: cantidades distintas del encabezado" > "/dev/stderr"; exit 1 }
  printf "" >> datafile
}
AWK
)"

# SQL fijo de aplicación: las operaciones entran como DATOS (COPY) y se
# ejecutan con sentencias constantes. Cada operación debe estar en su estado
# previo ('pre') o ya aplicada ('post'); cualquier otro → se revierte todo.
APPLY_SQL_HEAD='BEGIN;
SET LOCAL lock_timeout = '"'"'10s'"'"';
LOCK TABLE "Lead", "IntegrationOutbox", "HumanMessageDelivery", "Conversation", "AIExecutionTelemetry" IN EXCLUSIVE MODE;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() AND backend_type = '"'"'client backend'"'"') THEN
    RAISE EXCEPTION '"'"'reconcile-apply: hay otras sesiones conectadas a la base del bot (¿bot o worker corriendo?)'"'"';
  END IF;
END $$;
CREATE TEMP TABLE rc_op (seq int PRIMARY KEY, op text NOT NULL CHECK (op IN ('"'"'outbox_resend'"'"', '"'"'lead_adopt'"'"', '"'"'hmd_quarantine'"'"', '"'"'conv_pause'"'"', '"'"'telemetry_resend'"'"')),
  id text NOT NULL, a bigint, b bigint, c bigint, d bigint) ON COMMIT DROP;
COPY rc_op FROM STDIN;'
APPLY_SQL_TAIL="$(cat <<'SQL'
CREATE TEMP TABLE rc_cls ON COMMIT DROP AS
SELECT r.*, coalesce(CASE r.op
  WHEN 'outbox_resend' THEN (SELECT CASE
      WHEN l."syncRevision" = r.a AND o."targetVersion" = r.b AND o."ackedVersion" = r.c THEN 'pre'
      WHEN l."syncRevision" = r.a AND o."targetVersion" = r.b AND o."ackedVersion" = r.d AND o."deadAt" IS NULL THEN 'post' END
    FROM "Lead" l JOIN "IntegrationOutbox" o ON o."leadId" = l.id AND o.target = 'mirubro' WHERE l.id = r.id)
  WHEN 'lead_adopt' THEN (SELECT CASE
      WHEN l."syncRevision" = r.a AND o."targetVersion" = r.b AND o."ackedVersion" = r.c THEN 'pre'
      WHEN l."syncRevision" = r.d AND o."targetVersion" = r.d AND o."ackedVersion" = r.d THEN 'post' END
    FROM "Lead" l JOIN "IntegrationOutbox" o ON o."leadId" = l.id AND o.target = 'mirubro' WHERE l.id = r.id)
  WHEN 'hmd_quarantine' THEN (SELECT CASE
      WHEN h."acceptedAt" IS NULL AND h."deadAt" IS NULL THEN 'pre'
      WHEN h."deadAt" IS NOT NULL AND h."lastError" = 'restore_quarantine' THEN 'post' END
    FROM "HumanMessageDelivery" h WHERE h.id = r.id)
  WHEN 'conv_pause' THEN (SELECT CASE
      WHEN c."botPausedAt" IS NULL AND c."botPauseVersion" = r.a THEN 'pre'
      WHEN c."botPausedAt" IS NOT NULL THEN 'post' END
    FROM "Conversation" c WHERE c.id = r.id)
  WHEN 'telemetry_resend' THEN (SELECT CASE
      WHEN t.state = 'sent' THEN 'pre'
      WHEN t.state = 'ready' AND t."sentAt" IS NULL AND t."lastError" = 'restore_resend' THEN 'post' END
    FROM "AIExecutionTelemetry" t WHERE t.id = r.id)
  END, 'other') AS st
FROM rc_op r;
DO $$ DECLARE bad text; BEGIN
  SELECT string_agg(seq::text || ':' || op, ', ' ORDER BY seq) INTO bad FROM rc_cls WHERE st = 'other';
  IF bad IS NOT NULL THEN RAISE EXCEPTION 'reconcile-apply: estado inesperado (ni previo ni aplicado) en %', bad; END IF;
END $$;
CREATE TEMP TABLE rc_done (op text, n bigint) ON COMMIT DROP;
WITH u AS (UPDATE "IntegrationOutbox" o SET "ackedVersion" = r.d, "attempts" = 0, "nextAttemptAt" = now(), "leaseUntil" = NULL,
    "deadAt" = NULL, "deadReason" = NULL, "firstFailedAt" = NULL, "pendingSince" = coalesce(o."pendingSince", now()), "updatedAt" = now()
  FROM rc_cls r WHERE r.op = 'outbox_resend' AND r.st = 'pre' AND o."leadId" = r.id AND o.target = 'mirubro' RETURNING 1)
INSERT INTO rc_done SELECT 'outbox_resend', count(*) FROM u;
WITH u AS (UPDATE "Lead" l SET "syncRevision" = r.d
  FROM rc_cls r WHERE r.op = 'lead_adopt' AND r.st = 'pre' AND l.id = r.id RETURNING 1)
INSERT INTO rc_done SELECT 'lead_adopt', count(*) FROM u;
WITH u AS (UPDATE "IntegrationOutbox" o SET "targetVersion" = r.d, "ackedVersion" = r.d, "attempts" = 0, "leaseUntil" = NULL,
    "deadAt" = NULL, "deadReason" = NULL, "firstFailedAt" = NULL, "pendingSince" = NULL, "updatedAt" = now()
  FROM rc_cls r WHERE r.op = 'lead_adopt' AND r.st = 'pre' AND o."leadId" = r.id AND o.target = 'mirubro' RETURNING 1)
INSERT INTO rc_done SELECT 'lead_adopt_outbox', count(*) FROM u;
WITH u AS (UPDATE "HumanMessageDelivery" h SET "deadAt" = now(), "deadReason" = 'time_expired', "lastError" = 'restore_quarantine',
    "leaseUntil" = NULL, "updatedAt" = now()
  FROM rc_cls r WHERE r.op = 'hmd_quarantine' AND r.st = 'pre' AND h.id = r.id RETURNING 1)
INSERT INTO rc_done SELECT 'hmd_quarantine', count(*) FROM u;
WITH u AS (UPDATE "Conversation" c SET "botPausedAt" = now(), "botPausedBy" = 'mirubro', "updatedAt" = now()
  FROM rc_cls r WHERE r.op = 'conv_pause' AND r.st = 'pre' AND c.id = r.id RETURNING 1)
INSERT INTO rc_done SELECT 'conv_pause', count(*) FROM u;
WITH u AS (UPDATE "AIExecutionTelemetry" t SET state = 'ready', "sentAt" = NULL, "attempts" = 0, "nextAttemptAt" = now(), "leaseUntil" = NULL,
    "firstFailedAt" = NULL, "lastStatus" = NULL, "lastError" = 'restore_resend', "updatedAt" = now()
  FROM rc_cls r WHERE r.op = 'telemetry_resend' AND r.st = 'pre' AND t.id = r.id RETURNING 1)
INSERT INTO rc_done SELECT 'telemetry_resend', count(*) FROM u;
DO $$ DECLARE x record; BEGIN
  FOR x IN SELECT d.op, d.n, (SELECT count(*) FROM rc_cls c WHERE c.st = 'pre' AND c.op = regexp_replace(d.op, '_outbox$', '')) AS want FROM rc_done d LOOP
    IF x.n <> x.want THEN RAISE EXCEPTION 'reconcile-apply: % filas en %, se esperaban %', x.n, x.op, x.want; END IF;
  END LOOP;
END $$;
SELECT format('COMMENT ON DATABASE %I IS %L', current_database(), :'marker') \gexec
SELECT 'aplicadas=' || count(*) FILTER (WHERE st = 'pre') || ' ya_aplicadas=' || count(*) FILTER (WHERE st = 'post') FROM rc_cls;
COMMIT;
SQL
)"

cmd_reconcile_apply() {
  local plan="${1:-}" confirm="" container=""; shift || true
  while [ $# -gt 0 ]; do
    case "$1" in --confirm) confirm="$2"; shift 2 ;; --container) container="$2"; shift 2 ;; *) die "opción desconocida $1" ;; esac
  done
  [ -f "$plan" ] && [ ! -L "$plan" ] || die "uso: reconcile-apply <plan> --confirm <sha256>"
  load_config
  resolve_targets "$container"
  local t; t="$(private_tmpdir)"; add_cleanup "rm -rf $(printf %q "$t")"
  # Copia privada: lo que se valida es exactamente lo que se aplica
  cp "$plan" "$t/plan"
  [ "$confirm" = "$(sha256_of "$t/plan")" ] || die "--confirm no coincide con el SHA-256 del plan (¿se modificó después de revisarlo?)"
  awk -v headfile="$t/head" -v datafile="$t/data" "$PLAN_AWK" "$t/plan" || die "plan rechazado"
  hv() { env_get "$t/head" "$1"; }
  [ "$(hv plan_format)" = 2 ] || die "formato de plan no soportado"
  [[ "$(hv agent_instance)" =~ $INSTANCE_RE ]] || die "instancia inválida en el plan"
  # Destino: el mismo contenedor, la misma base física, la misma restauración
  [ "$(hv bot_target)" = "$BC" ] && [ "$(hv mr_target)" = "$MC" ] \
    || die "el plan es para $(hv bot_target)/$(hv mr_target), no para $BC/$MC"
  [ "$(db_identity "$BC" RECEPCIONISTA_DB_NAME)" = "$(hv bot_identity)" ] && [ "$(db_identity "$MC" "$MV")" = "$(hv mr_identity)" ] \
    || die "el plan es de otra base (identidad física distinta): generar uno nuevo"
  read_markers "$BC" "$MC" "$MV"
  [ "$RM_RID" = "$(hv restore_id)" ] && [ "$RM_SET" = "$(hv set_id)" ] || die "el plan es de otra restauración ($(hv restore_id))"
  case "$RM_STATE" in restored|reconciled) ;; *) die "restauración en estado '$RM_STATE': no se reconcilia" ;; esac
  # Nada que pueda escribir en la base del bot
  [ -z "$(docker ps -aq --filter "label=$BOT_LABEL" --filter status=running)$(docker ps -aq --filter "label=$BOT_LABEL" --filter status=restarting)" ] \
    || die "el bot está corriendo: detenerlo antes de aplicar (deploy.sh stop)"
  # Estado actual = el del plan (cualquier cambio en el bot o en Mi Rubro lo vuelve obsoleto)
  mkdir "$t/now"
  reconcile_export "$BC" "$MC" "$MV" "$(hv agent_instance)" "$t/now"
  [ "$(state_hash "$t/now")" = "$(hv state_sha256)" ] || die "plan OBSOLETO: las bases cambiaron desde que se generó (volver a correr reconcile)"
  # Las operaciones del plan deben ser EXACTAMENTE las que el clasificador
  # deriva de ese mismo estado: un plan editado (aunque sea antes de revisarlo
  # y con formato válido) no se aplica
  awk -v opsfile="$t/now/ops" -v countsfile="$t/now/counts" "$RECONCILE_AWK" \
    "$t/now/mr_leads" "$t/now/bot_leads" "$t/now/mr_staff" "$t/now/bot_hmd" "$t/now/mr_ctrl" "$t/now/bot_conv" "$t/now/mr_ai" "$t/now/bot_tel" >/dev/null
  grep -E $'^(op|manual)\t' "$t/plan" | cmp -s - "$t/now/ops" \
    || die "plan ALTERADO: sus operaciones no son las que reconcile deriva del estado actual"
  local marker; marker="$(make_marker "$RM_SET" "$RM_RID" "$RM_SCOPE" reconciled "$RM_AT")"
  { printf '%s\n' "$APPLY_SQL_HEAD"; cat "$t/data"; printf '\\.\n%s\n' "$APPLY_SQL_TAIL"; } \
    | psql_q "$BC" RECEPCIONISTA_DB_NAME -v marker="$marker" \
    || die "reconcile-apply revertido: nada se modificó"
  set_marker "$MC" "$MV" "$marker"
  log "plan aplicado en una transacción sobre $BC (restauración $RM_RID → reconciled). Siguiente: arranque en cuarentena (runbook §6)"
}

# ── secrets ────────────────────────────────────────────────────────────────
SECRET_FILES=(infra/recepcionista/recepcionista.env infra/recepcionista/recepcionista-postgres.env
  infra/recepcionista/compose.env infra/recepcionista/backup.env infra/recepcionista/tls
  infra/recepcionista/backup-keys)

cmd_secrets() {
  load_config
  [ -n "$SECRETS_RECIPIENT_CERT" ] && [ -n "$SECRETS_OUT_DIR" ] || die "backup.env: faltan SECRETS_RECIPIENT_CERT / SECRETS_OUT_DIR"
  check_cert "$SECRETS_RECIPIENT_CERT"
  require_signing_key
  [ "$(cert_fp "$SECRETS_RECIPIENT_CERT")" != "$(cert_fp "$BACKUP_RECIPIENT_CERT")" ] \
    || die "la clave de secretos debe ser distinta de la de datos"
  local root out_abs bak_abs f out id
  root="$(cd "$HERE/../.." && pwd)"
  mkdir -p "$SECRETS_OUT_DIR"; chmod 700 "$SECRETS_OUT_DIR"
  out_abs="$(cd "$SECRETS_OUT_DIR" && pwd -P)"; bak_abs="$(mkdir -p "$BACKUP_DIR" && cd "$BACKUP_DIR" && pwd -P)"
  case "$out_abs/" in "$bak_abs/"*) die "SECRETS_OUT_DIR no puede estar dentro de BACKUP_DIR (datos y secretos separados)" ;; esac
  local files=()
  for f in "${SECRET_FILES[@]}"; do [ -e "$root/$f" ] || die "falta $f"; files+=("$f"); done
  [ -z "$(find "${files[@]/#/$root/}" -type l)" ] || die "hay enlaces simbólicos entre los secretos: no se respaldan"
  [ -f "$MIRUBRO_ENV_FILE" ] && [ ! -L "$MIRUBRO_ENV_FILE" ] || die "falta el .env de Mi Rubro ($MIRUBRO_ENV_FILE): Fernet y HMAC van en el juego"
  [ -z "$(find "$root/infra/recepcionista/tls" -name 'ca.key')" ] || die "tls/ca.key en el servidor (debe vivir solo en la bóveda)"
  id="$(date -u +%Y%m%dT%H%M%SZ)"
  out="$SECRETS_OUT_DIR/mirubro-secrets-$id.tar.cms"
  # El .env de Mi Rubro entra como services-api.env (sin tocar el original)
  tar -C "$root" -cf - --owner=0 --group=0 "${files[@]}" \
    --transform "s,^,mirubro-secrets-$id/," \
    -C "$(dirname "$MIRUBRO_ENV_FILE")" --transform "s,^\(mirubro-secrets-$id/\)\?$(basename "$MIRUBRO_ENV_FILE")\$,mirubro-secrets-$id/services-api.env," "$(basename "$MIRUBRO_ENV_FILE")" \
    | cms_encrypt "$SECRETS_RECIPIENT_CERT" > "$out"
  echo "$(sha256_of "$out")  $(basename "$out")" > "$out.sha256"
  { printf '%s\n' "$SECRETS_SIG_CONTEXT"; cat "$out.sha256"; } | sign_stdin "$out.sig"
  chmod 600 "$out" "$out.sha256" "$out.sig"
  log "OK: $out (+ .sha256 y .sig) — moverlo YA a la bóveda offline y borrarlo del servidor (runbook §5)"
  echo "$out"
}

cmd_secrets_restore() {
  local file="${1:-}" key="" out=""; shift || true
  while [ $# -gt 0 ]; do
    case "$1" in --key) key="$2"; shift 2 ;; --signer-pub) SIGNER_PUB_ARG="$2"; shift 2 ;; -*) die "opción desconocida $1" ;; *) out="$1"; shift ;; esac
  done
  [ -f "$file" ] && [ -n "$key" ] && [ -n "$out" ] || die "uso: secrets-restore <archivo.tar.cms> --key clave.pem [--signer-pub firma.pub] <dir-nuevo>"
  [ ! -e "$out" ] && [ ! -L "$out" ] || die "$out ya existe (nunca se sobrescribe)"
  local base; base="$(basename "$file")"
  [[ "$base" =~ ^mirubro-secrets-([0-9]{8}T[0-9]{6}Z)\.tar\.cms$ ]] || die "nombre de juego de secretos inesperado: $base"
  local prefix="mirubro-secrets-${BASH_REMATCH[1]}/"
  for f in "$file" "$file.sha256" "$file.sig"; do [ -f "$f" ] && [ ! -L "$f" ] || die "falta $f (o es un enlace): el juego debe estar firmado"; done
  require_trusted_pub
  # Copia privada (en memoria si hay /dev/shm): se verifica y descifra esa copia
  local tmp; tmp="$(private_tmpdir)"; add_cleanup "rm -rf $(printf %q "$tmp")"
  cp "$file" "$tmp/s.cms"; cp "$file.sha256" "$tmp/s.sha256"; cp "$file.sig" "$tmp/s.sig"
  [ "$(wc -l < "$tmp/s.sha256")" = 1 ] && grep -qE "^[0-9a-f]{64}  ${base//./\\.}\$" "$tmp/s.sha256" || die "$base.sha256 inválido"
  { printf '%s\n' "$SECRETS_SIG_CONTEXT"; cat "$tmp/s.sha256"; } | verify_stdin "$tmp/s.sig" \
    || die "FIRMA INVÁLIDA del juego de secretos (¿sustituido?)"
  [ "$(sha256_of "$tmp/s.cms")" = "$(cut -d' ' -f1 "$tmp/s.sha256")" ] || die "checksum del juego de secretos inválido"
  ask_key_pass "$key"
  # Descifrado completo (tag GCM) antes de extraer: nada parcial en disco
  set +e; cms_decrypt "$key" "$tmp/s.cms" > "$tmp/s.tar"; local rc=$?; set -e
  [ "$rc" = 0 ] || die "no se pudo descifrar (clave incorrecta o archivo alterado)"
  # Extracción segura: solo archivos y directorios bajo el prefijo del juego
  local names types
  names="$(tar -tf "$tmp/s.tar")" || die "tar ilegible"
  types="$(tar -tvf "$tmp/s.tar" | cut -c1 | sort -u | tr -d '\n')"
  [[ "$types" =~ ^[-d]+$ ]] || die "el juego contiene enlaces o archivos especiales: no se extrae"
  [ "$(grep -c . <<< "$names")" = "$(tar -tvf "$tmp/s.tar" | grep -c .)" ] || die "listado del tar inconsistente"
  ! grep -qvE "^${prefix//./\\.}([A-Za-z0-9_][A-Za-z0-9_.-]*/?)*$" <<< "$names" || die "rutas fuera del juego en el tar: no se extrae"
  ! grep -qE '(^|/)\.\.(/|$)' <<< "$names" || die "rutas con '..' en el tar: no se extrae"
  mkdir -m 700 "$out"
  tar -C "$out" --no-same-owner --no-overwrite-dir -xf "$tmp/s.tar"
  rm -f "$tmp/s.tar"
  log "OK: secretos en $out (modo 700). Copiar a su lugar y borrar este directorio"
}

# ── claves de cifrado (estación del operador) y de firma (servidor) ───────
cmd_keygen() {
  local out="${1:-}" k
  [ -n "$out" ] && [ ! -e "$out" ] || die "uso: keygen <dir-nuevo>"
  mkdir -m 700 -p "$out"
  for k in data secrets; do
    log "par '$k': passphrase propia (≥ 20 caracteres; va al gestor de contraseñas)"
    if [ -n "${BACKUP_KEY_PASS+x}" ]; then
      openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:4096 -aes-256-cbc -pass env:BACKUP_KEY_PASS -out "$out/$k-recipient.key" 2>/dev/null
      openssl req -new -x509 -key "$out/$k-recipient.key" -passin env:BACKUP_KEY_PASS -days 3650 \
        -subj "/CN=mirubro-recepcionista-backup-$k" -out "$out/$k-recipient.crt"
    else
      openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:4096 -aes-256-cbc -out "$out/$k-recipient.key"
      openssl req -new -x509 -key "$out/$k-recipient.key" -days 3650 \
        -subj "/CN=mirubro-recepcionista-backup-$k" -out "$out/$k-recipient.crt"
    fi
    chmod 600 "$out/$k-recipient.key"; chmod 644 "$out/$k-recipient.crt"
  done
  log "OK: $out/{data,secrets}-recipient.{key,crt}. Al servidor SOLO los .crt; las .key a la bóveda offline"
}

# La clave de FIRMA vive en el servidor (firma cada set); su pública es el
# ancla de confianza: se registra en la bóveda y en cada copia externa
cmd_signer_init() {
  local dir="$HERE/backup-keys" key pub
  key="${BACKUP_SIGNING_KEY:-$(config_value BACKUP_SIGNING_KEY)}"; : "${key:=$dir/signer.key}"
  pub="$(config_value BACKUP_TRUSTED_SIGNER_PUB)"; : "${pub:=$dir/signer.pub}"
  [ ! -e "$key" ] && [ ! -e "$pub" ] || die "ya existe $key o $pub (rotación: runbook §3)"
  mkdir -p "$(dirname "$key")" "$(dirname "$pub")"
  openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "$key" 2>/dev/null
  chmod 600 "$key"
  openssl pkey -in "$key" -pubout -out "$pub"
  chmod 644 "$pub"
  log "OK: firma en $key (solo servidor), pública en $pub"
  log "REGISTRAR en la bóveda y en cada copia externa: $pub (sha256 $(pub_fp "$pub"))"
}

# ── pull (copia externa, corre en la máquina externa) ──────────────────────
# Modelo pull: el servidor nunca puede borrar ni sobrescribir la copia externa.
#   <dst>/<set>          sets verificados (firma + checksums); nunca se tocan si son válidos
#   <dst>/.incoming/     staging de rsync (reanudable: --partial-dir)
#   <dst>/.quarantine/   copias reemplazadas (corruptas) o en conflicto; nunca se borran solas
cmd_pull() {
  local src="${1:-}" dst="${2:-}"; shift 2 || true
  while [ $# -gt 0 ]; do case "$1" in --signer-pub) SIGNER_PUB_ARG="$2"; shift 2 ;; *) die "opción desconocida $1" ;; esac; done
  [ -n "$src" ] && [ -n "$dst" ] || die "uso: pull <usuario@servidor:/dir-backups> <dir-local> --signer-pub firma.pub"
  command -v rsync >/dev/null || die "falta rsync"
  require_trusted_pub
  mkdir -p "$dst"; chmod 700 "$dst"
  mkdir "$dst/.pull.lock" 2>/dev/null || die "hay otro pull en curso ($dst/.pull.lock)"
  add_cleanup "rmdir $(printf %q "$dst/.pull.lock")"
  local inc="$dst/.incoming" quar="$dst/.quarantine" d name rules=() errors=0 new=0 repaired=0 same=0 ts rc
  mkdir -p "$inc" "$quar"
  ts="$(date -u +%Y%m%dT%H%M%SZ)"
  # Sets locales válidos: no se vuelven a transferir. Los inválidos sí (reparación)
  for d in "$dst"/*/; do
    d="${d%/}"; name="$(basename "$d")"
    [[ "$name" =~ $SET_RE ]] && [ ! -L "$d" ] || continue
    if ( verify_set "$d" ) 2>/dev/null; then rules+=(--exclude "/$name/")
    else log "pull: copia local $name inválida: se intenta reparar desde el origen"; fi
  done
  set +e
  rsync -a --checksum --delete --partial-dir=.rsync-partial --exclude '.rsync-partial/' "${rules[@]}" \
    --include '/[0-9]*Z-*/' --include '/[0-9]*Z-*/*' --exclude '*' "$src/" "$inc/"
  rc=$?; set -e
  [ "$rc" = 0 ] || { log "pull: rsync terminó con código $rc (transferencia interrumpida o incompleta): lo verificado se publica, el resto queda en staging"; errors=$((errors + 1)); }
  for d in "$inc"/*/; do
    d="${d%/}"; name="$(basename "$d")"
    [[ "$name" =~ $SET_RE ]] || continue
    if ! ( verify_set "$d" ) 2>/dev/null; then
      log "pull: $name incompleto o inválido en staging: no se publica (se reanuda en el próximo pull)"
      errors=$((errors + 1)); continue
    fi
    if [ ! -e "$dst/$name" ]; then
      mv "$d" "$dst/$name"; new=$((new + 1)); log "pull: $name verificado y publicado"
    elif ( verify_set "$dst/$name" ) 2>/dev/null; then
      if cmp -s "$d/SHA256SUMS" "$dst/$name/SHA256SUMS" && cmp -s "$d/SHA256SUMS.sig" "$dst/$name/SHA256SUMS.sig"; then
        rm -rf -- "$d"; same=$((same + 1))
      else
        mv "$d" "$quar/$name.conflict-$ts"; errors=$((errors + 1))
        log "pull: CONFLICTO en $name: el origen tiene otro contenido firmado; se conserva la copia local, la nueva queda en .quarantine/"
      fi
    else
      mv "$dst/$name" "$quar/$name.corrupt-$ts"; mv "$d" "$dst/$name"; repaired=$((repaired + 1))
      log "pull: $name reparado (la copia corrupta quedó en .quarantine/)"
    fi
  done
  log "pull: $new nuevo(s), $repaired reparado(s), $same ya presente(s), $errors problema(s); copia en $dst"
  # PROD-13F: resultado para el vigía externo (monitor.sh external)
  printf 'result=%s\nproblems=%s\nnew=%s\nat=%s\n' "$([ "$errors" = 0 ] && echo ok || echo problems)" \
    "$errors" "$new" "$(now_utc)" > "$dst/.pull-status.tmp" && mv "$dst/.pull-status.tmp" "$dst/.pull-status"
  [ "$errors" = 0 ] || exit 1
}

# ── scheduled (PROD-13F: systemd timer cada 6 h) ───────────────────────────
# data + verify + prune, solo en operación normal. Se OMITE (exit 0, sin
# tocar nada) durante un deploy, una restauración sin liberar o con el bot
# detenido (deploy/restauración/`deploy.sh stop`): ahí manda el operador y el
# pre-deploy hace su propio backup. Deja el resultado en
# BACKUP_DIR/.scheduled-status (lo lee monitor.sh); un backup omitido de más
# lo detecta el monitor por antigüedad.
cmd_scheduled() {
  load_config
  mkdir -p "$BACKUP_DIR"; chmod 700 "$BACKUP_DIR"
  local st="$BACKUP_DIR/.scheduled-status" state set_dir
  status_out() { printf 'result=%s\nreason=%s\nat=%s\n' "$1" "$2" "$(now_utc)" > "$st.tmp" && mv "$st.tmp" "$st"; }
  skip() { status_out skipped "$1"; log "scheduled: omitido ($1)"; exit 0; }
  [ ! -d "$HERE/.deploy.lock" ] || skip deploy_in_progress
  [ ! -d "$BACKUP_DIR/.lock" ] || skip backup_in_progress
  state="$( ( cmd_restore_state ) 2>/dev/null)" || state=unreadable
  case "$state" in none|released) ;; *) skip "restore_state_$state" ;; esac
  [ -n "$(docker ps -q --filter "label=$BOT_LABEL" --filter status=running)" ] || skip bot_stopped
  if ! set_dir="$(BACKUP_REFUSE_IF_DEPLOYING=1 bash "$0" data scheduled)"; then
    [ ! -d "$HERE/.deploy.lock" ] || skip deploy_in_progress
    status_out failed data_failed; die "scheduled: backup fallido"
  fi
  bash "$0" verify "$set_dir" >/dev/null || { status_out failed verify_failed; die "scheduled: el set nuevo no verifica"; }
  bash "$0" prune || { status_out failed prune_failed; die "scheduled: retención fallida (el set nuevo es válido)"; }
  status_out ok none
  log "scheduled: OK $(basename "$set_dir")"
}

cmd_check() {
  load_config
  check_cert "$BACKUP_RECIPIENT_CERT"
  require_signing_key
  mkdir -p "$BACKUP_DIR" && [ -w "$BACKUP_DIR" ] || die "$BACKUP_DIR no es escribible"
  docker container inspect -f '{{.State.Running}}' "$MIRUBRO_PG_CONTAINER" 2>/dev/null | grep -qx true \
    || die "$MIRUBRO_PG_CONTAINER no está corriendo"
  # El PostgreSQL del bot puede no existir todavía (primer deploy: lo crea el paso 1)
  if docker container inspect "$BOT_PG_CONTAINER" >/dev/null 2>&1; then
    docker container inspect -f '{{.State.Running}}' "$BOT_PG_CONTAINER" | grep -qx true \
      || die "$BOT_PG_CONTAINER existe pero no está corriendo"
  fi
  log "check: OK (destino $BACKUP_DIR, cifrado $(cert_fp "$BACKUP_RECIPIENT_CERT" | cut -c1-16)…, firma ${TRUSTED_FP:0:16}…)"
}

case "${1:-}" in
  check) cmd_check ;;
  data) shift; cmd_data "$@" ;;
  scheduled) cmd_scheduled ;;
  verify) shift; cmd_verify "$@" ;;
  list) cmd_list ;;
  prune) shift; cmd_prune "$@" ;;
  signer-init) load_config; cmd_signer_init ;;
  restore) shift; cmd_restore "$@" ;;
  restore-state) shift; cmd_restore_state "$@" ;;
  restore-release) shift; cmd_restore_release "$@" ;;
  restore-cleanup) shift; cmd_restore_cleanup "$@" ;;
  verify-credentials) shift; cmd_verify_credentials "$@" ;;
  reconcile) shift; cmd_reconcile "$@" ;;
  reconcile-apply) shift; cmd_reconcile_apply "$@" ;;
  secrets) cmd_secrets ;;
  secrets-restore) shift; cmd_secrets_restore "$@" ;;
  keygen) shift; cmd_keygen "$@" ;;
  pull) shift; cmd_pull "$@" ;;
  *) sed -n '2,41p' "$0" >&2; exit 2 ;;
esac
