# PROD-10E4A — Preparación del bot multicomercio (entorno aislado)

Fecha: 2026-11-30.
- **Bot:** worktree `agenterecep-lead-handoff`, rama `feat/recepcionista`, HEAD **`de7e932`**, sin cambios de código (`git status` limpio).
- **Mi Rubro:** entorno aislado `mirubro-e3a` (base `3540927`).

Sin túneles, webhooks, cambios en Meta ni producción. La atención automática sigue bloqueada.

## 1. Cambios realizados

| Qué | Detalle |
|---|---|
| Respaldo de la base original del bot | `pg_dump -Fc` de `agenterecep_postgres_data` (69 entradas en el TOC, con sha256) en `D:\Usuario\Desktop\mirubro-local-e3a\bot-e4a\backups\`. Digest de contenido: 10 tablas, 380 filas |
| Base aislada | Proyecto Compose `-p agenterecep-e4a`, reutilizando `docker-compose.yml` del worktree más un override fuera del repo (`bot-e4a\docker-compose.isolated.yml`): contenedor `bot-e4a-postgres`, volumen propio, `127.0.0.1:5434`. Restauración con **digest idéntico** al original |
| Migraciones | `npx prisma migrate deploy`: **5 aplicadas** (`proposal_confirmation`, `lead_handoff_paused_at`, `ai_execution_telemetry`, `conversation_tenant_identity`, `channel_state_per_business`). 28/28 y `migrate status` al día |
| `.env` del worktree | Copia del `.env` de `agenterecep` (ignorado por git; el original no cambió, según sha256). **Eliminadas** las variables obsoletas: `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_WABA_ID`, `MIRUBRO_BUSINESS_ID`, `META_APP_SECRET`, `RECEPTION_WHATSAPP_NUMBER` y `HANDOFF_NOTIFY_ENABLED`. **Conservadas idénticas**: credenciales HMAC (`MIRUBRO_AGENT_*`, `MIRUBRO_INBOUND_*`), `MIRUBRO_CONVERSATION_ID_KEY`, `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN`, OpenAI, versión de Graph y `PORT`. **Configuradas**: `NODE_ENV=production`, `WHATSAPP_REPLY_MODE=openai`, `MIRUBRO_SYNC_ENABLED`, `AI_USAGE_METERING_ENABLED`, `MIRUBRO_TAKEOVER_ENABLED` y `MIRUBRO_HUMAN_MESSAGES_ENABLED` en `true`, `BOT_ENABLED=false`, `MIRUBRO_BASE_URL=http://api:8000` y `DATABASE_URL` apuntando a la base aislada |
| Build Linux | Volumen `bot-e4a-build` (`npm ci`, `prisma generate`, `nest build`) desde el worktree, **sin** `.env` |
| Red sin salida a Internet | `docker network create --internal e4a-internal`, con `bot-e4a-postgres` y `mirubro-e3a-api` (alias `api`, permitido por `ALLOWED_HOSTS`). El bot corre solo en esa red |

## 2. Conversaciones heredadas (no asignadas)

- **51 conversaciones, todas sin verificar** (`businessId NULL`): un único `phoneNumberId` antiguo, que **no** es el número de prueba. Tienen 51 leads y 195 mensajes.
- El runtime nunca las sirve (05A/05B).
- Al iniciar:
  - la recuperación reprogramó 0;
  - el outbox tiene 0 pendientes;
  - las 4 `LeadNotification` sin enviar quedan fuera del filtro `VERIFIED_CONVERSATION`.
- **No se asignó ninguna al comercio 7.** `scripts/assign-conversation-business.js` queda disponible para una decisión explícita.

## 3. Validaciones automáticas

| Validación | Resultado |
|---|---|
| TypeScript (`tsc --noEmit`) | 0 errores |
| Tests dirigidos (jest `--runInBand`, Postgres de prueba `bot_e4a_test` en el contenedor aislado). Specs: `whatsapp-credential`, `receptionist-config`, `mirubro-config.util`, `conversation-isolation.pg`, `conversation-identity` (pg y util), `whatsapp-multichannel.pg`, `channel-state-per-business.pg`, `whatsapp.controller`, `whatsapp.service`, `log-redaction.util`, `ai-usage`, `ai-usage-authorization.contract` y `http-mirubro.transport` | **14 suites, 593/593** |
| Arranque con `NODE_ENV=production` | **Rechazado por diseño**: `MIRUBRO_BASE_URL must use https (http only in development/test)`. Ver bloqueante E4B-1 |
| Conectividad con `mirubro-e3a` (bot real, `createApplicationContext` del build, `NODE_ENV=development` solo para este arranque, red interna) | OK. Mi Rubro registró los GET HMAC del bot |
| Credencial dinámica | `whatsapp-credential` **200**, `business_id=7`, número y WABA presentes, **token igual al ingresado en la vinculación** (sha256) y el `inspect` del objeto redacta el token |
| Configuración del comercio 7 | `receptionist-config` **200 → `paused` (v6)**: el bot **no** puede usarla, porque la atención automática está desactivada |
| Aislamiento multicomercio | Mismo número con `businessId=6`: **409 `business_mismatch`**. Número desconocido: **403 `forbidden`**. Sin entrega cruzada |
| Sin llamadas reales | El bot corre en una red **sin salida a Internet**: un intento de llegar a `api.openai.com` falla (`internet_egress=bloqueada`). No hubo mensajes entrantes (sin túnel) y la configuración está pausada, así que no hay generación ni envío. No pueden ocurrir llamadas a OpenAI ni a Graph |
| Secretos en logs | 0 apariciones del token de WhatsApp, App Secret, secreto HMAC, clave de conversación, secreto de takeover, clave de OpenAI, verify token y URL de la base en los logs del bot (arranque y validación) y de la API |
| Base original del bot | Digest **sin cambios** (10 tablas, 380 filas, 23 migraciones). Contenedor detenido, como estaba |

## 4. Hallazgo: `BOT_ENABLED` **no** es un interruptor

- En `de7e932`, `BOT_ENABLED` solo se lee en `configuration.ts` (`app.botEnabled`) y se expone en `/health`. **Ningún flujo lo consulta**: no detiene respuestas, envíos, recuperación ni workers.
- **No hay que confiar en él.** El bloqueo efectivo de la atención es `ReceptionistConfig.automatic_attention_enabled=false` en Mi Rubro: el bot recibe `paused`, deriva al equipo sin IA y vuelve a verificarlo antes de cada envío automático (09C2.1). Esa vía quedó validada arriba.
- **Corrección propuesta (código del bot, requiere autorización):** que `BOT_ENABLED=false` impida el procesamiento automático, o eliminar la variable para no dar una falsa garantía.

## 5. Decisión para PROD-10E4B

**NO-GO** mientras no se resuelva E4B-1.

| # | Bloqueante | Opciones |
|---|---|---|
| **E4B-1** | Con `NODE_ENV=production` el bot exige `MIRUBRO_BASE_URL` en **https**, y la API aislada es http | (a) Un terminador TLS local frente a la API aislada (p. ej., Caddy con CA interna), confiado por el bot con `NODE_EXTRA_CA_CERTS`. Sin código, pero es infraestructura nueva. (b) Correr 10E4B con `NODE_ENV=development`. Contradice el requisito y habilita rutas de desarrollo. (c) Un cambio de código para permitir http hacia hosts internos explícitos. No recomendado |
| E4B-2 | Callback público: hace falta un túnel HTTPS al **bot** y el callback de Meta apuntando ahí. El servicio `ngrok` del compose de Mi Rubro expone la API, no el bot | Alcance de 10E4B, autorizado |
| E4B-3 | El bot debe salir de la red interna para hablar con Meta y OpenAI en 10E4B | Alcance de 10E4B |
| E4B-4 | `BOT_ENABLED` no es un interruptor (sección 4) | Mantener la atención pausada en Mi Rubro hasta la activación controlada |
| E4B-5 | Método de pago de la WABA (141006) | Administrador, en Meta |

## 6. HEAD

HEAD final: el commit de este reporte en `origin/feat/recepcionista` (Mi Rubro). El bot sigue en `de7e932`, sin commits.
