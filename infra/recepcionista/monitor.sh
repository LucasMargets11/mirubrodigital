#!/usr/bin/env bash
# PROD-13F — Monitor operativo del recepcionista (y de lo que necesita de Mi Rubro).
# Runbook: docs/deploy/PROD13F_MONITOREO_ALERTAS_RECEPCIONISTA.md
#
# En el servidor (systemd timer cada 5 min, systemd/mirubro-recepcionista-monitor.*):
#   monitor.sh run                 comprobaciones + alertas (deduplicadas, con recuperación)
#   monitor.sh check               solo comprobaciones: imprime hallazgos, no notifica ni toca el estado
#   monitor.sh status              alertas activas según el estado guardado
#   monitor.sh maintenance <min>|off   silencia la disponibilidad (deploy/restauración manual)
#   monitor.sh test-alert          envía un evento de prueba por la cadena de notificación
#
# En el equipo externo (el mismo que hace `backup.sh pull`; timer propio):
#   monitor.sh external            endpoints públicos + antigüedad de la última copia externa válida
#
# Principios:
#   - Solo lectura sobre los servicios: nunca inferencias de IA, nunca mensajes de WhatsApp,
#     nunca credenciales de Meta/OpenAI. Las sondas HTTP son peticiones SIN firma que el
#     propio stack rechaza (401/404) sin efectos.
#   - Las alertas llevan claves, códigos, conteos e ids numéricos de comercio; nunca
#     teléfonos, mensajes, tokens ni líneas de log (los logs se CUENTAN, no se reenvían).
#   - Fuentes existentes: healthchecks de Docker, /health del bot, alertas del propio bot
#     (MIRUBRO SYNC ALERT…), access log del nginx del webhook (13C), estado de Platform
#     Admin (manage.py receptionist_monitor) y sets de backup.sh (13E.1).
#   - Notificación: email interno de operaciones de Mi Rubro (manage.py
#     receptionist_ops_alert); si Mi Rubro no puede enviar, MONITOR_FALLBACK_ALERT_COMMAND.
#
# Configuración: infra/recepcionista/monitor.env (copiar monitor.env.example). Se lee sin
# evaluarlo (como deploy.sh / backup.sh).
set -uo pipefail
umask 077

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MONITOR_ENV="${RECEPCIONISTA_MONITOR_ENV:-$HERE/monitor.env}"
BOT=mirubro-recepcionista
BOT_PG=mirubro-recepcionista-postgres
TLS=mirubro-recepcionista-tls
EGRESS=mirubro-recepcionista-egress
PROBE_UA='mirubro-recepcionista-monitor/1'
EXTERNAL_UA='mirubro-recepcionista-monitor-external/1'
QUARANTINE_SWITCHES='BOT_ENABLED MIRUBRO_SYNC_ENABLED MIRUBRO_AI_TELEMETRY_ENABLED AI_USAGE_METERING_ENABLED MIRUBRO_TAKEOVER_ENABLED MIRUBRO_HUMAN_MESSAGES_ENABLED'

log() { echo "recepcionista-monitor: $*" >&2; }
die() { log "ERROR: $*"; exit 2; }
NOW=$(date -u +%s)

env_get() { awk -v k="$2" 'index($0, k "=") == 1 { v = substr($0, length(k) + 2) } END { print v }' "$1"; }
cfg() { # clave [default]
  local v=""
  [ -f "$MONITOR_ENV" ] && v="$(env_get "$MONITOR_ENV" "$1")"
  printf '%s' "${v:-${2:-}}"
}
int_cfg() { local v; v="$(cfg "$1" "$2")"; [[ "$v" =~ ^[0-9]+$ ]] || die "monitor.env: $1 no es un entero"; printf '%s' "$v"; }

load_config() {
  STATE_DIR="$(cfg MONITOR_STATE_DIR /var/lib/mirubro-recepcionista-monitor)"
  HOST_LABEL="$(cfg MONITOR_HOST_LABEL prod)"
  [[ "$HOST_LABEL" =~ ^[a-z0-9-]{1,24}$ ]] || die "monitor.env: MONITOR_HOST_LABEL inválido"
  MR_API="$(cfg MIRUBRO_API_CONTAINER mirubro-api)"
  MR_PG="$(cfg MIRUBRO_PG_CONTAINER mirubro-postgres)"
  MR_ALERT_CONTAINERS="$(cfg MIRUBRO_ALERT_CONTAINERS "mirubro-api mirubro-celery-worker")"
  NGINX_LOG="$(cfg NGINX_WEBHOOK_ACCESS_LOG)"
  PUBLIC_HOST="$(cfg PUBLIC_WEBHOOK_HOST)"
  WEBHOOK_PORT="$(int_cfg WEBHOOK_LOOPBACK_PORT 8480)"
  DISK_PATHS="$(cfg DISK_PATHS /)"
  EXTERNAL_WATCHER_IP="$(cfg EXTERNAL_WATCHER_IP)"
  FALLBACK_CMD="$(cfg MONITOR_FALLBACK_ALERT_COMMAND)"
  FUNCTIONAL_EVERY="$(int_cfg MONITOR_FUNCTIONAL_EVERY_MIN 15)"
  OPENAI_HOLD_MIN="$(int_cfg MONITOR_OPENAI_HOLD_MIN 60)"
  RECOVERY_RUNS="$(int_cfg MONITOR_RECOVERY_RUNS 2)"
  REPEAT_CRITICAL="$(int_cfg MONITOR_REPEAT_CRITICAL_MIN 360)"
  REPEAT_WARNING="$(int_cfg MONITOR_REPEAT_WARNING_MIN 1440)"
  BACKUP_WARN_H="$(int_cfg BACKUP_LOCAL_WARN_HOURS 7)"
  BACKUP_CRIT_H="$(int_cfg BACKUP_LOCAL_CRIT_HOURS 13)"
  EXTERNAL_WARN_H="$(int_cfg BACKUP_EXTERNAL_WARN_HOURS 30)"
  EXTERNAL_CRIT_H="$(int_cfg BACKUP_EXTERNAL_CRIT_HOURS 48)"
  EXTERNAL_SILENT_MIN="$(int_cfg EXTERNAL_WATCHER_SILENT_MIN 30)"
  PENDING_WARN_MIN="$(int_cfg BOT_PENDING_WARN_MIN 10)"
  PENDING_CRIT_MIN="$(int_cfg BOT_PENDING_CRIT_MIN 30)"
  DISK_WARN="$(int_cfg DISK_WARN_PERCENT 80)"
  DISK_CRIT="$(int_cfg DISK_CRIT_PERCENT 90)"
  MEM_WARN="$(int_cfg CONTAINER_MEM_WARN_PERCENT 90)"
  MEM_CRIT="$(int_cfg CONTAINER_MEM_CRIT_PERCENT 97)"
  CPU_WARN="$(int_cfg CONTAINER_CPU_WARN_PERCENT_OF_LIMIT 90)"
  HTTP5XX_MIN="$(int_cfg WEBHOOK_5XX_PER_RUN 5)"
  HTTP429_MIN="$(int_cfg WEBHOOK_429_PER_RUN 20)"
  META401_MIN="$(int_cfg META_401_PER_RUN 3)"
  BACKUP_ENV="$(cfg RECEPCIONISTA_BACKUP_ENV "${RECEPCIONISTA_BACKUP_ENV:-$HERE/backup.env}")"
  export RECEPCIONISTA_BACKUP_ENV="$BACKUP_ENV"   # el mismo para backup.sh (restore-state, verify)
  mkdir -p "$STATE_DIR" 2>/dev/null && [ -w "$STATE_DIR" ] || die "$STATE_DIR no es escribible"
  ALERTS="$STATE_DIR/alerts.tsv"; KV="$STATE_DIR/state.kv"; MLOG="$STATE_DIR/monitor.log"
  touch "$ALERTS" "$KV" "$MLOG"
}

# ── estado clave=valor (contadores, cursores, últimos vistos) ───────────────
kv_get() { awk -F'\t' -v k="$1" '$1 == k { v = $2 } END { print v }' "$KV"; }
kv_set() { local tmp="$KV.tmp"; awk -F'\t' -v k="$1" '$1 != k' "$KV" > "$tmp"; printf '%s\t%s\n' "$1" "$2" >> "$tmp"; mv "$tmp" "$KV"; }
kv_del_prefix() { local tmp="$KV.tmp"; awk -F'\t' -v p="$1" 'index($1, p) != 1' "$KV" > "$tmp"; mv "$tmp" "$KV"; }
streak() { # clave condición(0/1) → imprime la racha (corridas seguidas con la condición)
  local n=0; if [ "$2" = 1 ]; then n=$(( $(kv_get "streak.$1" | grep -E '^[0-9]+$' || echo 0) + 1 )); fi
  kv_set "streak.$1" "$n"; echo "$n"
}

# ── hallazgos ───────────────────────────────────────────────────────────────
# Mensajes con plantillas fijas: códigos, conteos, ids numéricos. Nunca un
# valor leído de un log o de una petición.
FINDINGS=()
emit() { # gravedad clave mensaje
  case "$1" in critical|warning|commercial) ;; *) log "gravedad inválida $1"; return ;; esac
  [[ "$2" =~ ^[a-z0-9][a-z0-9_.:-]{0,95}$ ]] || { log "clave inválida descartada"; return; }
  FINDINGS+=("$1"$'\t'"$2"$'\t'"$3")
}

MAINTENANCE=""   # motivo, si la disponibilidad está silenciada
in_maintenance() { [ -n "$MAINTENANCE" ]; }

cinspect() { docker container inspect -f "$2" "$1" 2>/dev/null; }
cenv() { docker container inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$1" 2>/dev/null | sed -n "s/^$2=//p" | tail -n1; }
# "running" estricto: un contenedor pausado tiene Running=true pero no atiende
running() { [ "$(cinspect "$1" '{{.State.Status}}')" = running ]; }
iso_epoch() { date -u -d "$1" +%s 2>/dev/null || echo 0; }

detect_maintenance() {
  local until; until="$(kv_get maintenance.until)"
  if [ -d "$HERE/.deploy.lock" ]; then MAINTENANCE=deploy
  elif [[ "$until" =~ ^[0-9]+$ ]] && [ "$until" -gt "$NOW" ]; then MAINTENANCE=manual
  fi
  RESTORE_STATE=none
  if running "$BOT_PG"; then
    RESTORE_STATE="$(bash "$HERE/backup.sh" restore-state 2>/dev/null || echo unknown)"
  fi
  case "$RESTORE_STATE" in
    none|released) ;;
    restored|reconciled)
      [ -n "$MAINTENANCE" ] || MAINTENANCE="restore-$RESTORE_STATE"
      emit warning "restore.$RESTORE_STATE" "base del bot restaurada ($RESTORE_STATE): bot detenido o en cuarentena hasta restore-release (runbook 13E §6)" ;;
    *) emit warning restore.unknown "no se pudo leer la marca de restauración de la base del bot" ;;
  esac
  if [ -n "$MAINTENANCE" ]; then
    local since; since="$(kv_get maintenance.since)"
    [[ "$since" =~ ^[0-9]+$ ]] || { since=$NOW; kv_set maintenance.since "$NOW"; }
    [ $(( NOW - since )) -lt 7200 ] || emit warning monitor.maintenance_long "mantenimiento ($MAINTENANCE) activo hace $(( (NOW - since) / 60 )) min: disponibilidad silenciada"
  else
    kv_set maintenance.since ""
  fi
}

# ── infraestructura ─────────────────────────────────────────────────────────
check_containers() {
  local deployed_mtime prev_check c svc info status health restarts started oom
  deployed_mtime=$(stat -c %Y "$HERE/.deployed" 2>/dev/null || echo 0)
  prev_check="$(kv_get last_run)"; [[ "$prev_check" =~ ^[0-9]+$ ]] || prev_check=0
  for c in "$BOT" "$BOT_PG" "$TLS" "$EGRESS" "$MR_API" "$MR_PG"; do
    svc="${c#mirubro-}"
    info="$(cinspect "$c" '{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}|{{.RestartCount}}|{{.State.StartedAt}}|{{.State.OOMKilled}}')"
    status="${info%%|*}"
    if [ "${status:-inexistente}" != running ]; then
      if [ "$c" = "$BOT" ] && in_maintenance; then continue; fi
      emit critical "infra.down.$svc" "servicio $svc no está corriendo (${status:-inexistente})"
      continue
    fi
    IFS='|' read -r status health restarts started oom <<< "$info"
    [ "$health" != unhealthy ] || emit critical "infra.unhealthy.$svc" "servicio $svc unhealthy (healthcheck de Docker)"
    # Reinicios: cambio de StartedAt no explicado por un deploy desde la corrida anterior
    local prev_started; prev_started="$(kv_get "started.$c")"
    if [ -n "$prev_started" ] && [ "$prev_started" != "$started" ]; then
      # Todo arranque del bot (deploy incluido) reinicia su rastreador en memoria:
      # sus alertas de entrega previas nunca tendrán "cleared"; si siguen, las vuelve a loguear
      [ "$c" != "$BOT" ] || kv_del_prefix synclog.
      if [ -d "$HERE/.deploy.lock" ] || [ "$deployed_mtime" -ge "$prev_check" ] || [ "$MAINTENANCE" = manual ]; then
        log "$svc reiniciado por deploy/mantenimiento"
      else
        kv_set "restart.$c.$NOW" 1
      fi
    fi
    kv_set "started.$c" "$started"
    # Reinicios inesperados en la última hora (eventos: sin aviso de recuperación)
    local n; n=$(awk -F'\t' -v p="restart.$c." -v t=$(( NOW - 3600 )) 'index($1, p) == 1 { split($1, a, "."); if (a[length(a)] + 0 >= t) c++ } END { print c + 0 }' "$KV")
    kv_del_prefix_older "restart.$c." 3600
    if [ "$n" -ge 3 ]; then emit critical "event.restart_loop.$svc" "servicio $svc reinició $n veces en 1 h sin deploy"
    elif [ "$n" -ge 1 ]; then emit warning "event.restart.$svc" "servicio $svc reinició sin deploy ($n en 1 h; RestartCount=$restarts)"; fi
    [ "$oom" != true ] || emit critical "event.oom.$svc" "servicio $svc terminado por falta de memoria (OOMKilled)"
  done
}
kv_del_prefix_older() { # prefijo segundos: borra eventos restart.<c>.<epoch> viejos
  local tmp="$KV.tmp"
  awk -F'\t' -v p="$1" -v t=$(( NOW - $2 )) '!(index($1, p) == 1 && (n = split($1, a, ".")) && a[n] + 0 < t)' "$KV" > "$tmp"; mv "$tmp" "$KV"
}

BOT_ENABLED=unknown
check_bot_health() {
  running "$BOT" || return 0
  local out
  out="$(docker exec "$BOT" node -e "fetch('http://127.0.0.1:'+(process.env.PORT||3000)+'/health',{signal:AbortSignal.timeout(5000)}).then(r=>r.json().then(j=>{console.log(r.status+' '+(j.botEnabled===true))}),()=>console.log('error'))" 2>/dev/null)"
  case "$out" in
    '200 true') BOT_ENABLED=true ;;
    '200 false')
      BOT_ENABLED=false
      in_maintenance || emit commercial bot.global_attention_disabled "atención automática GLOBAL deshabilitada (BOT_ENABLED=false): servicio sano, no responde a pacientes" ;;
    *) in_maintenance || emit critical bot.health_unreachable "el bot no responde /health en 5 s (colgado o arrancando)" ;;
  esac
}

check_postgres() {
  local c
  for c in "$BOT_PG" "$MR_PG"; do
    running "$c" || continue
    docker exec "$c" sh -c 'pg_isready -q -h 127.0.0.1 -U "$POSTGRES_USER"' >/dev/null 2>&1 \
      || emit critical "pg.unready.${c#mirubro-}" "PostgreSQL ${c#mirubro-} no acepta conexiones"
  done
  running "$BOT_PG" || return 0
  local used max
  read -r used max < <(psql_bot "SELECT count(*), current_setting('max_connections') FROM pg_stat_activity;" | tr '|' ' ')
  if [[ "${used:-}" =~ ^[0-9]+$ ]] && [[ "${max:-}" =~ ^[0-9]+$ ]] && [ $(( used * 100 )) -ge $(( max * 85 )) ]; then
    emit warning pg.connections.recepcionista-postgres "PostgreSQL del bot con $used/$max conexiones"
  fi
}
psql_bot() { # sql → filas a|b|c (credenciales del propio contenedor, como backup.sh)
  docker exec -i "$BOT_PG" sh -c 'export PGPASSWORD="$POSTGRES_PASSWORD"; exec psql -X -q -A -t -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "$POSTGRES_USER" -d "$RECEPCIONISTA_DB_NAME" -c "$0"' "$1" 2>/dev/null
}

# Sondas SIN firma por los caminos privados: la respuesta esperada es el
# rechazo del propio stack (404 de Caddy). Cualquier código HTTP prueba DNS,
# red y TLS (validado contra la CA interna); un error de conexión, no.
check_private_links() {
  in_maintenance && return 0
  local out host up
  if running "$BOT"; then
    out="$(docker exec "$BOT" node -e "fetch('https://mirubro-api.mirubro.internal:8443/__monitor',{signal:AbortSignal.timeout(5000)}).then(r=>console.log(r.status),e=>console.log('error '+((e.cause&&e.cause.code)||e.name)))" 2>/dev/null)"
    [ "$out" = 404 ] || emit critical link.bot_to_internal_tls "bot → TLS interno de Mi Rubro falla ($(safe_token "$out"))"
    out="$(docker exec "$BOT" node -e "
      const net=require('net');let n=0,ok=0;
      for (const h of ['graph.facebook.com','api.openai.com']) {
        const s=net.connect({host:h,port:443,timeout:4000});
        s.on('connect',()=>{ok++;s.destroy()});s.on('error',()=>{});s.on('timeout',()=>s.destroy());
        s.on('close',()=>{if(++n===2)console.log(ok)});
      }" 2>/dev/null)"
    # Solo TCP hasta el egress (sin ClientHello nunca conecta a Meta/OpenAI)
    [ "$out" = 2 ] || emit critical link.bot_to_egress "bot → egress: $(safe_token "${out:-0}")/2 destinos alcanzables"
  fi
  if running "$TLS"; then
    host="$(cenv "$TLS" MIRUBRO_API_HOST_HEADER)"; up="$(cenv "$TLS" MIRUBRO_API_UPSTREAM)"
    if docker exec "$TLS" wget -q -T 5 -O - --header "Host: $host" --header 'X-Forwarded-Proto: https' \
        "http://${up:-api:8000}/api/v1/health/" 2>/dev/null | grep -q '"status":"ok"'; then :
    else emit critical link.internal_tls_to_mirubro "TLS interno → API de Mi Rubro no responde /api/v1/health/"; fi
  fi
  if running "$MR_API"; then
    out="$(docker exec "$MR_API" python -c "
import os,sys
if not os.environ.get('REQUESTS_CA_BUNDLE'): print('noca'); sys.exit()
import requests
try: print(requests.get('https://recepcionista.mirubro.internal:8443/__monitor',timeout=5).status_code)
except Exception as e: print('error '+type(e).__name__)" 2>/dev/null)"
    case "$out" in
      404) ;;
      noca) log "Mi Rubro sin mirubro-ca.override.yml: sentido Mi Rubro → bot no comprobado" ;;
      *) emit critical link.mirubro_to_bot "Mi Rubro → TLS interno del bot falla ($(safe_token "$out"))" ;;
    esac
  fi
}
safe_token() { printf '%s' "$1" | tr -cd 'A-Za-z0-9_ .-' | cut -c1-40; }

# Webhook: POST '{}' sin firma → 401 del guard del bot (sin log, sin efectos)
check_webhook() {
  in_maintenance && return 0
  command -v curl >/dev/null || { emit warning monitor.no_curl "sin curl en el host: webhook no comprobado"; return 0; }
  local code
  code="$(curl -s -o /dev/null -w '%{http_code}' -m 10 -A "$PROBE_UA" -H 'Content-Type: application/json' \
    --data '{}' "http://127.0.0.1:$WEBHOOK_PORT/webhooks/whatsapp" 2>/dev/null)"
  [ "$code" = 401 ] || emit critical webhook.loopback "webhook en 127.0.0.1:$WEBHOOK_PORT responde ${code:-sin respuesta} (esperado 401)"
  [ -n "$PUBLIC_HOST" ] || return 0
  code="$(curl -s -o /dev/null -w '%{http_code}' -m 10 -A "$PROBE_UA" -H 'Content-Type: application/json' \
    --resolve "$PUBLIC_HOST:443:127.0.0.1" --data '{}' "https://$PUBLIC_HOST/webhooks/whatsapp" 2>/dev/null)"
  [ "$code" = 401 ] || emit critical webhook.public "webhook por el nginx del host responde ${code:-sin respuesta} (esperado 401)"
}

cert_days() { # archivo → días hasta el vencimiento
  local end; end="$(openssl x509 -enddate -noout -in "$1" 2>/dev/null | cut -d= -f2)" || return 1
  [ -n "$end" ] || return 1
  echo $(( ( $(date -u -d "$end" +%s) - NOW ) / 86400 ))
}
cert_rule() { # clave días warn crit descripción
  local key="$1" days="$2"
  if [ "$days" -le "$4" ]; then emit critical "cert.$key" "certificado $5 vence en $days día(s)"
  elif [ "$days" -le "$3" ]; then emit warning "cert.$key" "certificado $5 vence en $days día(s)"; fi
}
check_certs() {
  command -v openssl >/dev/null || { emit warning monitor.no_openssl "sin openssl: certificados no comprobados"; return 0; }
  local k d f
  for k in ca recepcionista mirubro-api; do
    f="$HERE/tls/$k.crt"
    [ -f "$f" ] || { emit critical "cert.internal_$k" "falta tls/$k.crt"; continue; }
    d="$(cert_days "$f")" && cert_rule "internal_$k" "$d" 30 7 "interno $k"
  done
  # Destinatarios de backup: backup.sh rechaza < 30 días (los backups se detienen)
  if [ -f "$BACKUP_ENV" ]; then
    for k in BACKUP_RECIPIENT_CERT SECRETS_RECIPIENT_CERT; do
      f="$(env_get "$BACKUP_ENV" "$k")"; [ -n "$f" ] && [ -f "$f" ] || continue
      d="$(cert_days "$f")" && cert_rule "backup_$(echo "$k" | tr 'A-Z' 'a-z')" "$d" 45 30 "de backup $k"
    done
  fi
  if [ -n "$PUBLIC_HOST" ]; then
    d="$(echo | openssl s_client -connect 127.0.0.1:443 -servername "$PUBLIC_HOST" 2>/dev/null | openssl x509 -noout -enddate 2>/dev/null | cut -d= -f2)"
    if [ -n "$d" ]; then cert_rule public $(( ( $(date -u -d "$d" +%s) - NOW ) / 86400 )) 21 7 "público $PUBLIC_HOST"
    else emit critical cert.public_unreadable "no se pudo leer el certificado público de $PUBLIC_HOST en 127.0.0.1:443"; fi
  fi
}

check_resources() {
  local p pct c line name cpu mem nano limit
  for p in $DISK_PATHS; do
    [ -e "$p" ] || continue
    pct="$(df -P "$p" 2>/dev/null | awk 'NR == 2 { sub("%", "", $5); print $5 }')"
    [[ "$pct" =~ ^[0-9]+$ ]] || continue
    local name_p key; name_p="$(printf '%s' "$p" | tr -c 'a-z0-9' '_' | sed 's/^_*//; s/_*$//')"; key="disk.${name_p:-root}"
    if [ "$pct" -ge "$DISK_CRIT" ]; then emit critical "$key" "disco $p al $pct%"
    elif [ "$pct" -ge "$DISK_WARN" ]; then emit warning "$key" "disco $p al $pct%"; fi
  done
  if [ -r /proc/meminfo ]; then
    pct="$(awk '/^MemTotal:/ { t = $2 } /^MemAvailable:/ { a = $2 } END { if (t) print int(a * 100 / t) }' /proc/meminfo)"
    [[ "$pct" =~ ^[0-9]+$ ]] && [ "$pct" -lt 10 ] && emit warning host.memory_low "memoria disponible del host: $pct%"
  fi
  while IFS='|' read -r name cpu mem; do
    [ -n "$name" ] || continue
    cpu="${cpu%\%}"; cpu="${cpu%%.*}"; mem="${mem%\%}"; mem="${mem%%.*}"
    if [[ "$mem" =~ ^[0-9]+$ ]]; then
      if [ "$mem" -ge "$MEM_CRIT" ]; then emit critical "mem.${name#mirubro-}" "${name#mirubro-} usa $mem% de su límite de memoria"
      elif [ "$(streak "mem.$name" "$([ "$mem" -ge "$MEM_WARN" ] && echo 1 || echo 0)")" -ge 2 ]; then
        emit warning "mem.${name#mirubro-}" "${name#mirubro-} usa $mem% de su límite de memoria (sostenido)"; fi
    fi
    nano="$(cinspect "$name" '{{.HostConfig.NanoCpus}}')"
    if [[ "$cpu" =~ ^[0-9]+$ ]] && [[ "$nano" =~ ^[0-9]+$ ]] && [ "$nano" -gt 0 ]; then
      limit=$(( nano / 10000000 ))   # % de una CPU equivalente al límite (1.0 cpu = 100)
      if [ "$(streak "cpu.$name" "$([ $(( cpu * 100 )) -ge $(( limit * CPU_WARN )) ] && echo 1 || echo 0)")" -ge 3 ]; then
        emit warning "cpu.${name#mirubro-}" "${name#mirubro-} al $cpu% de CPU (límite $limit%) durante 3 comprobaciones"; fi
    fi
  done < <(docker stats --no-stream --format '{{.Name}}|{{.CPUPerc}}|{{.MemPerc}}' "$BOT" "$BOT_PG" "$TLS" "$EGRESS" 2>/dev/null)
}

# Access log del nginx del webhook (formato recepcionista_wa de 13C). Solo se
# cuentan códigos; desde el último offset leído (rotación: inodo o tamaño).
check_nginx_log() {
  [ -n "$NGINX_LOG" ] || return 0
  [ -r "$NGINX_LOG" ] || { emit warning monitor.nginx_log_unreadable "no se puede leer el access log del webhook"; return 0; }
  local inode size off counts c5 c429 c401 ext_last ext_age
  inode="$(stat -c %i "$NGINX_LOG")"; size="$(stat -c %s "$NGINX_LOG")"
  off="$(kv_get nginx.offset)"; [[ "$off" =~ ^[0-9]+$ ]] || off=$size
  [ "$(kv_get nginx.inode)" = "$inode" ] && [ "$off" -le "$size" ] || off=0
  [ $(( size - off )) -le 5242880 ] || off=$(( size - 5242880 ))
  counts="$(tail -c +$(( off + 1 )) "$NGINX_LOG" | head -c $(( size - off )) | awk -v pua="$PROBE_UA" -v eua="$EXTERNAL_UA" -v eip="$EXTERNAL_WATCHER_IP" '
    {
      n = split($0, q, "\""); ua = (n >= 5) ? q[n - 1] : ""; req = q[2]
      split(q[3], rest, " "); st = rest[1]
      if (index(ua, eua) == 1) {
        if (eip == "" || $1 == eip) { ext = 1; if (match(ua, /copy_age_h=[0-9]+/)) age = substr(ua, RSTART + 11, RLENGTH - 11) }
        next
      }
      if (index(ua, pua) == 1) next
      if (st ~ /^5/) c5++
      if (st == "429") c429++
      if (st == "401" && req ~ /^POST \/webhooks\/whatsapp/ && ua ~ /^facebookexternalua/) c401++
    }
    END { printf "%d %d %d %d %s\n", c5, c429, c401, ext, (age == "" ? "-" : age) }')"
  kv_set nginx.inode "$inode"; kv_set nginx.offset "$size"
  read -r c5 c429 c401 ext_last ext_age <<< "$counts"
  [ "$(streak http5xx "$([ "$c5" -ge "$HTTP5XX_MIN" ] && echo 1 || echo 0)")" -lt 2 ] \
    || emit critical http.5xx_sustained "webhook: $c5 respuestas 5xx en la última comprobación (sostenido)"
  [ "$(streak http429 "$([ "$c429" -ge "$HTTP429_MIN" ] && echo 1 || echo 0)")" -lt 2 ] \
    || emit warning http.429_sustained "webhook: $c429 respuestas 429 (rate limit) en la última comprobación (sostenido)"
  [ "$(streak meta401 "$([ "$c401" -ge "$META401_MIN" ] && echo 1 || echo 0)")" -lt 2 ] \
    || emit critical meta.signature_rejected "webhook: $c401 POST de Meta rechazados por firma (¿WHATSAPP_APP_SECRET distinto de la app?)"
  # Vigía externo: sus sondas pasan por acá y traen la antigüedad de su copia
  if [ "${ext_last:-0}" = 1 ]; then
    kv_set external.last_seen "$NOW"
    [ "$ext_age" = - ] || kv_set external.copy_age_h "$ext_age"
  fi
  local last; last="$(kv_get external.last_seen)"
  if [[ "$last" =~ ^[0-9]+$ ]]; then
    ext_age=$(( (NOW - last) / 60 ))
    [ "$ext_age" -lt "$EXTERNAL_SILENT_MIN" ] || emit warning external.watcher_silent "el vigía externo no sondea hace $ext_age min (¿equipo externo caído?)"
    local h; h="$(kv_get external.copy_age_h)"
    if [[ "$h" =~ ^[0-9]+$ ]]; then
      if [ "$h" -ge "$EXTERNAL_CRIT_H" ]; then emit critical backup.external_stale "última copia externa válida hace $h h (informada por el vigía externo)"
      elif [ "$h" -ge "$EXTERNAL_WARN_H" ]; then emit warning backup.external_stale "última copia externa válida hace $h h (informada por el vigía externo)"; fi
    fi
  else
    log "vigía externo todavía no visto en el access log"
  fi
}

# Logs del bot y de Mi Rubro desde la corrida anterior: solo se CUENTAN
# patrones fijos (el texto nunca sale del servidor).
# Alerta por log que se sostiene OPENAI_HOLD_MIN tras la última falla
sticky_log_alert() {
  local key="$1" count="$2" text="$3" last
  if [ "$count" -gt 0 ]; then kv_set "hold.$key" "$NOW"; kv_set "holdn.$key" "$count"; fi
  last="$(kv_get "hold.$key")"; [[ "$last" =~ ^[0-9]+$ ]] || return 0
  if [ $(( NOW - last )) -lt $(( OPENAI_HOLD_MIN * 60 )) ]; then
    emit critical "$key" "$text: $(kv_get "holdn.$key") falla(s) en la última comprobación con fallas, hace $(( (NOW - last) / 60 )) min"
  else
    kv_set "hold.$key" ""; kv_set "holdn.$key" ""
  fi
}

check_logs() {
  local since; since="$(kv_get last_run)"; [[ "$since" =~ ^[0-9]+$ ]] || since=$(( NOW - 300 ))
  local counts
  if docker container inspect "$BOT" >/dev/null 2>&1; then
    counts="$(docker logs --since "$since" "$BOT" 2>&1 | awk '
      /OpenAI request failed/ { if (/reason=insufficient_quota/) quota++; else if (/reason=(invalid_api_key|permission_denied)/) auth++; else oai++ }
      /MIRUBRO INBOUND REJECTED/ && !/reason=replayed_request_id/ { inbound++ }
      /WHATSAPP CHANNEL REFUSED/ { refused++ }
      /WHATSAPP CHANNEL UNRESOLVED/ { unresolved++ }
      /PATIENT MESSAGE FAILED/ { patient++ }
      /LEAD NOTIFICATION (PERMANENT FAILURE|GAVE UP)/ { team++ }
      /WAMID NOT SAVED/ { wamid++ }
      /RECOVERY( SWEEP)? failed/ { recovery++ }
      /SHUTDOWN failed/ { shutdown++ }
      # Solo las claves del MirubroHealthMonitor (terminan en duración: pending_1h, circuit_open_30m…).
      # Las ALERT por fila/canal del dispatcher no tienen "cleared": las cubren los agregados de la base
      /MIRUBRO SYNC ALERT [a-z0-9_]+_[0-9]+[mh] / { if (match($0, /MIRUBRO SYNC ALERT [a-z0-9_]+_[0-9]+[mh] /)) print "alert " substr($0, RSTART + 19, RLENGTH - 20) }
      /MiRubro sync warning [a-z0-9_]+_[0-9]+[mh] / { if (match($0, /MiRubro sync warning [a-z0-9_]+_[0-9]+[mh] /)) print "warn " substr($0, RSTART + 21, RLENGTH - 22) }
      /MiRubro sync [a-z0-9_]+_[0-9]+[mh] cleared/ { if (match($0, /MiRubro sync [a-z0-9_]+_[0-9]+[mh] cleared/)) print "clear " substr($0, RSTART + 13, RLENGTH - 21) }
      END { printf "counts %d %d %d %d %d %d %d %d %d %d %d\n", quota, auth, oai, inbound, refused, unresolved, patient, team, wamid, recovery, shutdown }')"
    local quota auth oai inbound refused unresolved patient team wamid recovery shutdown kind key
    while read -r kind key rest; do
      case "$kind" in
        alert) kv_set "synclog.$key" alert ;;
        warn) [ "$(kv_get "synclog.$key")" = alert ] || kv_set "synclog.$key" warn ;;
        clear) kv_del_prefix "synclog.$key" ;;
        counts) read -r quota auth oai inbound refused unresolved patient team wamid recovery shutdown <<< "$key $rest" ;;
      esac
    done <<< "$counts"
    # Alertas de entrega a Mi Rubro del propio bot (Contract V1 §20): activas hasta su "cleared"
    while IFS=$'\t' read -r key kind; do
      key="${key#synclog.}"
      [[ "$key" =~ ^[a-z0-9_]+$ ]] || continue
      if [ "$kind" = alert ]; then emit critical "sync.$key" "entrega del bot a Mi Rubro: alerta $key (MiRubroSyncHealth del bot)"
      else emit warning "sync.$key" "entrega del bot a Mi Rubro: advertencia $key (MiRubroSyncHealth del bot)"; fi
    done < <(awk -F'\t' 'index($1, "synclog.") == 1' "$KV")
    # Sin crédito / credencial rechazada no se "curan" solos: sin tráfico no hay líneas nuevas,
    # así que la alerta se sostiene OPENAI_HOLD_MIN desde la última falla vista
    sticky_log_alert openai.insufficient_quota "${quota:-0}" "OpenAI sin crédito (insufficient_quota); el bot deriva todo al equipo"
    sticky_log_alert openai.auth "${auth:-0}" "OpenAI rechaza la credencial (invalid_api_key/permission_denied)"
    [ "$(streak openai_fail "$([ "${oai:-0}" -ge 5 ] && echo 1 || echo 0)")" -lt 2 ] \
      || emit warning openai.failures "OpenAI: $oai falla(s) transitorias por comprobación (sostenido)"
    [ "${inbound:-0}" -lt 3 ] || emit critical hmac.mirubro_to_bot "el bot rechazó $inbound petición(es) de Mi Rubro por autenticación HMAC"
    [ "${refused:-0}" -eq 0 ] || emit warning whatsapp.channel_refused "webhooks de $refused número(s) con credencial denegada (ver comercios en Platform Admin)"
    [ "${unresolved:-0}" -lt 3 ] || emit critical whatsapp.channel_unresolved "$unresolved webhook(s) sin poder resolver el canal con Mi Rubro (Meta reintenta)"
    [ "${patient:-0}" -lt 3 ] || emit warning whatsapp.patient_delivery_failed "$patient respuesta(s) a pacientes rechazadas por Meta"
    [ "${team:-0}" -eq 0 ] || emit warning whatsapp.team_notification_failed "$team aviso(s) al equipo abandonados"
    [ "${wamid:-0}" -eq 0 ] || emit warning bot.wamid_not_saved "$wamid envío(s) sin wamid guardado"
    [ "${recovery:-0}" -eq 0 ] || emit warning bot.recovery_failed "$recovery falla(s) de la recuperación de pendientes"
    [ "${shutdown:-0}" -eq 0 ] || emit warning event.shutdown_failed "cierre ordenado del bot falló $shutdown vez/veces"
  fi
  if docker container inspect "$MR_API" >/dev/null 2>&1; then
    local mr; mr="$(docker logs --since "$since" "$MR_API" 2>&1 | grep -c 'agent_auth_failed' || true)"
    [ "${mr:-0}" -lt 3 ] || emit critical hmac.bot_to_mirubro "Mi Rubro rechazó $mr petición(es) del agente por autenticación HMAC"
  fi
}

# Base del bot: solo agregados (conteos y antigüedades), nunca filas
check_bot_db() {
  running "$BOT_PG" || return 0
  local row
  row="$(psql_bot "
    SELECT
      (SELECT count(*) FROM \"Message\" m JOIN \"Conversation\" c ON c.id = m.\"conversationId\"
        WHERE m.role = 'user' AND m.\"handledAt\" IS NULL
          AND (c.\"botPausedAt\" IS NULL OR c.\"botResumedAt\" >= c.\"botPausedAt\")),
      coalesce((SELECT extract(epoch FROM now() - min(m.\"timestamp\"))::int FROM \"Message\" m JOIN \"Conversation\" c ON c.id = m.\"conversationId\"
        WHERE m.role = 'user' AND m.\"handledAt\" IS NULL
          AND (c.\"botPausedAt\" IS NULL OR c.\"botResumedAt\" >= c.\"botPausedAt\")), -1),
      (SELECT count(*) FROM \"IntegrationOutbox\" WHERE \"deadAt\" > now() - interval '24 hours'),
      (SELECT count(*) FROM \"IntegrationChannelState\" WHERE state = 'auth_paused'),
      (SELECT count(*) FROM \"IntegrationChannelState\" WHERE state = 'channel_parked'),
      (SELECT count(*) FROM \"HumanMessageDelivery\" WHERE \"acceptedAt\" IS NULL AND \"deadAt\" IS NULL),
      coalesce((SELECT extract(epoch FROM now() - min(\"createdAt\"))::int FROM \"HumanMessageDelivery\" WHERE \"acceptedAt\" IS NULL AND \"deadAt\" IS NULL), -1),
      (SELECT count(*) FROM \"HumanMessageDelivery\" WHERE \"deadAt\" > now() - interval '24 hours' AND \"deadReason\" IN ('meta_rejected', 'time_expired')),
      (SELECT count(*) FROM \"HumanMessageDelivery\" WHERE \"deadAt\" > now() - interval '24 hours' AND \"deadReason\" = 'outside_service_window'),
      coalesce((SELECT extract(epoch FROM now() - min(\"createdAt\"))::int FROM \"AIExecutionTelemetry\" WHERE state = 'ready'), -1),
      (SELECT count(*) FROM \"AIExecutionTelemetry\" WHERE \"deadAt\" > now() - interval '24 hours');")" \
    || { emit warning monitor.bot_db_unreadable "no se pudo leer los agregados de la base del bot"; return 0; }
  local pend pend_age dead paused parked hpend hpend_age hdead hwindow tel_age tel_dead
  IFS='|' read -r pend pend_age dead paused parked hpend hpend_age hdead hwindow tel_age tel_dead <<< "$row"
  [[ "${pend:-}" =~ ^[0-9]+$ ]] || { emit warning monitor.bot_db_unreadable "agregados de la base del bot ilegibles"; return 0; }
  # Pendientes de pacientes sin pausa humana: solo con atención automática global activa
  if [ "$BOT_ENABLED" = true ] && ! in_maintenance && [ "$pend_age" -ge 0 ]; then
    if [ "$pend_age" -ge $(( PENDING_CRIT_MIN * 60 )) ]; then emit critical bot.pending_messages "$pend mensaje(s) de pacientes sin procesar; el más viejo hace $(( pend_age / 60 )) min"
    elif [ "$pend_age" -ge $(( PENDING_WARN_MIN * 60 )) ]; then emit warning bot.pending_messages "$pend mensaje(s) de pacientes sin procesar; el más viejo hace $(( pend_age / 60 )) min"; fi
  fi
  local sync; sync="$(cenv "$BOT" MIRUBRO_SYNC_ENABLED)"
  if [ "$sync" = true ]; then
    [ "$dead" -eq 0 ] || emit critical sync.dead_letter "outbox hacia Mi Rubro: $dead fila(s) con reintentos agotados en 24 h"
    [ "$paused" -eq 0 ] || emit critical sync.auth_paused "outbox hacia Mi Rubro pausado por 401 en $paused canal(es) (credencial HMAC / reloj / instancia)"
    [ "$parked" -eq 0 ] || emit commercial sync.channel_parked "outbox hacia Mi Rubro estacionado por 403 en $parked canal(es) (canal desactivado o comercio inactivo)"
  fi
  if [ "$(cenv "$BOT" MIRUBRO_HUMAN_MESSAGES_ENABLED)" = true ] && ! in_maintenance && [ "$hpend_age" -ge 0 ]; then
    if [ "$hpend_age" -ge 1800 ]; then emit critical human.delivery_pending "$hpend mensaje(s) del equipo sin entregar a Meta; el más viejo hace $(( hpend_age / 60 )) min"
    elif [ "$hpend_age" -ge 600 ]; then emit warning human.delivery_pending "$hpend mensaje(s) del equipo sin entregar a Meta; el más viejo hace $(( hpend_age / 60 )) min"; fi
  fi
  [ "$hdead" -eq 0 ] || emit critical human.delivery_dead "$hdead mensaje(s) del equipo abandonados en 24 h (rechazo de Meta o reintentos agotados)"
  [ "$hwindow" -eq 0 ] || emit commercial human.outside_service_window "$hwindow mensaje(s) del equipo fuera de la ventana de 24 h de WhatsApp (regla de Meta)"
  if [ "$(cenv "$BOT" MIRUBRO_AI_TELEMETRY_ENABLED)" = true ]; then
    [ "$tel_age" -lt 3600 ] || emit warning telemetry.backlog "telemetría IA sin entregar a Mi Rubro hace $(( tel_age / 60 )) min"
    [ "$tel_dead" -eq 0 ] || emit warning telemetry.dead "$tel_dead evento(s) de telemetría IA descartados en 24 h"
  fi
}

# Estado funcional desde Platform Admin (Mi Rubro): cada MONITOR_FUNCTIONAL_EVERY_MIN.
# Entre evaluaciones se reutiliza la última lista (no "se recupera" sola).
check_mirubro_functional() {
  local last cache="$STATE_DIR/functional.tsv" out rc
  last="$(kv_get functional.last)"; [[ "$last" =~ ^[0-9]+$ ]] || last=0
  if [ $(( NOW - last )) -ge $(( FUNCTIONAL_EVERY * 60 - 30 )) ]; then
    if running "$MR_API"; then
      out="$(docker exec "$MR_API" timeout 120 python manage.py receptionist_monitor 2>/dev/null)"; rc=$?
    else rc=1; fi
    if [ "$rc" = 0 ]; then
      printf '%s\n' "$out" | awk -F'\t' 'NF == 3 && $1 ~ /^(critical|warning|commercial)$/' > "$cache"
      kv_set functional.last "$NOW"; kv_set streak.functional_fail 0
    else
      [ "$(streak functional_fail 1)" -lt 2 ] || emit warning monitor.functional_unavailable "no se pudo evaluar el estado funcional en Mi Rubro (receptionist_monitor)"
    fi
  fi
  [ -f "$cache" ] || return 0
  local sev key msg
  while IFS=$'\t' read -r sev key msg; do emit "$sev" "mr.$key" "$msg"; done < "$cache"
}

# ── backups locales (13E.1) ─────────────────────────────────────────────────
SET_RE='^[0-9]{8}T[0-9]{6}Z-[a-z0-9][a-z0-9-]{0,62}$'
set_epoch() { local id="${1%%Z-*}"; date -u -d "$(echo "$id" | sed -E 's/^(....)(..)(..)T(..)(..)(..)$/\1-\2-\3 \4:\5:\6/')" +%s 2>/dev/null || echo 0; }
newest_set() { # dir → nombre del set completo más nuevo
  local d best=""
  for d in "$1"/*/; do
    d="${d%/}"; [ -d "$d" ] && [ ! -L "$d" ] || continue
    [[ "$(basename "$d")" =~ $SET_RE ]] && [ -f "$d/manifest.txt" ] && [ "$(env_get "$d/manifest.txt" complete)" = yes ] || continue
    [[ "$(basename "$d")" > "$best" ]] && best="$(basename "$d")"
  done
  echo "$best"
}
check_backups() {
  [ -f "$BACKUP_ENV" ] || { emit critical backup.not_configured "sin backup.env: no hay backups programados"; return 0; }
  local dir newest age st; dir="$(env_get "$BACKUP_ENV" BACKUP_DIR)"
  [ -d "$dir" ] || { emit critical backup.local_missing "no existe BACKUP_DIR"; return 0; }
  newest="$(newest_set "$dir")"
  if [ -z "$newest" ]; then emit critical backup.local_stale "no hay ningún set de backup completo"
  else
    age=$(( (NOW - $(set_epoch "$newest")) / 3600 ))
    if [ "$age" -ge "$BACKUP_CRIT_H" ]; then emit critical backup.local_stale "último backup local completo hace $age h"
    elif [ "$age" -ge "$BACKUP_WARN_H" ]; then emit warning backup.local_stale "último backup local completo hace $age h"; fi
    # Integridad del más nuevo: firma + checksums (sin clave privada), al aparecer
    # cada set y de nuevo cada 24 h (detecta corrupción posterior en disco)
    local vat; vat="$(kv_get backup.verified_at)"; [[ "$vat" =~ ^[0-9]+$ ]] || vat=0
    if [ "$(kv_get backup.verified)" != "$newest" ] || [ $(( NOW - vat )) -ge 86400 ]; then
      if bash "$HERE/backup.sh" verify "$dir/$newest" >/dev/null 2>&1; then kv_set backup.verified "$newest"; kv_set backup.invalid ""
      else kv_set backup.verified ""; kv_set backup.invalid "$newest"; fi
      kv_set backup.verified_at "$NOW"
    fi
    [ "$(kv_get backup.invalid)" != "$newest" ] || emit critical backup.local_invalid "el set de backup más nuevo NO verifica (firma/checksums)"
  fi
  st="$dir/.scheduled-status"
  if [ -f "$st" ]; then
    case "$(env_get "$st" result)" in
      failed) emit critical backup.scheduled_failed "último backup programado FALLÓ ($(env_get "$st" reason | tr -cd 'a-z0-9_-'))" ;;
      skipped) log "último backup programado omitido: $(env_get "$st" reason | tr -cd 'a-z0-9_-')" ;;
    esac
  fi
  [ -z "$(find "$dir" -mindepth 1 -maxdepth 1 -type d -name '.partial-*' -mmin +120 2>/dev/null)" ] \
    || emit warning backup.partial_leftover "hay backups interrumpidos (.partial-*) de más de 2 h"
}

collect_server() {
  detect_maintenance
  check_containers
  check_bot_health
  check_postgres
  check_private_links
  check_webhook
  check_certs
  check_resources
  check_nginx_log
  check_logs
  check_bot_db
  check_mirubro_functional
  check_backups
}

# ── externo (corre en el equipo independiente) ──────────────────────────────
collect_external() {
  local health_url webhook_url dir newest age code host st
  health_url="$(cfg EXTERNAL_MIRUBRO_HEALTH_URL)"; webhook_url="$(cfg EXTERNAL_WEBHOOK_URL)"; dir="$(cfg EXTERNAL_BACKUP_DIR)"
  command -v curl >/dev/null || die "falta curl"
  age=-
  if [ -n "$dir" ]; then
    newest="$(newest_set "$dir")"
    if [ -z "$newest" ]; then emit critical backup.external_stale "no hay ninguna copia externa válida"
    else
      age=$(( (NOW - $(set_epoch "$newest")) / 3600 ))
      if [ "$age" -ge "$EXTERNAL_CRIT_H" ]; then emit critical backup.external_stale "última copia externa válida hace $age h"
      elif [ "$age" -ge "$EXTERNAL_WARN_H" ]; then emit warning backup.external_stale "última copia externa válida hace $age h"; fi
    fi
    st="$dir/.pull-status"
    [ ! -f "$st" ] || [ "$(env_get "$st" result)" = ok ] || emit warning backup.pull_problems "el último pull terminó con problemas ($(env_get "$st" problems | tr -cd '0-9') problema(s))"
  fi
  if [ -n "$health_url" ]; then
    code="$(curl -s -o /dev/null -w '%{http_code}' -m 15 "$health_url" 2>/dev/null)"
    [ "$(streak ext_mr "$([ "$code" = 200 ] && echo 0 || echo 1)")" -lt 2 ] \
      || emit critical external.mirubro_unreachable "Mi Rubro no responde su health público (${code:-sin respuesta}) desde el exterior"
  fi
  if [ -n "$webhook_url" ]; then
    # Sin firma → 401 del bot. 503 = bot caído detrás del nginx; sin respuesta = servidor
    code="$(curl -s -o /dev/null -w '%{http_code}' -m 15 -A "$EXTERNAL_UA copy_age_h=$age" -H 'Content-Type: application/json' --data '{}' "$webhook_url" 2>/dev/null)"
    case "$code" in
      401) streak ext_wh 0 >/dev/null ;;
      000|'') [ "$(streak ext_wh 1)" -lt 2 ] || emit critical external.server_unreachable "el servidor no responde por HTTPS desde el exterior (webhook)" ;;
      *) [ "$(streak ext_wh 1)" -lt 2 ] || emit critical external.webhook_unavailable "webhook público responde $code (esperado 401): bot o proxy caído" ;;
    esac
    host="$(echo "$webhook_url" | sed -E 's#^https://([^/:]+).*#\1#')"
    local end; end="$(echo | openssl s_client -connect "$host:443" -servername "$host" 2>/dev/null | openssl x509 -noout -enddate 2>/dev/null | cut -d= -f2)"
    [ -z "$end" ] || cert_rule public $(( ( $(date -u -d "$end" +%s) - NOW ) / 86400 )) 21 7 "público del webhook"
  fi
}

# ── estado de alertas, deduplicación y recuperación ─────────────────────────
# alerts.tsv: clave gravedad primera_vez última_notificación gravedad_notificada racha ausencias mensaje
EVENTS=()
evaluate_alerts() {
  local tmp="$ALERTS.new" f sev key msg line
  declare -A cur=()
  for f in "${FINDINGS[@]+"${FINDINGS[@]}"}"; do
    IFS=$'\t' read -r sev key msg <<< "$f"
    # Una clave, una gravedad: la peor de la corrida
    if [ -n "${cur[$key]:-}" ] && [ "${cur[$key]%%$'\t'*}" = critical ]; then continue; fi
    cur[$key]="$sev"$'\t'"$msg"
  done
  : > "$tmp"
  declare -A seen=()
  while IFS=$'\t' read -r key sev first last nsev streak misses msg; do
    [ -n "$key" ] || continue
    seen[$key]=1
    if [ -n "${cur[$key]:-}" ]; then
      IFS=$'\t' read -r sev msg <<< "${cur[$key]}"
      decide "$key" "$sev" "$first" "$last" "$nsev" "$msg" >> "$tmp"
    else
      misses=$(( misses + 1 ))
      if [ "$misses" -ge "$RECOVERY_RUNS" ]; then
        # Recuperado: aviso solo si se había notificado (los event.* no se "recuperan")
        if [ "$last" != 0 ] && [[ "$key" != event.* ]]; then
          EVENTS+=("recovered"$'\t'"$nsev"$'\t'"$key"$'\t'"normalizado: $msg")
          printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$key" "$sev" "$first" "$last" "$nsev" "$streak" "$misses" "$msg" >> "$tmp.recovering"
        fi
      else
        printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$key" "$sev" "$first" "$last" "$nsev" "$streak" "$misses" "$msg" >> "$tmp"
      fi
    fi
  done < "$ALERTS"
  for key in "${!cur[@]}"; do
    [ -z "${seen[$key]:-}" ] || continue
    IFS=$'\t' read -r sev msg <<< "${cur[$key]}"
    decide "$key" "$sev" "$NOW" 0 - "$msg" >> "$tmp"
  done
}
# Sin $(...): EVENTS debe crecer en ESTE shell (la línea va a stdout redirigido)
decide() { # clave gravedad primera última gravedad_notificada mensaje → línea (y EVENTS)
  local key="$1" sev="$2" first="$3" last="$4" nsev="$5" msg="$6" state="" repeat
  if [ "$last" = 0 ]; then state=new
  elif [ "$nsev" != critical ] && [ "$sev" = critical ]; then state=escalated
  else
    case "$sev" in critical) repeat=$REPEAT_CRITICAL ;; warning) repeat=$REPEAT_WARNING ;; *) repeat=0 ;; esac
    [ "$repeat" = 0 ] || [ $(( NOW - last )) -lt $(( repeat * 60 )) ] || state=ongoing
  fi
  [ -z "$state" ] || EVENTS+=("$state"$'\t'"$sev"$'\t'"$key"$'\t'"$msg")
  # última/gravedad notificada se confirman tras un envío aceptado (commit_alerts)
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$key" "$sev" "$first" "$last" "$nsev" "${state:-held}" 0 "$msg"
}
commit_alerts() { # enviado(0/1)
  local tmp="$ALERTS.new"
  if [ "$1" = 1 ]; then
    awk -F'\t' -v OFS='\t' -v now="$NOW" '$6 ~ /^(new|escalated|ongoing)$/ { $4 = now; $5 = $2 } { $6 = 0; print }' "$tmp" > "$ALERTS"
    rm -f "$tmp.recovering"
  else
    # Sin envío: los nuevos quedan sin notificar (se reintentan) y los recuperados se conservan
    awk -F'\t' -v OFS='\t' '{ $6 = 0; print }' "$tmp" > "$ALERTS"
    [ ! -f "$tmp.recovering" ] || { cat "$tmp.recovering" >> "$ALERTS"; rm -f "$tmp.recovering"; }
  fi
  rm -f "$tmp"
}

notify() { # stdin: eventos TSV → 0 si alguien los aceptó
  local payload c; payload="$(cat)"
  for c in $MR_ALERT_CONTAINERS; do
    running "$c" || continue
    if printf '%s\n' "$payload" | docker exec -i "$c" timeout 60 python manage.py receptionist_ops_alert --host-label "$HOST_LABEL" >/dev/null 2>&1; then
      log "alerta enviada por el email de operaciones de Mi Rubro ($c)"; return 0
    fi
  done
  if [ -n "$FALLBACK_CMD" ]; then
    if printf '%s\n' "$payload" | bash -c "$FALLBACK_CMD" >/dev/null 2>&1; then log "alerta enviada por MONITOR_FALLBACK_ALERT_COMMAND"; return 0; fi
  fi
  log "ERROR: ninguna vía de notificación aceptó la alerta (se reintenta en la próxima corrida)"
  return 1
}
notify_external() {
  local cmd; cmd="$(cfg EXTERNAL_ALERT_COMMAND)"
  [ -n "$cmd" ] || { log "sin EXTERNAL_ALERT_COMMAND: solo registro local"; return 1; }
  bash -c "$cmd"
}

record() { # línea al log propio + syslog (si hay)
  printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >> "$MLOG"
  command -v logger >/dev/null && logger -t mirubro-recepcionista-monitor -- "$*" 2>/dev/null || true
}

run_cycle() { # modo: server|external
  local mode="$1" f sent=0 e
  if [ "$mode" = external ]; then collect_external; else collect_server; fi
  evaluate_alerts
  for f in "${FINDINGS[@]+"${FINDINGS[@]}"}"; do record "finding $f"; done
  if [ ${#EVENTS[@]} -gt 0 ]; then
    for e in "${EVENTS[@]}"; do record "event $e"; done
    if [ "$mode" = external ]; then printf '%s\n' "${EVENTS[@]}" | notify_external && sent=1
    else printf '%s\n' "${EVENTS[@]}" | notify && sent=1; fi
  fi
  commit_alerts "$sent"
  kv_set last_run "$NOW"
  # Rotación simple del log propio
  [ "$(stat -c %s "$MLOG" 2>/dev/null || echo 0)" -lt 5242880 ] || mv -f "$MLOG" "$MLOG.1"
  log "$(printf '%s\n' "${FINDINGS[@]+"${FINDINGS[@]}"}" | grep -c . || true) hallazgo(s), ${#EVENTS[@]} evento(s) $([ ${#EVENTS[@]} = 0 ] && echo '' || { [ $sent = 1 ] && echo notificados || echo 'SIN notificar'; })"
  [ ${#EVENTS[@]} = 0 ] || [ $sent = 1 ]
}

cmd_check() {
  local mode="${1:-server}"
  if [ "$mode" = external ]; then collect_external; else collect_server; fi
  printf '%s\n' "${FINDINGS[@]+"${FINDINGS[@]}"}"
  [ -n "$(printf '%s\n' "${FINDINGS[@]+"${FINDINGS[@]}"}" | grep '^critical' || true)" ] && return 1 || return 0
}

cmd_status() {
  awk -F'\t' '{ printf "%-10s %-48s desde %s  notificada %s  %s\n", $2, $1, strftime("%Y-%m-%dT%H:%MZ", $3, 1), ($4 == 0 ? "no" : strftime("%Y-%m-%dT%H:%MZ", $4, 1)), $8 }' "$ALERTS" 2>/dev/null \
    || cat "$ALERTS"
  local m; m="$(kv_get maintenance.until)"
  [[ "$m" =~ ^[0-9]+$ ]] && [ "$m" -gt "$NOW" ] && log "mantenimiento manual hasta $(date -u -d "@$m" +%Y-%m-%dT%H:%MZ)" || true
}

cmd_maintenance() {
  case "${1:-}" in
    off) kv_set maintenance.until ""; log "mantenimiento manual terminado" ;;
    ''|*[!0-9]*) die "uso: maintenance <minutos (≤ 240)>|off" ;;
    *) [ "$1" -le 240 ] || die "máximo 240 minutos"; kv_set maintenance.until $(( NOW + $1 * 60 )); log "disponibilidad silenciada $1 min" ;;
  esac
}

main() {
  load_config
  # Una corrida a la vez sobre el mismo estado. El lock vive en STATE_DIR (no en
  # /tmp: con PrivateTmp o contenedores, /tmp no es compartido y no excluye)
  case "${1:-}" in
    run|external|maintenance|test-alert)
      if [ "${MONITOR_NO_LOCK:-}" != 1 ]; then
        command -v flock >/dev/null || die "falta flock (util-linux)"
        exec 9>"$STATE_DIR/.lock"
        flock -n 9 || { log "otra corrida en curso"; exit 0; }
      fi ;;
  esac
  case "${1:-}" in
    run) run_cycle server ;;
    external) run_cycle external ;;
    check) shift; cmd_check "${1:-server}" ;;
    status) cmd_status ;;
    maintenance) shift; cmd_maintenance "${1:-}" ;;
    test-alert) printf 'new\twarning\tmonitor.test\tprueba de la cadena de notificación del monitor\n' | notify ;;
    *) echo "uso: monitor.sh run | check [external] | status | maintenance <min>|off | test-alert | external" >&2; exit 2 ;;
  esac
}

main "$@"
