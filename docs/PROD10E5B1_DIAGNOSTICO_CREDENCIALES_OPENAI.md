# PROD-10E5B.1 — Diagnóstico de credenciales OpenAI

Fecha: 2026-12-01 (UTC). Bot `1f4b2d6` y Mi Rubro `7630708`, sin cambios de código ni configuración. Entorno aislado.

## 1. Origen de la API key (sin exponerla)

| Verificación | Resultado |
|---|---|
| Fuente | `D:\BOT RECEPCIONISTA\agenterecep-lead-handoff\.env`, variable **`OPENAI_API_KEY`** (línea 9). Una sola definición, no vacía |
| Contenedor `bot-e4a-run` | Toma la variable de ese archivo con `--env-file`, definida una sola vez. **Su valor coincide con el del archivo** (comparación por hash) |
| Otras fuentes | Ninguna. El valor es idéntico al de `D:\BOT RECEPCIONISTA\agenterecep\.env`, de donde se copió el `.env` del worktree en 10E4A |
| Modelo | `OPENAI_MODEL=gpt-4.1-mini` (SDK `openai` 6.42.0) |

## 2. GET autorizado `/v1/models/gpt-4.1-mini`: resultado no capturado

- **Ejecución:** se ejecutó **una única vez**, desde la red `e4a-internal` y por la pasarela de salida existente, con la configuración efectiva del bot.
- **Llegó a OpenAI:** la pasarela registró una conexión nueva a `api.openai.com` (03:23:47 UTC, `bytes_out=4388`). Las conexiones a OpenAI pasaron de 3 a 4.
- **No se capturó el estado HTTP** por un **error del script de diagnóstico** (no del producto). El script leía `res.socket.authorized` en el evento `end`, cuando Node ya había desacoplado el socket (`TypeError: Cannot read properties of null`). Por eso no imprimió nada, ni datos sensibles ni resultado.
- **No se reintentó**, como exige el alcance.
- **Corrección hecha** en el script temporal, sin ejecutarlo: lee el estado TLS al recibir la respuesta. Ya pasa `node --check`.
- Los bytes de respuesta (4388 en el GET frente a 4682 en la inferencia fallida) **no permiten** distinguir un 200 de un 4xx. No se infiere nada de ellos.

## 3. Telemetría existente: configuración necesaria (no activada)

| Repositorio | Variable | Estado actual | Requisito |
|---|---|---|---|
| Bot | `MIRUBRO_AI_TELEMETRY_ENABLED` | Ausente, por lo tanto `false` | `true`. Exige `MIRUBRO_SYNC_ENABLED=true` (ya está) |
| Bot | `MIRUBRO_AI_TELEMETRY_INTERVAL_MS` | Default 15000 | Opcional |
| Mi Rubro | `AGENT_AI_TELEMETRY_ENABLED` | Ausente, por lo tanto `False` (el endpoint responde 503) | `true` |
| Mi Rubro | Canal provisionado para la instancia | El canal del comercio 7 está activo en la instancia del bot | Cumplido |

**Cómo se activaría:**
- Bot: agregar la variable al `.env` del worktree y recrear `bot-e4a-run`.
- Mi Rubro: agregar la variable a `services/api/.env` de la rama y recrear `api` en el proyecto `mirubro-e3a`.

**Qué aportaría:** por cada intento real se guarda `AIExecutionTelemetry` en el bot y `AgentAIExecution` en Mi Rubro, con el `errorCode` de `classifyProviderError`:
- `authentication` (401/403);
- `rate_limited` (429);
- `invalid_request` (otros 4xx);
- `provider_unavailable` (5xx);
- `timeout` o `network`.

**Limitación:** `rate_limited` **no distingue** un límite de tasa de un `insufficient_quota` (falta de crédito). Para eso sigue haciendo falta el cambio quirúrgico de log propuesto en 10E5B: registrar `error.code`/`type` en el `catch` de `OpenAIService`. Además, la telemetría solo registra **nuevos** intentos, que consumen sesión.

## 4. Atención del comercio 7: **está activada**

- La base aislada muestra `ReceptionistConfig` del comercio 7 con `status=ready` y **`automatic_attention_enabled=true`**.
- El pedido indicaba mantenerla pausada. No se cambió, porque el alcance no permite modificar configuración.
- **Mientras siga activa, cada mensaje nuevo consumirá una sesión y recibirá el fallback.**

## 5. Diagnóstico y siguiente acción

- **Lo concreto:** la clave efectiva del bot está presente, tiene un origen único y coincide con la del contenedor. La causa del 4xx de OpenAI **sigue sin determinarse**: el único GET autorizado no devolvió un resultado legible por el error del script.
- **Siguientes acciones recomendadas, en orden:**
  1. **El administrador pausa la atención del comercio 7** en Platform Admin («Preparación del agente»).
  2. **Autorizar un segundo GET único** con el script corregido, que imprime solo `http_status`, `error.type`/`error.code` y si el id del modelo coincide. Sin inferencia, tokens ni reintentos.
  3. Según el resultado:
     - **401/403:** regenerar o reemplazar la clave.
     - **404:** dar acceso al modelo al proyecto de la clave.
     - **200:** revisar la facturación o el crédito en platform.openai.com, porque un 429 `insufficient_quota` solo aparece en la inferencia. Además, aplicar el log quirúrgico de 10E5B antes del próximo intento real.

## 6. HEAD

- Mi Rubro: el commit de este reporte en `origin/feat/recepcionista`.
- Bot: `1f4b2d6`, sin cambios.
