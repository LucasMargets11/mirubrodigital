#!/usr/bin/env bash
# PROD-13E — Backups y recuperación del recepcionista junto con Mi Rubro.
# Runbook: docs/deploy/PROD13E_BACKUPS_RECUPERACION_RECEPCIONISTA.md
#
# Datos (en el servidor; nunca imprime valores de secretos ni datos personales):
#   backup.sh data [etiqueta]        pg_dump de Mi Rubro y del bot → cifrado, manifiesto, checksums
#   backup.sh verify <set> [--key k] integridad sin clave (checksums, manifiesto);
#                                    con clave: descifra en memoria y compara el SHA-256 del dump
#   backup.sh prune [--dry-run]      retención configurable (solo sets completos de BACKUP_DIR)
#   backup.sh list                   sets con estado, etiqueta y tamaño
#   backup.sh check                  configuración lista (lo usa deploy.sh antes de detener nada)
#
# Restauración (NUNCA sobre una base con datos):
#   backup.sh restore <set> --key k [--bot-image img] [--mirubro-image img]
#        → instancia PostgreSQL DESCARTABLE nueva (sin red), bases recreadas, conteos
#          y migraciones contra el manifiesto, compatibilidad con las imágenes
#   backup.sh restore <set> --key k --into-empty-production [--only bot|mirubro]
#        → pérdida del servidor / base perdida: solo si la base destino está VACÍA,
#          el bot detenido y la API/Celery de Mi Rubro detenidos
#   backup.sh restore-cleanup <contenedor>   borra una instancia descartable (y su volumen)
#   backup.sh verify-credentials <contenedor> --mirubro-image img --env-file .env-recuperado
#        → la clave Fernet recuperada descifra las credenciales restauradas (solo lectura)
#   backup.sh reconcile [--container c] [--plan archivo.sql]
#        → compara bot ↔ Mi Rubro (solo lectura) y propone un plan SQL para el bot
#   backup.sh reconcile-apply <plan.sql> --confirm <sha256> [--container c]
#
# Secretos (separados de los datos: otra clave, otro destino):
#   backup.sh secrets                juego de secretos del servidor cifrado → SECRETS_OUT_DIR
#   backup.sh secrets-restore <archivo> --key k <dir-nuevo>
#
# Estación del operador / almacenamiento externo:
#   backup.sh keygen <dir-nuevo>     pares de claves de datos y de secretos (claves privadas
#                                    con passphrase → bóveda offline; el servidor solo tiene .crt)
#   backup.sh pull <ssh-origen>:<dir> <dir-local>   copia externa (modelo pull, nunca borra)
#
# Configuración: infra/recepcionista/backup.env (copiar backup.env.example).
set -euo pipefail
umask 077

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKUP_ENV="${RECEPCIONISTA_BACKUP_ENV:-$HERE/backup.env}"
FORMAT_VERSION=1
SET_RE='^[0-9]{8}T[0-9]{6}Z-[a-z0-9][a-z0-9-]{0,62}$'
RESTORE_LABEL=com.mirubro.backup.restore-target
BOT_LABEL=com.mirubro.recepcionista.role=bot

log() { echo "recepcionista-backup: $*" >&2; }
die() { log "ERROR: $*"; exit 1; }
now_utc() { date -u +%Y-%m-%dT%H:%M:%SZ; }
sha256_of() { sha256sum "$1" | cut -d' ' -f1; }

# Valor de KEY en un archivo env, sin evaluarlo (mismo criterio que deploy.sh)
env_get() { awk -v k="$2" 'index($0, k "=") == 1 { v = substr($0, length(k) + 2) } END { print v }' "$1"; }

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
  : "${MIRUBRO_ENV_FILE:=$HERE/../../services/api/.env}"
  : "${MIRUBRO_APP_CONTAINERS:=mirubro-api mirubro-celery-worker mirubro-celery-beat}"
  for k in BACKUP_RETENTION_DAYS BACKUP_KEEP_MIN BACKUP_PREDEPLOY_RETENTION_DAYS BACKUP_PREDEPLOY_KEEP_MIN; do
    [[ "${!k}" =~ ^[0-9]+$ ]] || die "backup.env: $k no es un entero"
  done
  [ "$BACKUP_KEEP_MIN" -ge 1 ] || die "backup.env: BACKUP_KEEP_MIN debe ser ≥ 1"
  [[ "$RESTORE_IMAGE" == *@sha256:* ]] || die "backup.env: RESTORE_IMAGE debe ir fijada por digest"
}

# Huella de la clave pública de un certificado / de una clave privada
cert_fp() { openssl x509 -in "$1" -noout -pubkey | openssl pkey -pubin -outform DER | sha256sum | cut -d' ' -f1; }
key_fp() { openssl pkey -in "$1" -passin env:BACKUP_KEY_PASS -pubout -outform DER 2>/dev/null | sha256sum | cut -d' ' -f1; }

check_cert() {
  [ -f "$1" ] || die "falta el certificado destinatario $1"
  openssl x509 -in "$1" -noout -checkend 2592000 >/dev/null 2>&1 || die "$1 vence en menos de 30 días (keygen nuevo)"
  ! grep -q 'PRIVATE KEY' "$1" || die "$1 contiene una clave privada: en el servidor solo va el certificado"
}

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

# psql/pg_dump DENTRO del contenedor de PostgreSQL: las credenciales salen del
# entorno del propio contenedor (nunca de argumentos del host). $2 = variable
# de entorno del contenedor con el nombre de la base
in_pg() { # contenedor var-db comando [args...]
  local c="$1" dbvar="$2"; shift 2
  docker exec -i "$c" sh -c 'export PGPASSWORD="$POSTGRES_PASSWORD"; db="$(printenv "$0")"; cmd="$1"; shift; exec "$cmd" -h 127.0.0.1 -U "$POSTGRES_USER" -d "$db" "$@"' "$dbvar" "$@"
}
psql_q() { local c="$1" v="$2"; shift 2; in_pg "$c" "$v" psql -X -q -A -t -v ON_ERROR_STOP=1 "$@"; }

# Conteo exacto de filas por tabla (una línea "tabla=n ...") y metadatos, en
# la MISMA instantánea que exporta la transacción (pg_dump --snapshot)
COUNTS_SQL="SELECT coalesce(string_agg(t.n || '=' || (xpath('/row/c/text()', query_to_xml(format('SELECT count(*) AS c FROM public.%I', t.n), false, true, '')))[1]::text, ' ' ORDER BY t.n), 'sin_tablas') FROM (SELECT table_name::text AS n FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE') t;"
BOT_META_SQL="SELECT 'migrations=' || count(*) FILTER (WHERE finished_at IS NOT NULL AND rolled_back_at IS NULL) || ' failed_migrations=' || count(*) FILTER (WHERE finished_at IS NULL AND rolled_back_at IS NULL) || ' last_migration=' || coalesce(max(migration_name) FILTER (WHERE finished_at IS NOT NULL AND rolled_back_at IS NULL), '-') || ' migrations_sha256=' || encode(sha256(convert_to(coalesce(string_agg(migration_name, ',' ORDER BY migration_name) FILTER (WHERE finished_at IS NOT NULL AND rolled_back_at IS NULL), ''), 'UTF8')), 'hex') FROM _prisma_migrations;
SELECT 'watermark_message=' || coalesce(to_char(max(\"timestamp\") AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'), '-') FROM \"Message\";
SELECT 'watermark_lead=' || coalesce(to_char(max(\"updatedAt\") AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'), '-') FROM \"Lead\";"
MR_META_SQL="SELECT 'migrations=' || count(*) || ' migrations_sha256=' || encode(sha256(convert_to(coalesce(string_agg(app || '.' || name, ',' ORDER BY app, name), ''), 'UTF8')), 'hex') || ' last_leads_migration=' || coalesce(max(name) FILTER (WHERE app = 'leads'), '-') FROM django_migrations;
SELECT 'watermark_lead_sync=' || coalesce(to_char(max(last_synced_at) AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'), '-') FROM leads_leadagentstate;"

# Un dump consistente de una base: instantánea exportada (REPEATABLE READ),
# conteos + metadatos en esa instantánea, pg_dump --snapshot, cifrado en
# streaming. El texto plano nunca toca el disco.
# Corre DENTRO del contenedor de PostgreSQL (sh de Alpine/Debian): una sesión
# psql por FIFOs abre la transacción REPEATABLE READ y exporta la instantánea;
# conteos y metadatos se leen en ella (a un archivo de /tmp del contenedor,
# sin datos personales) y pg_dump --snapshot escribe el dump en stdout. La
# instantánea se libera al final. Todo local al contenedor: no depende de cómo
# el host reenvía stdin (Git Bash, ssh, cron).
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
printf "%s\n%s\nSELECT %s;\n" "$COUNTS_SQL" "$META_SQL" "'"'"'__END__'"'"'" >&3
: > "$meta"; chmod 600 "$meta"; ok=no
while read -r line <&4; do [ "$line" = __END__ ] && { ok=yes; break; }; printf "%s\n" "$line" >> "$meta"; done
[ "$ok" = yes ] || { echo "metadatos incompletos" >&2; exit 3; }
pg_dump -h 127.0.0.1 -U "$POSTGRES_USER" -d "$db" --snapshot="$snap" -Fc -Z 6 --no-owner --no-privileges
printf "%s\n" "COMMIT;" >&3; exec 3>&-
wait "$psql_pid"
'

dump_one() { # nombre contenedor var-db meta-sql destino-dir
  local name="$1" c="$2" dbvar="$3" meta_sql="$4" dir="$5"
  local counts meta started ended plain_sha plain_size i

  docker container inspect -f '{{.State.Running}}' "$c" 2>/dev/null | grep -qx true \
    || die "$name: el contenedor $c no está corriendo"

  # Base sin tablas (primer deploy, antes de migrar): metadatos vacíos
  [ "$(db_table_count "$c" "$dbvar")" != 0 ]     || meta_sql="SELECT 'migrations=0 failed_migrations=0 last_migration=- migrations_sha256=' || encode(sha256(''::bytea), 'hex');"

  started="$(now_utc)"
  docker exec -e COUNTS_SQL="$COUNTS_SQL" -e META_SQL="$meta_sql" "$c" sh -c "$SNAPSHOT_DUMP_SH" sh "$dbvar" "$name" \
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

  plain_sha="$(cat "$dir/.$name.plain.sha")"; plain_size="$(cat "$dir/.$name.plain.size")"
  rm -f "$dir/.$name.plain.sha" "$dir/.$name.plain.size"
  [[ "$plain_sha" =~ ^[0-9a-f]{64}$ ]] && [ "${plain_size:-0}" -gt 0 ] || die "$name: dump vacío"

  {
    echo "${name}_container=$c"
    echo "${name}_server_version=$(psql_q "$c" "$dbvar" -c 'SHOW server_version;' | awk '{print $1}')"
    echo "${name}_pg_dump_version=$(docker exec "$c" pg_dump --version | awk '{print $NF}')"
    echo "${name}_database=$(docker exec "$c" printenv "$dbvar")"
    echo "${name}_dump_started_at=$started"
    echo "${name}_dump_ended_at=$ended"
    echo "${name}_plain_sha256=$plain_sha"
    echo "${name}_plain_bytes=$plain_size"
    echo "${name}_encrypted_bytes=$(wc -c < "$dir/$name.dump.cms" | tr -d ' ')"
    echo "${name}_row_counts=$counts"
    local kv; for kv in $(tail -n +2 <<< "$meta"); do echo "${name}_$kv"; done
  } >> "$dir/manifest.txt"
}

# ── data ───────────────────────────────────────────────────────────────────
cmd_data() {
  local label="${1:-manual}"
  [[ "$label" =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]] || die "etiqueta inválida '$label' ([a-z0-9-])"
  load_config
  check_cert "$BACKUP_RECIPIENT_CERT"
  mkdir -p "$BACKUP_DIR"; chmod 700 "$BACKUP_DIR"
  mkdir "$BACKUP_DIR/.lock" 2>/dev/null || die "hay otro backup en curso ($BACKUP_DIR/.lock)"
  local id partial t0 bytes free
  id="$(date -u +%Y%m%dT%H%M%SZ)-$label"
  partial="$BACKUP_DIR/.partial-$id"
  trap 'rm -rf "'"$partial"'"; rmdir "'"$BACKUP_DIR"'/.lock" 2>/dev/null || true' EXIT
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
    local img; img="$(docker container inspect -f '{{.Config.Image}}' mirubro-recepcionista 2>/dev/null || true)"
    echo "bot_image=${img:-ninguna}"
    echo "bot_running=$([ -n "$(docker ps -q --filter "label=$BOT_LABEL")" ] && echo yes || echo no)"
    img="$(docker container inspect -f '{{.Image}}' mirubro-api 2>/dev/null || true)"
    echo "mirubro_api_image=${img:-ninguna}"
    echo "order=mirubro,recepcionista"
  } > "$partial/manifest.txt"
  # Orden deliberado: primero Mi Rubro, después el bot. Si difieren, el bot
  # queda "adelante" (revisiones que Mi Rubro no tiene): el outbox las vuelve
  # a enviar o `reconcile` las re-encola. Al revés (Mi Rubro adelante) el bot
  # generaría revisiones ya usadas (stale/conflict). Runbook §4.
  log "1/2 Mi Rubro ($MIRUBRO_PG_CONTAINER)"
  dump_one mirubro "$MIRUBRO_PG_CONTAINER" POSTGRES_DB "$MR_META_SQL" "$partial"
  log "2/2 recepcionista ($BOT_PG_CONTAINER)"
  dump_one recepcionista "$BOT_PG_CONTAINER" RECEPCIONISTA_DB_NAME "$BOT_META_SQL" "$partial"
  echo "duration_seconds=$(( $(date +%s) - t0 ))" >> "$partial/manifest.txt"
  echo "complete=yes" >> "$partial/manifest.txt"
  ( cd "$partial" && sha256sum manifest.txt mirubro.dump.cms recepcionista.dump.cms > SHA256SUMS )
  chmod 600 "$partial"/*
  mv "$partial" "$BACKUP_DIR/$id"   # publicación atómica: o está completo o no está
  trap - EXIT; rmdir "$BACKUP_DIR/.lock"
  log "OK: $BACKUP_DIR/$id ($(du -sh "$BACKUP_DIR/$id" | cut -f1), $(( $(date +%s) - t0 )) s)"
  echo "$BACKUP_DIR/$id"
}

manifest_get() { env_get "$1/manifest.txt" "$2"; }

# ── verify ─────────────────────────────────────────────────────────────────
verify_set() { # dir [clave]  (sin clave: solo integridad de archivos)
  local dir="$1" key="${2:-}" name f expected got rc
  [ -d "$dir" ] && [ ! -L "$dir" ] || die "no existe el set $dir"
  [[ "$(basename "$dir")" =~ $SET_RE ]] || die "$(basename "$dir") no es un set (¿.partial-? = backup interrumpido)"
  for f in manifest.txt SHA256SUMS mirubro.dump.cms recepcionista.dump.cms; do
    [ -f "$dir/$f" ] || die "set incompleto: falta $f"
  done
  [ "$(manifest_get "$dir" complete)" = yes ] || die "manifiesto sin complete=yes (set incompleto)"
  [ "$(manifest_get "$dir" format_version)" = "$FORMAT_VERSION" ] || die "formato de set no soportado"
  [ "$(manifest_get "$dir" set_id)" = "$(basename "$dir")" ] || die "el manifiesto es de otro set"
  [ "$(wc -l < "$dir/SHA256SUMS")" -eq 3 ] || die "SHA256SUMS inesperado"
  ( cd "$dir" && sha256sum --quiet -c SHA256SUMS ) >/dev/null 2>&1 || die "checksum inválido: set corrupto"
  for name in mirubro recepcionista; do
    [ "$(wc -c < "$dir/$name.dump.cms" | tr -d ' ')" = "$(manifest_get "$dir" "${name}_encrypted_bytes")" ] \
      || die "$name: tamaño distinto del manifiesto"
  done
  [ -n "$key" ] || { log "verify: $(basename "$dir") íntegro (checksums; sin descifrar)"; return 0; }

  ask_key_pass "$key"
  [ "$(key_fp "$key")" = "$(manifest_get "$dir" recipient_pubkey_sha256)" ] \
    || die "la clave no corresponde al destinatario de este set (clave incorrecta)"
  for name in mirubro recepcionista; do
    expected="$(manifest_get "$dir" "${name}_plain_sha256")"
    # Primera pasada: descifra a un hash (nada a disco). OpenSSL emite el texto
    # antes de validar el tag GCM: el código de salida Y el hash deben dar bien
    set +e
    got="$(cms_decrypt "$key" "$dir/$name.dump.cms" | sha256sum | cut -d' ' -f1; exit "${PIPESTATUS[0]}")"
    rc=$?; set -e
    [ "$rc" = 0 ] || die "$name: no se pudo descifrar (clave incorrecta o cifrado alterado)"
    [ "$got" = "$expected" ] || die "$name: SHA-256 del dump distinto del manifiesto (corrupto)"
  done
  log "verify: $(basename "$dir") íntegro y descifrable con la clave dada"
}

cmd_verify() {
  local dir="${1:-}" key=""; shift || true
  [ -n "$dir" ] || die "uso: verify <set> [--key clave.pem]"
  while [ $# -gt 0 ]; do case "$1" in --key) key="$2"; shift 2 ;; *) die "opción desconocida $1" ;; esac; done
  verify_set "$dir" "$key"
}

# ── list / prune ───────────────────────────────────────────────────────────
complete_sets() { # sets completos (por nombre ⇒ orden cronológico), uno por línea
  local d
  for d in "$BACKUP_DIR"/*/; do
    d="${d%/}"; [ -d "$d" ] && [ ! -L "$d" ] || continue
    [[ "$(basename "$d")" =~ $SET_RE ]] && [ "$(manifest_get "$d" complete 2>/dev/null)" = yes ] && echo "$d"
  done | sort
}

cmd_list() {
  load_config
  local d
  for d in "$BACKUP_DIR"/*/ "$BACKUP_DIR"/.partial-*/; do
    d="${d%/}"; [ -d "$d" ] || continue
    printf '%-48s %-10s %s\n' "$(basename "$d")" \
      "$([ "$(manifest_get "$d" complete 2>/dev/null)" = yes ] && echo completo || echo INCOMPLETO)" \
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
  [ -z "$(docker ps -q --filter "label=$BOT_LABEL")" ] || out+="bot "
  for c in $MIRUBRO_APP_CONTAINERS; do
    [ "$(docker container inspect -f '{{.State.Running}}' "$c" 2>/dev/null)" != true ] || out+="$c "
  done
  echo "$out"
}

db_table_count() { psql_q "$1" "$2" -c "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public';"; }

# Restaura un dump ya verificado en una base (vacía) de un contenedor
restore_one() { # set nombre clave contenedor var-db [rol]
  local dir="$1" name="$2" key="$3" c="$4" dbvar="$5" role="${6:-}" t0
  local args=(--exit-on-error --single-transaction --no-owner --no-privileges)
  [ -z "$role" ] || args+=(--role="$role")
  t0=$(date +%s)
  set +e
  cms_decrypt "$key" "$dir/$name.dump.cms" | in_pg "$c" "$dbvar" pg_restore "${args[@]}" >/dev/null
  local rc=("${PIPESTATUS[@]}"); set -e
  [ "${rc[0]}" = 0 ] && [ "${rc[1]}" = 0 ] || die "$name: pg_restore falló (descifrado=${rc[0]} restore=${rc[1]}); transacción revertida, la base quedó vacía"
  echo "${name}_restore_seconds=$(( $(date +%s) - t0 ))"
}

check_counts() { # set nombre contenedor var-db
  local dir="$1" name="$2" c="$3" dbvar="$4" want got
  want="$(manifest_get "$dir" "${name}_row_counts")"
  got="$(psql_q "$c" "$dbvar" -c "$COUNTS_SQL")"
  [ "$want" = "$got" ] || { diff <(tr ' ' '\n' <<< "$want") <(tr ' ' '\n' <<< "$got") >&2 || true; die "$name: conteos de filas distintos del manifiesto"; }
  log "$name: $(tr ' ' '\n' <<< "$got" | grep -c .) tablas, conteos idénticos al manifiesto"
}

check_migrations() { # set nombre contenedor var-db
  local dir="$1" name="$2" c="$3" dbvar="$4" sql
  if [ "$name" = recepcionista ]; then sql="$BOT_META_SQL"; else sql="$MR_META_SQL"; fi
  local got want k
  got="$(psql_q "$c" "$dbvar" -c "$sql" | tr '\n' ' ')"
  for k in migrations migrations_sha256; do
    want="$(manifest_get "$dir" "${name}_$k")"
    [[ " $got " == *" $k=$want "* ]] || die "$name: $k restaurado distinto del manifiesto"
  done
  [ "$name" != recepcionista ] || [ "$(manifest_get "$dir" recepcionista_failed_migrations)" = 0 ] \
    || die "recepcionista: el backup tiene migraciones de Prisma fallidas (resolver antes de usarlo)"
}

# Datos nunca más nuevos que el código: toda migración aplicada en el dump debe
# existir en la imagen que va a correr sobre ellos
check_bot_image() { # contenedor var-db imagen (agenterecep:<sha12>; las migraciones están en la de migrate)
  local c="$1" dbvar="$2" image="${3/#agenterecep:/agenterecep-migrate:}" missing
  docker image inspect "$image" >/dev/null 2>&1 || die "no existe la imagen local $image"
  missing="$(comm -23 \
    <(psql_q "$c" "$dbvar" -c "SELECT migration_name FROM _prisma_migrations WHERE finished_at IS NOT NULL AND rolled_back_at IS NULL ORDER BY 1;" | sort) \
    <(docker run --rm --network none --entrypoint sh "$image" -c 'ls /app/prisma/migrations' | grep -E '^[0-9]{14}_' | sort))"
  [ -z "$missing" ] || die "la imagen $image no conoce migraciones del backup: $(echo $missing) (usar una imagen igual o más nueva)"
  log "compatibilidad: $image conoce todas las migraciones del backup del bot"
}

check_mirubro_image() { # contenedor var-db imagen
  local c="$1" dbvar="$2" image="$3" missing
  docker image inspect "$image" >/dev/null 2>&1 || die "no existe la imagen local $image"
  missing="$(comm -23 \
    <(psql_q "$c" "$dbvar" -c "SELECT app || '.' || name FROM django_migrations ORDER BY 1;" | sort) \
    <(docker run --rm --network none --entrypoint python "$image" -c '
import pathlib, sysconfig
for root in ("/app", sysconfig.get_paths()["purelib"]):
    for p in pathlib.Path(root).rglob("migrations/[0-9]*.py"):
        print(p.parent.parent.name + "." + p.stem)' | sort -u))"
  # django_migrations guarda la etiqueta de la app; la mayoría coincide con el
  # directorio. Las que no, se informan (revisión manual), no se ocultan
  [ -z "$missing" ] || die "la imagen $image no conoce migraciones del backup de Mi Rubro: $(echo $missing | head -c 600)"
  log "compatibilidad: $image conoce todas las migraciones del backup de Mi Rubro"
}

cmd_restore() {
  local dir="" key="" bot_image="" mr_image="" mode=disposable only="" name
  dir="${1:-}"; shift || true
  while [ $# -gt 0 ]; do
    case "$1" in
      --key) key="$2"; shift 2 ;;
      --bot-image) bot_image="$2"; shift 2 ;;
      --mirubro-image) mr_image="$2"; shift 2 ;;
      --into-empty-production) mode=production; shift ;;
      --only) only="$2"; shift 2 ;;
      *) die "opción desconocida $1" ;;
    esac
  done
  [ -n "$dir" ] && [ -n "$key" ] || die "uso: restore <set> --key clave.pem [...]"
  [ -z "$only" ] || [ "$only" = bot ] || [ "$only" = mirubro ] || die "--only bot|mirubro"
  load_config
  verify_set "$dir" "$key"   # integridad + descifrado completo ANTES de tocar nada

  local report bot_c mr_c bot_role
  report="$(mktemp)"; trap 'rm -f "'"$report"'"' EXIT
  bot_role="$(manifest_get "$dir" recepcionista_database)"   # el rol de la app se llama como su base (13B)
  if [ "$mode" = disposable ]; then
    name="mirubro-restore-$(date -u +%Y%m%dt%H%M%Sz)"
    log "instancia descartable $name ($RESTORE_IMAGE, sin red)"
    docker volume create --label "$RESTORE_LABEL=true" "$name" >/dev/null
    docker run -d --name "$name" --label "$RESTORE_LABEL=true" --label "com.mirubro.backup.set=$(basename "$dir")" \
      --network none -v "$name:/var/lib/postgresql/data" \
      -e POSTGRES_USER=restore_admin -e POSTGRES_DB=postgres \
      -e POSTGRES_PASSWORD="$(openssl rand -hex 24)" \
      -e RECEPCIONISTA_DB_NAME="$bot_role" -e MIRUBRO_DB_NAME="$(manifest_get "$dir" mirubro_database)" \
      "$RESTORE_IMAGE" >/dev/null
    local i; for i in $(seq 1 60); do
      psql_q "$name" POSTGRES_DB -c 'SELECT 1' >/dev/null 2>&1 && break; sleep 1
    done
    sleep 2; psql_q "$name" POSTGRES_DB -c 'SELECT 1' >/dev/null || die "la instancia descartable no arrancó"
    # Rol de la app sin login (dueño de los objetos del bot, como en producción)
    psql_q "$name" POSTGRES_DB -v r="$bot_role" -v db="$bot_role" -v mdb="$(manifest_get "$dir" mirubro_database)" <<'SQL'
CREATE ROLE :"r" NOLOGIN;
CREATE DATABASE :"db" OWNER :"r";
CREATE DATABASE :"mdb";
SQL
    psql_q "$name" RECEPCIONISTA_DB_NAME -v r="$bot_role" <<< 'ALTER SCHEMA public OWNER TO :"r";'
    bot_c="$name"; mr_c="$name"
    echo "restore_target=$name" >> "$report"
  else
    local running; running="$(app_running)"
    [ -z "$running" ] || die "detener antes de restaurar en producción: $running(runbook §7)"
    bot_c="$BOT_PG_CONTAINER"; mr_c="$MIRUBRO_PG_CONTAINER"
    if [ "$only" != mirubro ]; then
      [ "$(db_table_count "$bot_c" RECEPCIONISTA_DB_NAME)" = 0 ] \
        || die "la base del bot en $bot_c NO está vacía: nunca se sobrescribe (crear volumen nuevo, runbook §7)"
      [ "$(docker exec "$bot_c" printenv RECEPCIONISTA_DB_USER)" = "$bot_role" ] || die "rol de la app distinto del manifiesto"
    fi
    if [ "$only" != bot ]; then
      [ "$(db_table_count "$mr_c" POSTGRES_DB)" = 0 ] \
        || die "la base de Mi Rubro en $mr_c NO está vacía: nunca se sobrescribe (runbook §7)"
    fi
    echo "restore_target=production" >> "$report"
    # MIRUBRO_DB_NAME para el resto del script = POSTGRES_DB del contenedor de Mi Rubro
  fi

  local mr_dbvar=POSTGRES_DB; [ "$mode" = disposable ] && mr_dbvar=MIRUBRO_DB_NAME
  if [ "$only" != bot ]; then
    log "restaurando Mi Rubro en $mr_c"
    restore_one "$dir" mirubro "$key" "$mr_c" "$mr_dbvar" >> "$report"
    check_counts "$dir" mirubro "$mr_c" "$mr_dbvar"
    check_migrations "$dir" mirubro "$mr_c" "$mr_dbvar"
    [ -z "$mr_image" ] || check_mirubro_image "$mr_c" "$mr_dbvar" "$mr_image"
  fi
  if [ "$only" != mirubro ]; then
    log "restaurando recepcionista en $bot_c"
    restore_one "$dir" recepcionista "$key" "$bot_c" RECEPCIONISTA_DB_NAME "$bot_role" >> "$report"
    check_counts "$dir" recepcionista "$bot_c" RECEPCIONISTA_DB_NAME
    check_migrations "$dir" recepcionista "$bot_c" RECEPCIONISTA_DB_NAME
    [ -z "$bot_image" ] || check_bot_image "$bot_c" RECEPCIONISTA_DB_NAME "$bot_image"
  fi
  cat "$report"
  log "OK: set $(basename "$dir") restaurado. ANTES de arrancar nada: reconcile (runbook §6) y arranque en cuarentena"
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
  # Credenciales de la instancia descartable: salen de su entorno y entran por
  # stdin (no argv); las integraciones salientes quedan apagadas
  docker exec "$c" sh -c 'printf "POSTGRES_PASSWORD=%s\nPOSTGRES_USER=%s\nPOSTGRES_DB=%s\n" "$POSTGRES_PASSWORD" "$POSTGRES_USER" "$MIRUBRO_DB_NAME"' \
    | docker run --rm -i --network "container:$c" --env-file "$envf" \
        -e POSTGRES_HOST=127.0.0.1 -e AGENT_TAKEOVER_ENABLED=false -e AGENT_INTEGRATION_ENABLED=false \
        --entrypoint sh "$image" -c 'set -a; . /dev/stdin; set +a; exec python manage.py provision_agent --verify-secrets' \
    || die "las credenciales restauradas NO se descifran con la clave recuperada"
}

# ── reconcile ──────────────────────────────────────────────────────────────
# Solo lectura sobre ambas bases. Exporta identificadores y versiones (UUIDs,
# enteros, estados; ningún texto de mensajes, nombre ni teléfono) y los cruza.
reconcile_export() { # bot_c mr_c mr_dbvar tmpdir
  local bc="$1" mc="$2" mv="$3" t="$4"
  psql_q "$bc" RECEPCIONISTA_DB_NAME -F, -c "SELECT l.id, coalesce(l.\"syncRevision\", 0), coalesce(o.\"targetVersion\", 0), coalesce(o.\"ackedVersion\", 0), CASE WHEN o.\"deadAt\" IS NULL THEN 0 ELSE 1 END FROM \"Lead\" l LEFT JOIN \"IntegrationOutbox\" o ON o.\"leadId\" = l.id AND o.target = 'mirubro';" > "$t/bot_leads"
  psql_q "$mc" "$mv" -F, -c "SELECT external_lead_id, applied_version FROM leads_leadagentstate;" > "$t/mr_leads"
  psql_q "$bc" RECEPCIONISTA_DB_NAME -F, -c "SELECT \"clientMessageId\", CASE WHEN \"acceptedAt\" IS NOT NULL THEN 'accepted' WHEN \"deadAt\" IS NOT NULL THEN 'dead' ELSE 'pending' END, id FROM \"HumanMessageDelivery\";" > "$t/bot_hmd"
  psql_q "$mc" "$mv" -F, -c "SELECT client_message_id, status FROM leads_leadstaffmessage;" > "$t/mr_staff"
  psql_q "$bc" RECEPCIONISTA_DB_NAME -F, -c "SELECT \"externalConversationId\", \"botPauseVersion\", CASE WHEN \"botPausedAt\" IS NULL THEN 'active' ELSE 'paused' END, id FROM \"Conversation\" WHERE \"externalConversationId\" IS NOT NULL;" > "$t/bot_conv"
  psql_q "$mc" "$mv" -F, -c "SELECT external_conversation_id, agent_applied_version, state FROM leads_conversationcontrol;" > "$t/mr_ctrl"
  psql_q "$bc" RECEPCIONISTA_DB_NAME -F, -c "SELECT \"eventId\", state FROM \"AIExecutionTelemetry\";" > "$t/bot_tel"
  psql_q "$mc" "$mv" -F, -c "SELECT event_id FROM leads_agentaiexecution;" > "$t/mr_ai"
  psql_q "$bc" RECEPCIONISTA_DB_NAME -c "SELECT count(*) FROM \"Message\" WHERE role = 'user' AND \"handledAt\" IS NULL;" > "$t/bot_pending_msgs"
}

cmd_reconcile() {
  local container="" plan=""
  while [ $# -gt 0 ]; do
    case "$1" in --container) container="$2"; shift 2 ;; --plan) plan="$2"; shift 2 ;; *) die "opción desconocida $1" ;; esac
  done
  load_config
  local bc mc mv t
  if [ -n "$container" ]; then
    [ "$(docker container inspect -f "{{ index .Config.Labels \"$RESTORE_LABEL\" }}" "$container" 2>/dev/null)" = true ] \
      || die "$container no es una instancia de restauración"
    bc="$container"; mc="$container"; mv=MIRUBRO_DB_NAME
  else
    bc="$BOT_PG_CONTAINER"; mc="$MIRUBRO_PG_CONTAINER"; mv=POSTGRES_DB
  fi
  t="$(mktemp -d)"; trap 'rm -rf "'"$t"'"' EXIT
  reconcile_export "$bc" "$mc" "$mv" "$t"
  [ -n "$plan" ] || plan=/dev/null
  awk -F, -v plan="$plan" -v pending="$(cat "$t/bot_pending_msgs")" -v target="$bc" '
    function q(s) { return "'"'"'" s "'"'"'" }
    FILENAME ~ /mr_leads$/  { mr[$1] = $2; next }
    FILENAME ~ /bot_leads$/ { bl[$1] = $0; next }
    FILENAME ~ /mr_staff$/  { ms[$1] = $2; next }
    FILENAME ~ /bot_hmd$/   { bh[$1] = $2; bhid[$1] = $3; next }
    FILENAME ~ /mr_ctrl$/   { mcv[$1] = $2; mcs[$1] = $3; next }
    FILENAME ~ /bot_conv$/  { bcv[$1] = $2; bcs[$1] = $3; bcid[$1] = $4; next }
    FILENAME ~ /mr_ai$/     { mai[$1] = 1; next }
    FILENAME ~ /bot_tel$/   { bt[$1] = $2; next }
    END {
      print "-- PROD-13E plan de reconciliación (generado; revisar antes de aplicar)" > plan
      print "-- destino: base del bot en " target > plan
      print "BEGIN;" > plan
      # Leads: revisión del bot (rev) vs versión aplicada en Mi Rubro (ma)
      for (id in bl) {
        split(bl[id], f, ","); rev = f[2] + 0; tv = f[3] + 0; ack = f[4] + 0; dead = f[5] + 0
        if (!(id in mr)) {
          if (rev > 0 && ack > 0) { c["L_bot_only_acked"]++
            print "UPDATE \"IntegrationOutbox\" SET \"ackedVersion\" = 0, \"nextAttemptAt\" = now(), \"attempts\" = 0, \"leaseUntil\" = NULL, \"deadAt\" = NULL, \"deadReason\" = NULL, \"firstFailedAt\" = NULL WHERE \"leadId\" = " q(id) " AND target = '"'"'mirubro'"'"';" > plan
          } else c["L_bot_only_pending"]++
          continue
        }
        ma = mr[id] + 0
        if (rev == ma) { c["L_equal"]++; continue }
        if (rev > ma) {
          if (ack > ma) { c["L_bot_ahead_acked"]++
            print "UPDATE \"IntegrationOutbox\" SET \"ackedVersion\" = " ma ", \"nextAttemptAt\" = now(), \"attempts\" = 0, \"leaseUntil\" = NULL, \"deadAt\" = NULL, \"deadReason\" = NULL, \"firstFailedAt\" = NULL WHERE \"leadId\" = " q(id) " AND target = '"'"'mirubro'"'"' AND \"targetVersion\" >= " ma ";" > plan
          } else c["L_bot_ahead_pending"]++
          continue
        }
        # Mi Rubro adelante: el bot generaría revisiones ya usadas
        if (rev == 0) { c["L_mr_ahead_never_synced_MANUAL"]++; print "-- MANUAL lead " id ": Mi Rubro v" ma ", el bot nunca lo sincronizó" > plan; continue }
        c["L_mr_ahead"]++
        print "UPDATE \"Lead\" SET \"syncRevision\" = " ma " WHERE id = " q(id) " AND \"syncRevision\" = " rev ";" > plan
        print "UPDATE \"IntegrationOutbox\" SET \"targetVersion\" = " ma ", \"ackedVersion\" = " ma ", \"leaseUntil\" = NULL, \"deadAt\" = NULL, \"deadReason\" = NULL WHERE \"leadId\" = " q(id) " AND target = '"'"'mirubro'"'"';" > plan
      }
      for (id in mr) if (!(id in bl)) { c["L_mr_only_MANUAL"]++; print "-- MANUAL lead " id ": está en Mi Rubro (v" mr[id] ") y no en el bot" > plan }
      # Mensajes humanos: lo pendiente en el bot pudo salir después del backup
      for (id in bh) {
        if (bh[id] == "pending") { c["H_bot_pending_QUARANTINE"]++
          print "UPDATE \"HumanMessageDelivery\" SET \"deadAt\" = now(), \"deadReason\" = '"'"'time_expired'"'"', \"lastError\" = '"'"'restore_quarantine'"'"', \"leaseUntil\" = NULL WHERE id = " q(bhid[id]) " AND \"acceptedAt\" IS NULL AND \"deadAt\" IS NULL;" > plan
        } else c["H_bot_" bh[id]]++
      }
      for (id in ms) if (!(id in bh)) {
        if (ms[id] == "delivered" || ms[id] == "queued") { c["H_mr_queued_missing_in_bot_MANUAL"]++; print "-- MANUAL mensaje humano " id ": Mi Rubro lo cree encolado y el bot no lo tiene (reescribir)" > plan }
        else c["H_mr_" ms[id] "_not_in_bot"]++
      }
      # Toma humana: si Mi Rubro la tiene tomada y el bot no, el bot respondería
      # en un chat humano → se pausa en el bot (dirección segura: el bot calla)
      for (id in mcs) {
        if (!(id in bcs)) { c["T_mr_only"]++; continue }
        if ((mcs[id] == "taken" || mcs[id] == "takeover_pending") && bcs[id] == "active") { c["T_mr_taken_bot_active_PAUSE"]++
          print "UPDATE \"Conversation\" SET \"botPausedAt\" = now(), \"botPausedBy\" = '"'"'mirubro'"'"' WHERE id = " q(bcid[id]) " AND \"botPausedAt\" IS NULL;" > plan
        } else if ((mcs[id] == "active" || mcs[id] == "release_pending") && bcs[id] == "paused") c["T_bot_paused_mr_active_REVIEW"]++
        else if (mcv[id] + 0 != bcv[id] + 0) c["T_version_differs_selfheals"]++
        else c["T_equal"]++
      }
      # Telemetría: idempotente por event_id (Mi Rubro responde duplicate)
      for (id in bt) {
        if (id in mai) c["A_in_both"]++
        else if (bt[id] == "sent") c["A_sent_missing_in_mr_REVIEW"]++
        else c["A_pending_will_send"]++
      }
      print "COMMIT;" > plan
      print "Mensajes entrantes sin atender en el bot: " pending " (con BOT_ENABLED=false se marcan sin atender y pasan a recepción; nunca se responden)"
      n = 0; for (k in c) keys[++n] = k
      for (i = 1; i <= n; i++) for (j = i + 1; j <= n; j++) if (keys[j] < keys[i]) { s = keys[i]; keys[i] = keys[j]; keys[j] = s }
      for (i = 1; i <= n; i++) printf "%-40s %d\n", keys[i], c[keys[i]]
    }' "$t/mr_leads" "$t/bot_leads" "$t/mr_staff" "$t/bot_hmd" "$t/mr_ctrl" "$t/bot_conv" "$t/mr_ai" "$t/bot_tel"
  if [ "$plan" != /dev/null ]; then
    log "plan: $plan ($(grep -c '^UPDATE' "$plan") UPDATE, $(grep -c '^-- MANUAL' "$plan") manual) sha256=$(sha256_of "$plan")"
    log "aplicar (bot detenido): backup.sh reconcile-apply $plan --confirm $(sha256_of "$plan")$([ -n "$container" ] && echo " --container $container")"
  fi
}

cmd_reconcile_apply() {
  local plan="${1:-}" confirm="" container=""; shift || true
  while [ $# -gt 0 ]; do
    case "$1" in --confirm) confirm="$2"; shift 2 ;; --container) container="$2"; shift 2 ;; *) die "opción desconocida $1" ;; esac
  done
  [ -f "$plan" ] || die "uso: reconcile-apply <plan.sql> --confirm <sha256>"
  load_config
  [ "$confirm" = "$(sha256_of "$plan")" ] || die "--confirm no coincide con el SHA-256 del plan (¿se modificó después de revisarlo?)"
  ! grep -qvE '^(BEGIN;|COMMIT;|-- .*|UPDATE "(IntegrationOutbox|Lead|HumanMessageDelivery|Conversation)" SET .*;)$' "$plan" \
    || die "el plan contiene sentencias fuera de las que genera reconcile"
  local c="$BOT_PG_CONTAINER"
  if [ -n "$container" ]; then
    [ "$(docker container inspect -f "{{ index .Config.Labels \"$RESTORE_LABEL\" }}" "$container" 2>/dev/null)" = true ] \
      || die "$container no es una instancia de restauración"
    c="$container"
  fi
  [ -z "$(docker ps -q --filter "label=$BOT_LABEL")" ] || die "el bot está corriendo: detenerlo antes de aplicar"
  psql_q "$c" RECEPCIONISTA_DB_NAME -f - < "$plan"
  log "plan aplicado en una transacción sobre $c"
}

# ── secrets ────────────────────────────────────────────────────────────────
SECRET_FILES=(infra/recepcionista/recepcionista.env infra/recepcionista/recepcionista-postgres.env
  infra/recepcionista/compose.env infra/recepcionista/backup.env infra/recepcionista/tls
  infra/recepcionista/backup-keys)

cmd_secrets() {
  load_config
  [ -n "$SECRETS_RECIPIENT_CERT" ] && [ -n "$SECRETS_OUT_DIR" ] || die "backup.env: faltan SECRETS_RECIPIENT_CERT / SECRETS_OUT_DIR"
  check_cert "$SECRETS_RECIPIENT_CERT"
  [ "$(cert_fp "$SECRETS_RECIPIENT_CERT")" != "$(cert_fp "$BACKUP_RECIPIENT_CERT")" ] \
    || die "la clave de secretos debe ser distinta de la de datos"
  local root out_abs bak_abs f out id
  root="$(cd "$HERE/../.." && pwd)"
  mkdir -p "$SECRETS_OUT_DIR"; chmod 700 "$SECRETS_OUT_DIR"
  out_abs="$(cd "$SECRETS_OUT_DIR" && pwd -P)"; bak_abs="$(mkdir -p "$BACKUP_DIR" && cd "$BACKUP_DIR" && pwd -P)"
  case "$out_abs/" in "$bak_abs/"*) die "SECRETS_OUT_DIR no puede estar dentro de BACKUP_DIR (datos y secretos separados)" ;; esac
  local files=()
  for f in "${SECRET_FILES[@]}"; do [ -e "$root/$f" ] || die "falta $f"; files+=("$f"); done
  [ -f "$MIRUBRO_ENV_FILE" ] || die "falta el .env de Mi Rubro ($MIRUBRO_ENV_FILE): Fernet y HMAC van en el juego"
  [ -z "$(find "$root/infra/recepcionista/tls" -name 'ca.key')" ] || die "tls/ca.key en el servidor (debe vivir solo en la bóveda)"
  id="$(date -u +%Y%m%dT%H%M%SZ)"
  out="$SECRETS_OUT_DIR/mirubro-secrets-$id.tar.cms"
  # El .env de Mi Rubro entra como services-api.env (sin tocar el original)
  tar -C "$root" -cf - --owner=0 --group=0 "${files[@]}" \
    --transform "s,^,mirubro-secrets-$id/," \
    -C "$(dirname "$MIRUBRO_ENV_FILE")" --transform "s,^\(mirubro-secrets-$id/\)\?$(basename "$MIRUBRO_ENV_FILE")\$,mirubro-secrets-$id/services-api.env," "$(basename "$MIRUBRO_ENV_FILE")" \
    | cms_encrypt "$SECRETS_RECIPIENT_CERT" > "$out"
  sha256sum "$out" | sed "s,  .*/,  ," > "$out.sha256"
  chmod 600 "$out" "$out.sha256"
  log "OK: $out — moverlo YA a la bóveda offline y borrarlo del servidor (runbook §5)"
  echo "$out"
}

cmd_secrets_restore() {
  local file="${1:-}" key="" out=""; shift || true
  while [ $# -gt 0 ]; do case "$1" in --key) key="$2"; shift 2 ;; *) out="$1"; shift ;; esac; done
  [ -f "$file" ] && [ -n "$key" ] && [ -n "$out" ] || die "uso: secrets-restore <archivo.tar.cms> --key clave.pem <dir-nuevo>"
  [ ! -e "$out" ] || die "$out ya existe (nunca se sobrescribe)"
  [ ! -f "$file.sha256" ] || ( cd "$(dirname "$file")" && sha256sum --quiet -c "$(basename "$file").sha256" ) \
    || die "checksum del juego de secretos inválido"
  ask_key_pass "$key"
  local tmp; tmp="$(mktemp -d)"; trap 'rm -rf "'"$tmp"'"' EXIT
  # Descifrado completo (tag GCM) antes de extraer: nada parcial en disco
  set +e; cms_decrypt "$key" "$file" > "$tmp/s.tar"; local rc=$?; set -e
  [ "$rc" = 0 ] || die "no se pudo descifrar (clave incorrecta o archivo alterado)"
  mkdir -m 700 "$out"
  tar -C "$out" --no-same-owner -xf "$tmp/s.tar"
  log "OK: secretos en $out (modo 700). Copiar a su lugar y borrar este directorio"
}

# ── keygen (estación del operador) ─────────────────────────────────────────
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

# ── pull (copia externa, corre en la máquina externa) ──────────────────────
cmd_pull() {
  local src="${1:-}" dst="${2:-}" d n=0
  [ -n "$src" ] && [ -n "$dst" ] || die "uso: pull <usuario@servidor:/dir-backups> <dir-local>"
  command -v rsync >/dev/null || die "falta rsync"
  mkdir -p "$dst"; chmod 700 "$dst"
  # --ignore-existing: nunca reescribe una copia externa; sin --delete: nunca borra.
  # Excluye sets en curso (.partial-*) y el lock
  rsync -a --ignore-existing --exclude '.partial-*' --exclude '.lock' "$src/" "$dst/"
  BACKUP_DIR="$dst"
  while IFS= read -r d; do verify_set "$d"; n=$((n + 1)); done < <(complete_sets)
  log "pull: $n set(s) verificados en $dst (retención externa: backup.sh prune con su propio backup.env)"
}

cmd_check() {
  load_config
  check_cert "$BACKUP_RECIPIENT_CERT"
  mkdir -p "$BACKUP_DIR" && [ -w "$BACKUP_DIR" ] || die "$BACKUP_DIR no es escribible"
  docker container inspect -f '{{.State.Running}}' "$MIRUBRO_PG_CONTAINER" 2>/dev/null | grep -qx true \
    || die "$MIRUBRO_PG_CONTAINER no está corriendo"
  # El PostgreSQL del bot puede no existir todavía (primer deploy: lo crea el paso 1)
  if docker container inspect "$BOT_PG_CONTAINER" >/dev/null 2>&1; then
    docker container inspect -f '{{.State.Running}}' "$BOT_PG_CONTAINER" | grep -qx true \
      || die "$BOT_PG_CONTAINER existe pero no está corriendo"
  fi
  log "check: OK (destino $BACKUP_DIR, destinatario $(cert_fp "$BACKUP_RECIPIENT_CERT" | cut -c1-16)…)"
}

case "${1:-}" in
  check) cmd_check ;;
  data) shift; cmd_data "$@" ;;
  verify) shift; cmd_verify "$@" ;;
  list) cmd_list ;;
  prune) shift; cmd_prune "$@" ;;
  restore) shift; cmd_restore "$@" ;;
  restore-cleanup) shift; cmd_restore_cleanup "$@" ;;
  verify-credentials) shift; cmd_verify_credentials "$@" ;;
  reconcile) shift; cmd_reconcile "$@" ;;
  reconcile-apply) shift; cmd_reconcile_apply "$@" ;;
  secrets) cmd_secrets ;;
  secrets-restore) shift; cmd_secrets_restore "$@" ;;
  keygen) shift; cmd_keygen "$@" ;;
  pull) shift; cmd_pull "$@" ;;
  *) sed -n '2,36p' "$0" >&2; exit 2 ;;
esac
