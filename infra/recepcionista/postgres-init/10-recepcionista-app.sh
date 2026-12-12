#!/bin/sh
# PROD-13B — Solo corre al inicializar un volumen vacío (entrypoint oficial).
#
# POSTGRES_USER es el superusuario de ESTA instancia (mantenimiento, backups);
# el bot y sus migraciones usan RECEPCIONISTA_DB_USER: LOGIN, sin superusuario,
# sin CREATEDB/CREATEROLE, dueño únicamente de RECEPCIONISTA_DB_NAME.
# Nadie más (PUBLIC) puede conectarse a esa base ni a las de mantenimiento.
set -eu

: "${RECEPCIONISTA_DB_NAME:?}"
: "${RECEPCIONISTA_DB_USER:?}"
: "${RECEPCIONISTA_DB_PASSWORD:?}"

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v app_db="$RECEPCIONISTA_DB_NAME" -v app_user="$RECEPCIONISTA_DB_USER" \
  -v app_password="$RECEPCIONISTA_DB_PASSWORD" <<'SQL'
CREATE ROLE :"app_user" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
  CONNECTION LIMIT 20 PASSWORD :'app_password';
CREATE DATABASE :"app_db" OWNER :"app_user";
REVOKE ALL ON DATABASE :"app_db" FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE :"app_db" TO :"app_user";
REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;
REVOKE CONNECT ON DATABASE template1 FROM PUBLIC;
SQL

if [ "$POSTGRES_DB" != postgres ] && [ "$POSTGRES_DB" != "$RECEPCIONISTA_DB_NAME" ]; then
  psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
    -v admin_db="$POSTGRES_DB" -c 'REVOKE CONNECT ON DATABASE :"admin_db" FROM PUBLIC;'
fi

# El esquema public de la base del bot pasa a ser del rol de la app (Prisma lo
# usa; PG16 ya no da CREATE a PUBLIC)
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$RECEPCIONISTA_DB_NAME" \
  -v app_user="$RECEPCIONISTA_DB_USER" <<'SQL'
ALTER SCHEMA public OWNER TO :"app_user";
REVOKE ALL ON SCHEMA public FROM PUBLIC;
SQL
