# PROD-10E4A.2 — Interruptor global efectivo del bot (`BOT_ENABLED`)

Fecha: 2026-11-30.
- **Bot:** `feat/recepcionista`, `de7e932` → **`1f4b2d6`** (pusheado).
- **Mi Rubro:** sin cambios de código (este reporte).
- **Entorno:** aislado `mirubro-e3a` / `agenterecep-e4a`, sin salida a Internet.

Se mantienen `BOT_ENABLED=false` y la atención del comercio 7 pausada. No hay túneles, escrituras en Meta ni llamadas reales a OpenAI.

## 1. Cambios en el bot (`1f4b2d6`)

| Archivo | Cambio |
|---|---|
| `whatsapp.controller.ts` | Getter `botEnabled` sobre `app.botEnabled`: **solo `true` explícito** habilita. **Compuerta en `processBatch`** después del guard de takeover y **antes** de leer la configuración, la autorización de IA, el contexto de agenda o el modelo. Con `false`, el lote pasa por **`withholdAutomaticSend`** (mecanismo existente de 09C2) con el rechazo confirmado `BOT_DISABLED`: el lead se sincroniza con `agent_handoff_required`, los mensajes se marcan *unattended* y nunca se responden después. **`automaticSendRefusal`** devuelve `BOT_DISABLED` antes de consultar a Mi Rubro, lo que cubre respuesta, respuesta a no soportados, fallback de error y fallback de `syncUnavailable`. **`replyFixed`** (modo fijo de desarrollo) no envía nada |
| `openai.service.ts` | `generateAgentResponse` rechaza con `AIUsageBlockedError('bot_disabled')` **antes** de la autorización de Mi Rubro y del proveedor: no se abre sesión de IA ni se llama al modelo, ni siquiera desde el endpoint de desarrollo |
| `ai-usage-observability.ts` | `bot_disabled` agregado a los motivos de log permitidos |
| `health.controller.ts` | `/health` informa `botEnabled` como **booleano estricto** (`=== true`), con la misma regla que el bot |

**Qué no cambia:**
- recepción del webhook, guardado de mensajes, estados de entrega;
- outbox `lead.sync`, notificaciones de lead a Mi Rubro, takeover y mensajes humanos (`human-message.dispatcher`);
- telemetría y recuperación.

Al iniciar, la recuperación reprograma los lotes recientes, que pasan por la misma compuerta.

**Al reactivar** (`true` y reinicio): los lotes tratados con `false` ya están *unattended*, así que no se reprocesan ni se responden tarde. Con `true` siguen vigentes todas las reglas existentes:
- configuración `ready` con `automatic_attention_enabled` (09C1/09C2);
- multicomercio (06B/06C), takeover, autorización comercial y metering.

**Reutilización:**
- `app.botEnabled` (configuración existente);
- `withholdAutomaticSend`, `automaticSendRefusal` y `SendRefusal` (09C2/09C2.1);
- `AIUsageBlockedError` y el manejo existente del controlador;
- la señal `agent_handoff_required`.

No hay modelos, endpoints, dependencias ni motivos nuevos en el contrato con Mi Rubro.

## 2. Montaje TLS local corregido

- **Antes (10E4A.1):** el bot montaba el volumen completo `e4a-caddy-data`, que incluye `root.key` e `intermediate.key`.
- **Ahora:**
  - Solo `root.crt` público, copiado con `docker cp` a `D:\Usuario\Desktop\mirubro-local-e3a\bot-e4a\caddy\root.crt` (fuera del repo; 0 bloques `PRIVATE KEY`).
  - Montado como archivo único en solo lectura: `/etc/mirubro-ca/root.crt`, con `NODE_EXTRA_CA_CERTS=/etc/mirubro-ca/root.crt`.
  - Montajes del contenedor del bot: solo `volume:/work` (ro) y `bind:/etc/mirubro-ca/root.crt` (ro). `/caddy-data` no existe.

## 3. Validaciones

| Validación | Resultado |
|---|---|
| TypeScript | `tsc --noEmit`: 0 errores |
| ESLint, archivos tocados | 67 problemas **antes y después**, sin problemas nuevos (comparación ignorando números de línea). El spec nuevo no tiene problemas |
| Suites sin PG | `whatsapp.controller`, `openai.service`, `health.controller` (nuevo), `ai-usage`, `ai-telemetry.openai`, `agenda-capability`, `ai-usage-authorization.contract`, `http-mirubro.transport` y `receptionist-prompt`: **426/426** |
| Suites PG y relacionadas (`--runInBand`, base `bot_e4a_test`) | `ai-telemetry.pg`, `conversation-isolation.pg`, `conversation-identity.pg`, `mirubro-human-messages.pg`, `mirubro-takeover.pg`, `whatsapp-multichannel.pg`, `channel-state-per-business.pg`, `whatsapp-credential`, `receptionist-config`, `mirubro-config.util`, `log-redaction.util` y `whatsapp.service`: **298/298** |
| Regresión nueva (8 tests en el controlador, 2 en `OpenAIService`, 1 en `/health`) | Con `false`: sin configuración, modelo, autorización, contexto de agenda ni mensaje; lote al equipo y *unattended*; no soportados sin respuesta fija; marcado aunque falle el registro del lead; takeover sigue siendo humano; pre-envío rechaza sin consultar a Mi Rubro; modo fijo sin bienvenida. Con `true`: la configuración pausada se respeta y un lote normal se responde. `OpenAIService` bloquea con `false` y con `undefined` antes de la autorización. `/health` es estricto |
| Mutación de control | Al quitar la compuerta de `processBatch`, falla el test principal. Las defensas en profundidad (`automaticSendRefusal` y el guard de `OpenAIService`) siguen bloqueando el resto |
| Specs existentes | Se habilitó explícitamente `app.botEnabled=true` en los specs que esperan atención automática (12 archivos), sin cambiar sus aserciones. En `ai-usage.spec`, el test del flag de metering ahora cambia solo esa clave |
| Runtime (build Linux, red interna, `NODE_ENV=production`, solo `root.crt`) | Arranque OK. `/health` → `{"status":"ok","environment":"production","botEnabled":false}`. Recuperación 0 y outbox 0 |
| HMAC con `root.crt` único | Credencial del comercio 7 OK (token igual por sha256, redactado), configuración `paused` v6, otro comercio `business_mismatch`, número desconocido `forbidden`. TLS: `authorized=true` (TLS 1.3) y host no previsto `EPROTO` |
| Sin llamadas externas | La red `e4a-internal` no tiene salida (`internet_egress=bloqueada`). Sin túneles |
| Secretos en logs | 0 apariciones en los logs del bot (arranque y validación) y de Caddy |

## 4. Estado y siguientes pasos

- `BOT_ENABLED` ya es un interruptor global efectivo: **E4B-4 resuelto**.
- Pendientes de PROD-10E4B, sin cambios:
  - E4B-2: túnel HTTPS al bot y callback de Meta;
  - E4B-3: salida a Internet del bot, solo para Meta y OpenAI;
  - E4B-5: método de pago de la WABA.
- La imagen del bot en el volumen `bot-e4a-build` ya incluye `1f4b2d6`.

## 5. HEAD

- Bot: `1f4b2d6` en `origin/feat/recepcionista`.
- Mi Rubro: el commit de este reporte en `origin/feat/recepcionista`.
