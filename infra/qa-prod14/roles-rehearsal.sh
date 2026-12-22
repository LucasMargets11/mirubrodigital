#!/usr/bin/env bash
# PROD-14 PR 4.3 — Ensayo de roles de PostgreSQL (PR 4.1 §6.3) en una base
# DESCARTABLE: copia de la base QA (datos ficticios) en un servidor aparte y
# en una red interna sin salida. No toca roles de producción ni del entorno QA.
#
#   1. Restaura la copia como el dueño histórico `mirubro` (situación actual).
#   2. Aplica el SQL de referencia del PR 4.1 §6.3 (+ mirubro_backup).
#   3. App (`mirubro_app`): DML sí; DDL/TRUNCATE/triggers/funciones no;
#      Django check, chequeo de aislamiento y tareas de Celery en proceso.
#   4. Migrador (`mirubro_migrator` + role=mirubro_owner): revertir y
#      reaplicar las migraciones PROD-14; objetos nuevos del dueño y con DML
#      para la app por DEFAULT PRIVILEGES.
#   5. Backup (`mirubro_backup`): pg_dump sin escritura; restauración en otra
#      base como mirubro_owner; triggers habilitados y 0 violaciones.
set -uo pipefail
export MSYS_NO_PATHCONV=1
HERE="$(cd "$(dirname "$0")" && pwd)"
IMG="${MR_IMAGE:-mirubro-api:ef1cd6ab9032-qa-parche-fiscal}"
NET=prod14-roles
PG=roles-pg
SUPER=rolesadmin                       # superusuario del servidor descartable (rol «de la nube»)
SPW="roles-$RANDOM$RANDOM"; OPW="old-$RANDOM$RANDOM"; APW="app-$RANDOM$RANDOM"
MPW="mig-$RANDOM$RANDOM"; BPW="bak-$RANDOM$RANDOM"
OUT="$HERE/.runtime/evidence/roles-rehearsal"
mkdir -p "$OUT"
cleanup() { docker rm -f $PG >/dev/null 2>&1; docker network rm $NET >/dev/null 2>&1; }
trap cleanup EXIT
cleanup
PASS=0; FAIL=0
ok()  { echo "OK    $*"; PASS=$((PASS+1)); }
bad() { echo "FALLA $*"; FAIL=$((FAIL+1)); }
expect_ok()   { local d=$1; shift; if "$@" >"$OUT/last.log" 2>&1; then ok "$d"; else bad "$d — $(tail -1 "$OUT/last.log")"; fi; }
# Solo cuenta como denegado un error del servidor (ERROR: …); una falla de conexión es FALLA.
expect_fail() { local d=$1; shift
  if "$@" >"$OUT/last.log" 2>&1; then bad "$d (se permitió)"
  elif grep -qE 'FATAL|psql: error|could not connect|No such container' "$OUT/last.log"; then bad "$d — no se pudo probar: $(grep -m1 -E 'FATAL|error' "$OUT/last.log" | cut -c1-90)"
  elif grep -qE 'ERROR: |CommandError|ProgrammingError|InsufficientPrivilege|permission denied' "$OUT/last.log"; then ok "$d — $(grep -m1 -oE '(ERROR: |permission denied|InsufficientPrivilege|ProgrammingError).*' "$OUT/last.log" | cut -c1-90)"
  else bad "$d — falla no reconocida: $(tail -1 "$OUT/last.log" | cut -c1-90)"; fi; }
sql() { local user=$1 pw=$2 db=$3; shift 3; docker exec -e PGPASSWORD="$pw" $PG psql -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "$user" -d "$db" -Atc "$*"; }
django() { local user=$1 pw=$2 db=$3 opts=$4; shift 4
  docker run --rm --network $NET --entrypoint sh -e DJANGO_SECRET_KEY="roles-$RANDOM" -e DJANGO_DEBUG=False \
    -e POSTGRES_HOST=$PG -e POSTGRES_DB="$db" -e POSTGRES_USER="$user" -e POSTGRES_PASSWORD="$pw" -e PGOPTIONS="$opts" \
    -e REDIS_URL=redis://none:6379/0 -e CELERY_TASK_ALWAYS_EAGER=true "$IMG" -c "$*" 2>&1 | grep -vE 'MercadoPago|^\{"timestamp".*WARNING'; return ${PIPESTATUS[0]}; }

echo "== 0. copia de la base QA (ficticia) → servidor descartable"
docker network create --internal $NET >/dev/null
docker run -d --name $PG --network $NET -e POSTGRES_USER=$SUPER -e POSTGRES_PASSWORD="$SPW" -e POSTGRES_DB=postgres postgres:16-alpine >/dev/null
until docker exec $PG pg_isready -q -h 127.0.0.1 -U $SUPER; do sleep 1; done; sleep 2
docker exec prod14-qa-mr-postgres-1 pg_dump -U mirubro -d mirubro --no-owner --no-privileges -Fc > "$OUT/qa-copy.dump"
sql $SUPER "$SPW" postgres "CREATE ROLE mirubro LOGIN PASSWORD '$OPW'"
sql $SUPER "$SPW" postgres "CREATE DATABASE mirubro OWNER mirubro"
docker exec -i -e PGPASSWORD="$OPW" $PG pg_restore -h 127.0.0.1 -U mirubro -d mirubro --no-owner < "$OUT/qa-copy.dump" \
  && ok "copia restaurada como el dueño histórico (mirubro)" || bad "restauración inicial"
echo "tablas: $(sql mirubro "$OPW" mirubro "select count(*) from pg_tables where schemaname='public'")"

echo "== 1. SQL de referencia del PR 4.1 §6.3 (+ mirubro_backup)"
docker exec -i -e PGPASSWORD="$SPW" $PG psql -v ON_ERROR_STOP=1 -h 127.0.0.1 -U $SUPER -d mirubro >"$OUT/apply.log" 2>&1 <<SQL && ok "roles y privilegios aplicados" || bad "aplicar roles — $(tail -2 "$OUT/apply.log")"
CREATE ROLE mirubro_owner NOLOGIN;
CREATE ROLE mirubro_migrator LOGIN PASSWORD '$MPW' IN ROLE mirubro_owner;
CREATE ROLE mirubro_app LOGIN PASSWORD '$APW';
CREATE ROLE mirubro_backup LOGIN PASSWORD '$BPW' IN ROLE pg_read_all_data;
ALTER DATABASE mirubro OWNER TO mirubro_owner;
ALTER SCHEMA public OWNER TO mirubro_owner;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT CONNECT ON DATABASE mirubro TO mirubro_app;
GRANT USAGE ON SCHEMA public TO mirubro_app;
REASSIGN OWNED BY mirubro TO mirubro_owner;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO mirubro_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO mirubro_app;
ALTER DEFAULT PRIVILEGES FOR ROLE mirubro_owner IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO mirubro_app;
ALTER DEFAULT PRIVILEGES FOR ROLE mirubro_owner IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO mirubro_app;
SQL
own=$(sql $SUPER "$SPW" mirubro "select count(*) from pg_class c join pg_namespace n on n.oid=c.relnamespace where n.nspname='public' and pg_get_userbyid(c.relowner)<>'mirubro_owner'")
fown=$(sql $SUPER "$SPW" mirubro "select count(*) from pg_proc p join pg_namespace n on n.oid=p.pronamespace where n.nspname='public' and p.proname like 'leads_%' and pg_get_userbyid(p.proowner)<>'mirubro_owner'")
[ "$own" = 0 ] && [ "$fown" = 0 ] && ok "tablas, secuencias y funciones 0022 propiedad de mirubro_owner" || bad "propiedad: $own relaciones / $fown funciones ajenas"

echo "== 2. mirubro_app: DML sí, DDL y triggers no"
expect_ok   "app: SELECT/UPDATE (DML)" sql mirubro_app "$APW" mirubro "select count(*) from leads_agentchannel; update leads_agentchannel set is_active=is_active where false;"
expect_fail "app: ALTER TABLE … DISABLE TRIGGER (aislamiento 0022)" sql mirubro_app "$APW" mirubro "ALTER TABLE leads_agentchannel DISABLE TRIGGER leads_agentchannel_waba_isolation"
expect_fail "app: DROP TRIGGER" sql mirubro_app "$APW" mirubro "DROP TRIGGER leads_agentchannel_waba_isolation ON leads_agentchannel"
expect_fail "app: CREATE OR REPLACE de la función del trigger" sql mirubro_app "$APW" mirubro "CREATE OR REPLACE FUNCTION leads_waba_isolation_require_level() RETURNS void LANGUAGE sql AS 'select 1'"
expect_fail "app: ALTER FUNCTION (dueño)" sql mirubro_app "$APW" mirubro "ALTER FUNCTION leads_agentchannel_waba_isolation() OWNER TO mirubro_app"
expect_fail "app: session_replication_role=replica (saltear triggers)" sql mirubro_app "$APW" mirubro "SET session_replication_role = replica"
expect_fail "app: TRUNCATE" sql mirubro_app "$APW" mirubro "TRUNCATE leads_privacyrequest"
expect_fail "app: CREATE TABLE en public" sql mirubro_app "$APW" mirubro "CREATE TABLE qa_x(id int)"
expect_fail "app: DROP TABLE" sql mirubro_app "$APW" mirubro "DROP TABLE leads_lead"
expect_fail "app: leer otra base del servidor (postgres)" sql mirubro_app "$APW" postgres "select 1 from pg_database limit 1; create table x(i int)"
tg=$(sql $SUPER "$SPW" mirubro "select string_agg(tgname||'='||tgenabled::text, ',') from pg_trigger where tgname like '%waba_isolation'")
echo "triggers: $tg"
expect_ok "Django con mirubro_app: check --database" django mirubro_app "$APW" mirubro "" "python manage.py check --database default"
expect_ok "Django con mirubro_app: chequeo de aislamiento (comando)" django mirubro_app "$APW" mirubro "" "python manage.py check_whatsapp_waba_isolation"
expect_ok "Celery con mirubro_app: tareas programadas en proceso (aislamiento, retries, purga)" django mirubro_app "$APW" mirubro "" \
  "python manage.py shell -c \"from apps.leads import tasks as t; [getattr(t, n).apply().get() for n in ('check_whatsapp_waba_isolation','retry_whatsapp_disconnections','purge_whatsapp_signup_secrets','retry_due_staff_messages','retry_due_takeover_commands')]; print('ok')\""
expect_fail "Django con mirubro_app: migrate (sin DDL)" django mirubro_app "$APW" mirubro "" "python manage.py migrate leads 0022 --noinput"

echo "== 3. mirubro_migrator (role=mirubro_owner): revertir y reaplicar PROD-14"
expect_ok "migrador: revertir leads→0022" django mirubro_migrator "$MPW" mirubro "-c role=mirubro_owner" "python manage.py migrate leads 0022 --noinput"
expect_ok "migrador: reaplicar" django mirubro_migrator "$MPW" mirubro "-c role=mirubro_owner" "python manage.py migrate --noinput"
newown=$(sql $SUPER "$SPW" mirubro "select pg_get_userbyid(relowner) from pg_class where relname='leads_privacyrequest'")
[ "$newown" = mirubro_owner ] && ok "tabla recreada por la migración es de mirubro_owner" || bad "dueño de leads_privacyrequest = $newown"
expect_ok "app: DML sobre la tabla recreada (DEFAULT PRIVILEGES)" sql mirubro_app "$APW" mirubro "select count(*) from leads_privacyrequest"
expect_fail "migrador: es LOGIN pero sin superusuario (no puede crear roles)" sql mirubro_migrator "$MPW" mirubro "CREATE ROLE qa_intruso"

echo "== 4. mirubro_backup: dump sin escritura y restauración aislada"
expect_fail "backup: no puede escribir" sql mirubro_backup "$BPW" mirubro "update leads_lead set id=id where false"
expect_ok "backup: pg_dump --no-owner --no-privileges" docker exec -e PGPASSWORD="$BPW" $PG sh -c "pg_dump -h 127.0.0.1 -U mirubro_backup -d mirubro --no-owner --no-privileges -Fc -f /tmp/bk.dump"
sql $SUPER "$SPW" postgres "CREATE DATABASE mirubro_restore OWNER mirubro_owner" >/dev/null
docker exec -i -e PGPASSWORD="$SPW" $PG psql -h 127.0.0.1 -U $SUPER -d mirubro_restore -c "REVOKE CREATE ON SCHEMA public FROM PUBLIC; ALTER SCHEMA public OWNER TO mirubro_owner; GRANT CONNECT ON DATABASE mirubro_restore TO mirubro_app; GRANT USAGE ON SCHEMA public TO mirubro_app; ALTER DEFAULT PRIVILEGES FOR ROLE mirubro_owner IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO mirubro_app; ALTER DEFAULT PRIVILEGES FOR ROLE mirubro_owner IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO mirubro_app;" >/dev/null
expect_ok "restauración como mirubro_owner (pg_restore --no-owner --role)" docker exec -e PGPASSWORD="$MPW" $PG sh -c "pg_restore -h 127.0.0.1 -U mirubro_migrator --role=mirubro_owner --no-owner -d mirubro_restore /tmp/bk.dump"
rtg=$(sql $SUPER "$SPW" mirubro_restore "select count(*) from pg_trigger where tgname like '%waba_isolation' and tgenabled='O'")
[ "$rtg" = 2 ] && ok "restaurada: 2 triggers de aislamiento habilitados" || bad "restaurada: triggers habilitados=$rtg"
expect_ok "restaurada: Django check con mirubro_app" django mirubro_app "$APW" mirubro_restore "" "python manage.py check --database default"
expect_ok "restaurada: chequeo de aislamiento con mirubro_app" django mirubro_app "$APW" mirubro_restore "" "python manage.py check_whatsapp_waba_isolation"

echo "== 5. reversión del cambio de roles (plan §6.4)"
expect_ok "REASSIGN OWNED BY mirubro_owner TO mirubro" sql $SUPER "$SPW" mirubro "REASSIGN OWNED BY mirubro_owner TO mirubro"
expect_ok "el usuario histórico vuelve a operar" sql mirubro "$OPW" mirubro "select count(*) from leads_lead"
rm -f "$OUT/qa-copy.dump" "$OUT/last.log"
echo "== resultado: $PASS OK, $FAIL fallas"
[ "$FAIL" = 0 ]
