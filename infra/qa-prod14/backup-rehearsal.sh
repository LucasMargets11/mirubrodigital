#!/usr/bin/env bash
# PROD-14 PR 4.3 — Ensayo de backup y restauración con eliminaciones (descartable).
# Precondición: privacidad en etapa «ejecucion» y contactos P1..P8 sembrados (privacy.py prep).
#  1-2. backup de ambas bases (hora T0)      3. eliminación de P7 (posterior a T0)
#  4. registro independiente firmado          5. restauración del backup T0, servicios
#  sin tráfico entrante   6-7. reaplicación con el corte original + marcas   8. verificación
#  y recién después tráfico entrante (evento tardío y conversación nueva).
set -euo pipefail
export MSYS_NO_PATHCONV=1
HERE="$(cd "$(dirname "$0")" && pwd)"; cd "$HERE"
Q="bash $HERE/qa.sh"
BK=.runtime/backups; mkdir -p $BK
echo "== 1-2. backup de ambas bases"
NOW=$(date -u +%Y-%m-%dT%H:%M:%S+00:00)
docker exec prod14-qa-mr-postgres-1 pg_dump -U mirubro -d mirubro -Fc -f /backups/mr-T0.dump
docker exec prod14-qa-bot-postgres-1 sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f /backups/bot-T0.dump'
printf '{"backup_at": "%s"}\n' "$NOW" > $BK/rehearsal.json
ls -l $BK/*.dump | awk '{print $5, $9}'
sleep 2
echo "== 3. eliminación posterior al backup";   $Q driver privacy_bk.py delete 2>&1 | grep -E "^(OK|FALLA|==)"
echo "== 4. registro independiente";            $Q driver privacy_bk.py export 2>&1 | grep -E "^(OK|FALLA|==)"
echo "== 5. restauración aislada del backup T0 (servicios detenidos)"
$Q dc stop mr-api mr-worker mr-beat bot >/dev/null
docker exec prod14-qa-mr-postgres-1 sh -c 'dropdb -U mirubro --force mirubro && createdb -U mirubro mirubro && pg_restore -U mirubro -d mirubro /backups/mr-T0.dump'
docker exec prod14-qa-bot-postgres-1 sh -c 'dropdb -U "$POSTGRES_USER" --force "$POSTGRES_DB" && createdb -U "$POSTGRES_USER" "$POSTGRES_DB" && pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" /backups/bot-T0.dump'
$Q dc up -d mr-api bot >/dev/null; sleep 25   # worker/beat siguen detenidos; no entra tráfico
$Q driver privacy_bk.py check 2>&1 | grep -E "^(OK|FALLA|==)"
echo "== 5b. registro adulterado: debe rechazarse"
cp .runtime/deletion-register/register.jsonl .runtime/deletion-register/register.jsonl.orig
sed -i 's/"scope": "contact"/"scope": "business"/' .runtime/deletion-register/register.jsonl
$Q shell-script restore_reapply.py 2>&1 | grep -E '"result"' || true
mv .runtime/deletion-register/register.jsonl.orig .runtime/deletion-register/register.jsonl
echo "== 6-7. reaplicación con alcance y corte originales + marcas"
$Q shell-script restore_reapply.py 2>&1 | grep -vE "Container|WARNING|MercadoPago" | tail -20
echo "== 8. verificación de ambos sistemas y reconexión"
$Q dc up -d mr-worker mr-beat >/dev/null
$Q driver privacy_bk.py verify 2>&1 | grep -E "^(OK|FALLA|==)"
