# PROD-13F — Monitoreo, alertas operativas y backups programados del recepcionista

Estado: validado en infraestructura descartable (2026-12-05). **No instalado en
producción** (ni timers, ni backups programados). Base: PROD-13E.1 (Mi Rubro
`2a20a4f`, bot `c807b26`, imagen `agenterecep:1014d61f604b`).

Objetivo: supervisar el recepcionista en producción —infraestructura,
integraciones, credenciales, procesamiento y backups— con un mecanismo liviano,
centralizado y sin costo adicional: **sin servicios contratados, sin
Prometheus/Grafana/Loki, sin tablas ni paneles nuevos**.

---

## 1. Auditoría de lo existente y qué se reutilizó

| Existente | Uso en 13F |
|---|---|
| Healthchecks de Docker (bot, PostgreSQL, Caddy interno, egress) y `/health` del bot (`botEnabled`) | Estado de contenedores; `botEnabled=false` → estado **comercial**, no incidente |
| `/api/v1/health/` de Mi Rubro | Sonda del enlace privado Caddy → Mi Rubro y del vigía externo |
| Guard de firma del webhook (13C) y `recepcionista_wa` access log de nginx | Sonda sin firma (espera 401) y conteo de 5xx / 429 / 401 de Meta |
| Platform Admin › conexiones WhatsApp (`admin_whatsapp_connections`, motivos `channel_attention`) | Credenciales vencidas/revocadas/inválidas/por vencer, rechazos de Meta, rechazos del agente |
| ReceptionistConfig + auditoría `RECEPTIONIST_CONFIG_UPDATED` (`automatic_attention`) | Atención automática deshabilitada: intencional (comercial) vs `paused_by_draft` (advertencia) |
| Consumo IA (`ai_usage_summary`, `summary_at`) | Cupo agotado / suscripción suspendida / sin contrato → comercial; medición no disponible → crítico |
| `AgentAIExecution` (telemetría 02E4A) | Fallas de OpenAI por autenticación / rate limit / proveedor (ventana 30 min) |
| `MirubroHealthMonitor` del bot (`MIRUBRO SYNC ALERT …` / `… cleared`) | Alertas de entrega a Mi Rubro tal como las decide el bot (sin reimplementar umbrales) |
| Tablas del bot: `IntegrationOutbox`, `IntegrationChannelState`, `HumanMessageDelivery`, `AIExecutionTelemetry`, `Message` | Solo agregados (conteos y antigüedades) |
| Email interno de Platform Admin: categoría `operations` (`OPERATIONS_EMAIL`), plantilla `admin_generic`, `EmailDelivery` auditado | **Único canal de alertas** |
| `backup.sh` (13E/13E.1): data, verify, prune, pull, restore-state, firma | Backups programados y su supervisión |
| `deploy.sh` (lock `.deploy.lock`, `.deployed`) | Modo mantenimiento y exclusión mutua backup/deploy |
| Ensayo mensual de restauración (13E §7.1) | Ensayo periódico (sin procedimiento nuevo) |

**Duplicaciones evitadas**: no hay segundo panel admin (el email remite a
Platform Admin para el detalle), ni tabla de alertas en la base (el estado
vive en un TSV en el host), ni reimplementación de reglas de credenciales,
consumo o sincronización (se leen de Mi Rubro y del bot), ni otro sistema de
notificaciones (se usa el email de operaciones existente).

## 2. Arquitectura

```
 servidor (systemd timers)                                 equipo externo (systemd timers)
 ┌────────────────────────────────────────────────┐        ┌──────────────────────────────────┐
 │ monitor.sh run  (cada 5 min)                   │        │ backup.sh pull   (diario 07:05)  │
 │  ├ docker inspect / /health / pg_isready       │        │ monitor.sh external (cada 5 min) │
 │  ├ sondas sin firma: webhook 401, Caddy, egress│◄───────┤  ├ POST webhook sin firma → 401  │
 │  ├ certificados (openssl)                      │ HTTPS  │  │   UA lleva copy_age_h=N       │
 │  ├ access log nginx (cursor por bytes)         │        │  ├ health público de Mi Rubro    │
 │  ├ docker logs --since (bot, Mi Rubro)         │        │  ├ edad de la copia externa      │
 │  ├ agregados SQL de la base del bot            │        │  └ certificado público           │
 │  ├ manage.py receptionist_monitor (cada 15 min)│        │  → EXTERNAL_ALERT_COMMAND        │
 │  ├ BACKUP_DIR: edad, verify, .scheduled-status │        └──────────────────────────────────┘
 │  └ máquina de estados (alerts.tsv)             │
 │      → manage.py receptionist_ops_alert        │
 │        → OPERATIONS_EMAIL (EmailDelivery)      │
 │ backup.sh scheduled (00/06/12/18:17 UTC)       │
 └────────────────────────────────────────────────┘
```

Componentes nuevos (indispensables):

| Componente | Por qué no alcanzaba lo existente |
|---|---|
| `infra/recepcionista/monitor.sh` (+ `monitor.env.example`) | No había ningún proceso que observe periódicamente ni que decida alertar/recuperar/deduplicar. Bash en el estilo de `deploy.sh`/`backup.sh`, sin dependencias nuevas |
| `apps/leads/services/receptionist_monitoring.py` + comando `receptionist_monitor` | Traduce las reglas **existentes** de Platform Admin a hallazgos (código, conteo, id numérico de comercio). Solo lectura |
| Comando `receptionist_ops_alert` | Puerta hacia el email de operaciones existente, con filtro de privacidad y envío directo si la base de Mi Rubro está caída |
| `systemd/*.service|*.timer` (4 pares) | Programación (13E dejó el cron como ejemplo) |
| `backup.sh scheduled` + `.scheduled-status`, `.pull-status` | Un backup programado debe ceder ante deploy/restauración y dejar un resultado legible por el monitor |

Distinción explícita **servicio sano ≠ atención automática habilitada**: un bot
`healthy` con `botEnabled=false`, un comercio pausado por admin, una
suscripción suspendida o un cupo agotado son **estados comerciales** (aviso
único, sin repetición), nunca incidentes.

Ninguna sonda consume IA ni envía WhatsApp: el webhook se prueba con `{}` sin
firma (el bot responde 401 antes de procesar nada); al egress solo se abre TCP
(sin ClientHello, nada sale a Meta/OpenAI); Mi Rubro se prueba en `/health/`.

## 3. Qué se supervisa, umbrales y frecuencia

`monitor.sh run` cada **5 min**; lo funcional de Mi Rubro cada **15 min**
(`MONITOR_FUNCTIONAL_EVERY_MIN`, cacheado entre corridas); vigía externo cada
**5 min**. "Sostenido" = la condición se repite en 2 corridas seguidas.

### 3.1 Infraestructura

| Clave | Severidad | Condición |
|---|---|---|
| `infra.down.<svc>` | crítico | Contenedor no `running` (bot, PostgreSQL bot, Caddy interno, egress, API y PostgreSQL de Mi Rubro). El bot detenido en mantenimiento no alerta |
| `infra.unhealthy.<svc>` | crítico | Healthcheck de Docker `unhealthy` (bot colgado: `SIGSTOP` validado) |
| `bot.health_unreachable` | crítico | `/health` del bot no responde |
| `bot.global_attention_disabled` | comercial | `/health` `botEnabled=false` (switch global) |
| `pg.unready.<c>` / `pg.connections.*` | crítico / advertencia | `pg_isready` falla / conexiones ≥ 85 % de `max_connections` |
| `link.bot_to_egress`, `link.bot_to_internal_tls`, `link.internal_tls_to_mirubro`, `link.mirubro_to_bot` | crítico | Enlace privado caído (TCP al egress; Caddy → `/api/v1/health/`; Mi Rubro → bot) |
| `webhook.loopback` / `webhook.public` | crítico | POST sin firma a 127.0.0.1:8480 y a nginx:443 no devuelve 401 (2 corridas) |
| `http.5xx_sustained` / `http.429_sustained` | crítico / advertencia | ≥ 5 respuestas 5xx / ≥ 20 respuestas 429 por corrida en el access log, sostenido |
| `meta.signature_rejected` | crítico | ≥ 3 POST de Meta (UA `facebookexternalua`) con 401, sostenido (secreto de app distinto) |
| `event.restart.<svc>` / `event.restart_loop.<svc>` | advertencia / crítico | Reinicio sin deploy (cambio de `StartedAt`) / ≥ 3 en 1 h |
| `event.oom.<svc>` | crítico | `OOMKilled` |
| `disk.<ruta>` | adv. 80 % / crít. 90 % | `/`, datos de Docker, `BACKUP_DIR` |
| `mem.<svc>` / `cpu.<svc>` / `host.memory_low` | memoria adv. 90 % / crít. 97 % del límite; CPU ≥ 90 % del límite en 3 comprobaciones; host < 10 % de memoria disponible | |
| `cert.internal_{ca,recepcionista,mirubro-api}` | adv. ≤ 30 d / crít. ≤ 7 d | Certificados del Caddy interno |
| `cert.backup_*` | adv. ≤ 45 d / crít. ≤ 30 d | Destinatarios de backup (`backup.sh` rechaza < 30 d: los backups se detendrían) |
| `cert.public` | adv. ≤ 21 d / crít. ≤ 7 d | Certificado público servido por nginx (y desde el vigía externo) |

### 3.2 Funcional

| Clave | Severidad | Fuente y condición |
|---|---|---|
| `mr.channel.<motivo>.b<id>` | crítico: `whatsapp_authorization_{missing,owner_mismatch,revoked,invalid,expired}`, `waba_missing`, `meta_verification_rejected`, `agent_requests_refused`; advertencia: `authorization_expiring_soon`, `agent_instance_disabled` | Platform Admin › conexiones (mismas reglas) |
| `mr.attention.disabled.b<id>` | comercial | Atención automática apagada con canal activo (pausa de admin, cancelación) |
| `mr.attention.paused_by_draft.b<id>` | advertencia | Apagada porque la configuración volvió a borrador |
| `mr.attention.no_active_channel.b<id>` | advertencia | Atención habilitada sin canal WhatsApp activo |
| `mr.usage.{exhausted,suspended,not_contracted,policy_not_configured}.b<id>` | comercial | `ai_usage_summary` del comercio |
| `mr.usage.unavailable` | crítico (global, uno solo) | La medición de consumo no responde para ningún comercio |
| `mr.ai.authentication` / `mr.ai.rate_limited` / `mr.ai.provider_errors` | crítico ≥ 1 / adv. ≥ 3 / adv. ≥ 5 en 30 min | `AgentAIExecution` |
| `openai.insufficient_quota`, `openai.auth` | crítico | Línea `OpenAI request failed … reason=…` del bot; se sostiene 60 min tras la última (`MONITOR_OPENAI_HOLD_MIN`): sin tráfico no hay líneas nuevas |
| `openai.failures` | advertencia | ≥ 5 fallas transitorias por corrida, sostenido |
| `bot.pending_messages` | adv. 10 min / crít. 30 min | Mensaje de paciente más viejo sin procesar (excluye conversaciones pausadas; solo si `botEnabled`) |
| `sync.<clave>` | crítico/adv. | Alertas del `MirubroHealthMonitor` del bot (activas hasta su `cleared` o el próximo arranque del bot) |
| `sync.dead_letter` / `sync.auth_paused` | crítico | Outbox con reintentos agotados en 24 h / canal pausado por 401 |
| `sync.channel_parked` | comercial | Canal estacionado por 403 (canal desactivado / comercio inactivo) |
| `hmac.mirubro_to_bot` / `hmac.bot_to_mirubro` | crítico | ≥ 3 rechazos HMAC por corrida (log del bot / `agent_auth_failed` de Mi Rubro) |
| `whatsapp.channel_refused` / `whatsapp.channel_unresolved` | adv. / crít. (≥ 3) | Webhooks con credencial denegada / sin canal resoluble |
| `human.delivery_pending` / `human.delivery_dead` | adv. 10 min, crít. 30 min / crít. | Mensajes del equipo hacia Meta |
| `human.outside_service_window` | comercial | Regla de 24 h de WhatsApp, no es falla técnica |
| `whatsapp.patient_delivery_failed`, `whatsapp.team_notification_failed`, `bot.wamid_not_saved`, `bot.recovery_failed`, `event.shutdown_failed`, `telemetry.backlog` (> 60 min), `telemetry.dead` | advertencia | Log / base del bot |

### 3.3 Backups

| Clave | Severidad | Condición |
|---|---|---|
| `backup.local_stale` | adv. ≥ 7 h / crít. ≥ 13 h | Edad del set completo más nuevo en `BACKUP_DIR` |
| `backup.local_invalid` | crítico | El set más nuevo no verifica (firma + checksums, sin clave privada). Se verifica al aparecer cada set y de nuevo cada 24 h |
| `backup.scheduled_failed` | crítico | `.scheduled-status` `result=failed` (`data_failed`/`verify_failed`/`prune_failed`) |
| `backup.partial_leftover` | advertencia | `.partial-*` de más de 2 h |
| `restore.<estado>` | advertencia | Marcador de restauración `restored`/`reconciled` en la base del bot (13E.1) |
| `backup.external_stale` | adv. ≥ 30 h / crít. ≥ 48 h | Edad de la copia externa (en el equipo externo y, vía `copy_age_h`, en el servidor) |
| `backup.pull_problems` | advertencia | `.pull-status` con problemas |
| `external.watcher_silent` | advertencia | El servidor no ve sondas del vigía hace ≥ 30 min |
| `external.server_unreachable` / `external.webhook_unavailable` / `external.mirubro_unreachable` | crítico | Desde el exterior: sin respuesta HTTPS / webhook ≠ 401 / health de Mi Rubro ≠ 200 (2 corridas) |

## 4. Instalación (para PROD-13G; no ejecutar todavía en producción)

### 4.1 Servidor

```bash
cd /opt/mirubro/infra/recepcionista
cp monitor.env.example monitor.env && chmod 600 monitor.env   # ajustar contenedores, rutas, MONITOR_HOST_LABEL
# Mi Rubro: OPERATIONS_EMAIL (ya existe en services/api .env) y EMAIL_TRANSACTIONAL_ENABLED=true
bash monitor.sh check            # una corrida sin notificar: revisar hallazgos
bash monitor.sh test-alert       # prueba la cadena hasta el email de operaciones
cp systemd/mirubro-recepcionista-{monitor,backup}.{service,timer} /etc/systemd/system/
chmod 644 /etc/systemd/system/mirubro-recepcionista-*
systemctl daemon-reload
systemctl enable --now mirubro-recepcionista-monitor.timer mirubro-recepcionista-backup.timer
systemctl list-timers 'mirubro-recepcionista-*'
```

Requisitos del host: `bash`, `curl`, `openssl`, `docker`, `flock`
(util-linux), `gawk`/`awk`, `logger`. Ruta del repo asumida `/opt/mirubro`
(ajustar `ExecStart` si difiere). El estado vive en
`/var/lib/mirubro-recepcionista-monitor/` (`alerts.tsv`, `state.kv`,
`functional.tsv`, `monitor.log` rotado a 5 MB; lock `.lock`).

### 4.2 Equipo externo (independiente del servidor)

```bash
# usuario mirubro-backup, /opt/mirubro-backup con backup.sh, monitor.sh, signer.pub (del vault) y monitor.env
cp monitor.env.example /opt/mirubro-backup/monitor.env   # MONITOR_STATE_DIR propio, EXTERNAL_*, EXTERNAL_ALERT_COMMAND
cp systemd/mirubro-recepcionista-{pull,external-monitor}.{service,timer} /etc/systemd/system/
# ajustar en pull.service: origen ssh (usuario de solo lectura) y destino
systemctl daemon-reload
systemctl enable --now mirubro-recepcionista-pull.timer mirubro-recepcionista-external-monitor.timer
```

En el servidor, `EXTERNAL_WATCHER_IP=<IP pública del equipo externo>` para que
solo sus sondas cuenten como latido. `EXTERNAL_ALERT_COMMAND` recibe los
eventos TSV por stdin: debe ser un canal que **no dependa del servidor**
(p. ej. `mail` del propio equipo externo o un script de notificación local).

## 5. Alertas

**Severidades**: `critical` (incidente: intervenir), `warning` (degradación
operativa: revisar en horario), `commercial` (estado esperado: informativo).
Recuperación: tras **2 corridas** limpias (`MONITOR_RECOVERY_RUNS`) se envía
"Recuperado". Las claves `event.*` (reinicios, OOM) son hechos puntuales:
expiran sin mensaje de recuperación.

**Deduplicación**: un email por corrida que agrupa todos los eventos nuevos.
Repetición de una alerta activa: crítico cada **6 h**, advertencia cada **24 h**,
comercial **nunca** (un aviso por cambio). Una advertencia que pasa a crítico
se notifica como "Agravado". Si el envío falla, la alerta queda sin notificar
y se reintenta en la corrida siguiente.

**Mantenimiento**: durante un deploy (`.deploy.lock`; los reinicios explicados por un `.deployed` posterior a la corrida anterior no cuentan),
`monitor.sh maintenance <min>` (≤ 240) o con marcador de restauración, se
silencian las alertas de disponibilidad del bot; si dura más de 2 h →
`monitor.maintenance_long`.

**Canal**: `docker exec mirubro-api python manage.py receptionist_ops_alert`
(respaldo: `mirubro-celery-worker`) → email de operaciones con `admin_generic`,
registrado en `EmailDelivery` (`metadata.kind=receptionist_ops_alert`). Si la
base de Mi Rubro no responde, el comando envía con el mismo proveedor sin
registrar. Si Mi Rubro entero está caído: `MONITOR_FALLBACK_ALERT_COMMAND` (si
se configuró), siempre el log del monitor + syslog (`logger -t
recepcionista-monitor`), y el **vigía externo** detecta la caída total.

**Privacidad**: los mensajes se arman con plantillas fijas: solo claves,
códigos, conteos, antigüedades e **ids numéricos de comercio**. Nunca tokens,
teléfonos, phone_number_id, WABA, nombres, textos ni emails. Defensa en
profundidad en `receptionist_ops_alert`: se descarta toda línea con dígitos
de 8+, `@`, `+`, cadenas tipo token (32+), URLs o palabras como
`secret`/`password`/`bearer` (se reemplazan por `monitor.alert_lines_rejected`).

**Caída total del servidor**: la detecta el vigía externo (sin respuesta HTTPS
en 2 corridas → `external.server_unreachable`) y, simétricamente, el servidor
detecta al vigía callado (`external.watcher_silent`). Sin servicios contratados.

## 6. Backups programados

| Qué | Dónde | Cuándo | Retención |
|---|---|---|---|
| `backup.sh scheduled` = `data scheduled` + `verify` + `prune` | Servidor | 00:17, 06:17, 12:17, 18:17 UTC (`Persistent`, ±5 min, `Nice=10`, IO idle) | 13E: 14 días, mínimo 7 sets; pre-deploy 30 días, mínimo 3 |
| `backup.sh pull … --signer-pub` | Equipo externo | Diario 07:05 UTC (±15 min, `Persistent`) | La del equipo externo (el servidor nunca escribe ni borra allí) |
| Ensayo de restauración (13E §7.1) | Estación del operador / host de pruebas | **Mensual** (primer día hábil) y tras cada cambio de esquema mayor | Se descarta |

**Exclusión mutua** (validada):

- `scheduled` se **omite** (exit 0, `.scheduled-status result=skipped reason=…`)
  si hay deploy en curso (`.deploy.lock`), otro backup (`BACKUP_DIR/.lock`),
  marcador de restauración `restored`/`reconciled` o el bot detenido. Si las
  omisiones se acumulan, lo detecta `backup.local_stale`.
- `data` con `BACKUP_REFUSE_IF_DEPLOYING=1` (lo fija `scheduled`) se niega si
  aparece un deploy entre la comprobación y el lock.
- `deploy.sh` se niega **antes de detener nada** si hay un backup en curso.
- El pre-deploy backup de `deploy.sh` sigue siendo obligatorio (13E).

**Ensayo periódico de restauración** (registro mensual en el runbook de
operaciones): elegir el último set `*-scheduled` de la **copia externa**,
correr 13E §7.1 completo (`restore` → `verify-credentials` → `reconcile` →
`restore-cleanup`), anotar fecha, set, duración, conteos y resultado. Un
ensayo fallido se trata como incidente crítico de backups.

## 7. Operación

```bash
bash monitor.sh status           # alertas activas (clave, severidad, desde)
bash monitor.sh check            # corrida sin notificar ni cambiar estado
bash monitor.sh maintenance 30   # silenciar disponibilidad 30 min (≤ 240) / off
bash monitor.sh test-alert       # probar la cadena de notificación
journalctl -u mirubro-recepcionista-monitor --since -1h
cat "$BACKUP_DIR/.scheduled-status"
```

Una alerta comercial no requiere acción técnica: se gestiona desde Platform
Admin (comercio, suscripción, consumo, conexión).

## 8. Uso estimado de recursos

Medido en el entorno descartable: una corrida completa ≈ 13 s de reloj
(mayormente esperas de `docker exec`/`curl`), **≈ 1,2 s de CPU**, < 30 MB de
RAM transitorios (bash + un `manage.py` cada 15 min ≈ 150 MB por 3–5 s).
Equivale a < 0,5 % de un núcleo en promedio. Estado: < 100 KB (+ log rotado
a 2 × 5 MB). Backup programado: el mismo de 13E (segundos con datos del
piloto), a prioridad baja. Red: sondas locales; vigía externo ≈ 3 peticiones
HTTPS cada 5 min. Sin costo adicional (sin AWS, sin SaaS).

## 9. Validaciones (infraestructura descartable, datos y secretos ficticios)

Stack completo de 13E con egress en red interna (sin Internet: **cero
llamadas a OpenAI o Meta**), Mi Rubro de prueba (PostgreSQL 16 + API) con 4
comercios sembrados, nginx con la configuración real del webhook y
certificados autofirmados, y un "host" Alpine que corre los scripts.

| Escenario | Resultado |
|---|---|
| Bot detenido | `infra.down.recepcionista`, `webhook.loopback` 502, `webhook.public` 503; "Recuperado" tras 2 corridas |
| Bot colgado (`SIGSTOP`) | `infra.unhealthy`, `bot.health_unreachable`, webhook sin respuesta; corrida de 41 s (timeouts acotados) |
| Bot pausado (`botEnabled=false`) | `bot.global_attention_disabled` **comercial**; ningún crítico |
| PostgreSQL del bot detenido | `infra.down.recepcionista-postgres` |
| HMAC Mi Rubro → bot y bot → Mi Rubro | `hmac.mirubro_to_bot`, `hmac.bot_to_mirubro` (crítico) |
| Firma de Meta rechazada sostenida | `meta.signature_rejected` tras 2 corridas |
| Deploy / `deploy.sh restart` | Sin alertas de reinicio (mantenimiento) |
| Reinicios inesperados | `event.restart.*`; 4 en 1 h → `event.restart_loop` crítico |
| Credencial vencida (comercio 2) | `mr.channel.whatsapp_authorization_expired.b2` crítico |
| Atención pausada por admin (3) / suscripción suspendida (4) | **Comercial** `mr.attention.disabled.b3`, `mr.usage.suspended.b4` |
| Comercio sano (1) | Sin hallazgos (aislamiento multicomercio) |
| Medición de consumo caída | Un solo crítico global `mr.usage.unavailable` |
| Outbox acumulado / agotado / pausado por 401 | `sync.pending_1h` (del propio bot), `sync.dead_letter`, `sync.auth_paused` |
| Entrega humana abandonada | `human.delivery_dead` |
| Mensajes de pacientes pendientes 40 min | `bot.pending_messages` crítico |
| OpenAI sin crédito / credencial inválida (líneas reales de `providerErrorLogLine` inyectadas) | `openai.insufficient_quota`, `openai.auth`; se sostienen 60 min y luego recuperan |
| Certificado público a 4 días / interno a 19 días | `cert.public` crítico / `cert.internal_mirubro-api` advertencia |
| Backup programado fallido | `backup.scheduled_failed` → recuperado tras un `scheduled` OK |
| Backup local desactualizado / set corrupto | `backup.local_stale`; `backup.local_invalid` (re-verificación a 24 h) → recuperados |
| Pull real a copia externa | 5 sets verificados y publicados; `.pull-status` OK |
| Copia externa vieja / pull con problemas | `backup.external_stale`, `backup.pull_problems` (vigía) y `backup.external_stale` vía `copy_age_h` (servidor) |
| Servidor caído (nginx detenido) / bot caído desde afuera | `external.server_unreachable` / `external.webhook_unavailable` 503 → recuperados |
| Vigía callado | `external.watcher_silent` |
| Solapamientos | deploy en curso → `scheduled` omitido; backup en curso → `deploy.sh` se niega con el bot intacto; `data` con deploy → rechazado; marcador `restored` → omitido + `restore.restored` |
| Corridas concurrentes | La segunda sale con "otra corrida en curso" (lock en `STATE_DIR`) |
| Dedup / repetición | Corrida idéntica → 0 eventos; crítico envejecido 6 h → "Sigue activo" |
| Envío fallido | Alerta no marcada; reintento en la corrida siguiente |
| Programación | `systemd-analyze verify` sin errores de unidad; calendario 00/06/12/18:17 y 07:05 UTC |
| Recuperación total | Tras limpiar la siembra y reiniciar el bot: todas las alertas → "Recuperado" (salvo `agent_requests_refused.b2`, que expira con la ventana de Platform Admin) |
| Privacidad | 41 emails de alerta + estado + logs: **0** teléfonos, phone_number_id, WABA, tokens, secretos, textos o nombres |
| Regresión | 24 tests 13F + conexiones WhatsApp 08E1 + checks (133 tests) |

## 10. Riesgos residuales

1. **Canal único de alertas por email**: si Mi Rubro está caído y no hay
   `MONITOR_FALLBACK_ALERT_COMMAND`, el aviso depende del vigía externo y de
   su `EXTERNAL_ALERT_COMMAND`. Configurar ambos en 13G.
2. **Vigía externo = un solo equipo**: si cae junto con el servidor, no hay
   aviso (mitigado por `external.watcher_silent` en el sentido inverso).
3. **Conteo por logs**: depende del formato de líneas del bot (contrato
   documentado en el repo del bot, `docs/PROD13F_CONTRATO_LOGS_MONITOREO.md`).
   Un cambio de formato silencia esas alertas sin error. Las reglas de
   credenciales, consumo y telemetría IA no dependen de logs.
4. **Alertas de OpenAI sin tráfico**: sin mensajes no hay fallas nuevas; tras
   60 min sin líneas la alerta recupera aunque el crédito siga en cero (la
   telemetría IA de Mi Rubro también deja de registrar fallas).
5. **Latencia**: hasta 5 min (infra) / 15 min (funcional) + 2 corridas para
   condiciones sostenidas o recuperaciones.
6. **Corrupción de backups**: re-verificación del set más nuevo cada 24 h; los
   sets más viejos solo se verifican en el pull externo y en el ensayo mensual.
7. **Sin métricas históricas**: no hay series temporales ni tableros
   (decisión deliberada); el historial es el log del monitor, `EmailDelivery` y
   lo que ya ofrece Platform Admin.
8. **Usuario root** para los timers del servidor (acceso a Docker y a las
   claves de backup, igual que `deploy.sh`).

## 11. Veredicto para PROD-13G

**GO** para PROD-13G (puesta en producción), condicionado a ejecutar ahí y en
este orden: (1) `monitor.env` y `OPERATIONS_EMAIL` reales + `test-alert`
recibido; (2) `monitor.sh check` limpio; (3) timers de monitor y backup;
(4) equipo externo con `pull`, vigía y `EXTERNAL_ALERT_COMMAND`, y
`EXTERNAL_WATCHER_IP` en el servidor; (5) primer `scheduled` OK + primer pull
OK; (6) primer ensayo mensual de restauración desde la copia externa.
