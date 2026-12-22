#!/usr/bin/env bash
# PROD-14 PR 4.3 — Ensayo de ACTUALIZACIÓN de esquema (descartable, sin datos reales):
#   Mi Rubro: base migrada con la imagen anterior (OLD_MR) → migrate con la candidata.
#   Bot:      base migrada con la imagen anterior (OLD_BOT) → migrate deploy candidata.
# Luego: reversión de las migraciones PROD-14 en Mi Rubro (leads 0018, accounts 0037)
# y re-aplicación; chequeos de triggers y restricciones. Red interna sin salida.
set -euo pipefail
export MSYS_NO_PATHCONV=1
OLD_MR="${OLD_MR:-mirubro-api:11bbcfe1dd63}"
NEW_MR="${NEW_MR:-mirubro-api:ef1cd6ab9032-qa-parche-fiscal}"
OLD_BOT="${OLD_BOT:-agenterecep-migrate:562c03808456}"
NEW_BOT="${NEW_BOT:-agenterecep-migrate:501b0aa43198}"
NET=prod14-upg
PW=upg-throwaway
cleanup() { docker rm -f upg-mr-pg upg-bot-pg >/dev/null 2>&1 || true; docker network rm $NET >/dev/null 2>&1 || true; }
trap cleanup EXIT
cleanup
docker network create --internal $NET >/dev/null
docker run -d --name upg-mr-pg --network $NET -e POSTGRES_DB=mirubro -e POSTGRES_USER=mirubro -e POSTGRES_PASSWORD=$PW postgres:16-alpine >/dev/null
docker run -d --name upg-bot-pg --network $NET -e POSTGRES_DB=rec -e POSTGRES_USER=rec -e POSTGRES_PASSWORD=$PW postgres:16-alpine >/dev/null
for c in upg-mr-pg upg-bot-pg; do until docker exec $c pg_isready -q; do sleep 1; done; done
sleep 2
mr() { local img=$1; shift
  docker run --rm --network $NET --entrypoint sh -e DJANGO_SECRET_KEY=upg-$RANDOM-only -e DJANGO_DEBUG=False \
    -e POSTGRES_HOST=upg-mr-pg -e POSTGRES_DB=mirubro -e POSTGRES_USER=mirubro -e POSTGRES_PASSWORD=$PW \
    -e REDIS_URL=redis://none:6379/0 "$img" -c "$*"; }
bot() { docker run --rm --network $NET -e DATABASE_URL=postgresql://rec:$PW@upg-bot-pg:5432/rec "$1"; }
count() { docker exec upg-mr-pg psql -U mirubro -d mirubro -Atc "select count(*) from django_migrations"; }

echo "== Mi Rubro: esquema anterior ($OLD_MR)"
mr "$OLD_MR" "python manage.py migrate --noinput >/dev/null && echo ok"
echo "migraciones aplicadas: $(count)"
echo "== Mi Rubro: actualización a la candidata ($NEW_MR)"
mr "$NEW_MR" "python manage.py migrate --noinput | grep -E 'Applying (leads|accounts)\.' ; python manage.py check --database default --tag database"
echo "migraciones aplicadas: $(count)"
mr "$NEW_MR" "python manage.py makemigrations --check --dry-run | tail -1"
echo "== triggers de aislamiento (0022) y restricciones PROD-14"
docker exec upg-mr-pg psql -U mirubro -d mirubro -Atc "select tgname from pg_trigger where not tgisinternal and tgname like '%waba%' order by 1"
docker exec upg-mr-pg psql -U mirubro -d mirubro -Atc "select count(*) || ' restricciones privacy_req_*' from pg_constraint where conname like 'privacy_req_%'"
echo "== reversión PROD-14 en Mi Rubro (leads→0018, accounts→0037) y re-aplicación"
mr "$NEW_MR" "python manage.py migrate leads 0018 --noinput | grep -c Unapplying; python manage.py migrate accounts 0037 --noinput | grep -c Unapplying"
docker exec upg-mr-pg psql -U mirubro -d mirubro -Atc "select coalesce(to_regclass('leads_privacyrequest')::text,'(sin tabla privacy)'), (select count(*) from pg_trigger where not tgisinternal and tgname like '%waba%') || ' triggers waba'"
mr "$NEW_MR" "python manage.py migrate --noinput | grep -cE 'Applying (leads|accounts)'; python manage.py check --database default --tag database"
echo "migraciones aplicadas: $(count)"

echo "== Bot: esquema anterior ($OLD_BOT) → candidata ($NEW_BOT)"
bot "$OLD_BOT" | tail -2
bot "$NEW_BOT" | grep -E "Applying|applied|No pending" | tail -6
docker exec upg-bot-pg psql -U rec -d rec -Atc "select count(*) || ' migraciones bot' from _prisma_migrations where finished_at is not null"
echo "== fin"
