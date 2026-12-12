# PROD-10E5B.2 — Diagnóstico OpenAI y activación de telemetría

Fecha: 2026-12-01 (UTC).
- Bot `1f4b2d6` y Mi Rubro `de5a37e`, sin cambios de código.
- Solo entorno aislado.
- Sin mensajes enviados, sin sesiones adicionales y sin cambios en Meta, facturación ni producción.

## 1. Precondición

La atención automática del comercio 7 está **pausada**: `ReceptionistConfig` en `ready`, `automatic_attention_enabled=false`, versión 8.

## 2. Validación previa del script (simulada, sin red)

`openai_models_get_10e5b1.js` (temporal, fuera del repo) se ejecutó con `https.request` simulado y `--network none`:

| Escenario | Salida | Fuga |
|---|---|---|
| 200 modelo | `http_status 200`, `model_id_matches true` | 0 |
| 401 `invalid_api_key` | `401`, `invalid_request_error` / `invalid_api_key` (el mensaje con la clave enmascarada no se imprime) | 0 |
| 404 `model_not_found` | `404`, `model_not_found` | 0 |
| 429 `insufficient_quota` | `429`, `insufficient_quota` | 0 |
| 500 no JSON | `500`, códigos `null` | 0 |
| Respuesta hostil (código igual a la clave) | **Bloqueada** (`aborted: leak`) | 0 |
| Error de red | `network_error: ECONNRESET` | 0 |

El socket se simuló desacoplado en `end`, igual que Node, para confirmar la corrección del error de 10E5B.1.

## 3. GET único real `/v1/models/gpt-4.1-mini`

Una sola ejecución, desde `e4a-internal`, por la pasarela de salida y con el `.env` efectivo del bot. Conexiones a OpenAI en la pasarela: 4 → 5.

```json
{"key_present": true, "http_status": 200, "tls_authorized": true, "request_id_present": true,
 "model_id_matches": true, "model_object": "model", "error_type": null, "error_code": null}
```

**Qué permite afirmar:**
- La clave **autentica** (no es 401 `invalid_api_key`).
- El proyecto **tiene acceso al modelo** `gpt-4.1-mini` (no es 403/404 `model_not_found`).
- TLS se valida de punta a punta por la pasarela.

**Qué no permite afirmar:**
- **No** garantiza crédito: un 429 `insufficient_quota` solo aparece al inferir.
- **No** descarta una clave **restringida** con lectura de modelos pero sin permiso de escritura en `/v1/responses` (401/403 con *missing scopes*).
- **No** descarta un 400 de `responses.create` por algún parámetro.

**Error de 10E5B que sigue abierto:** un 4xx de `responses.create` entre `429` (cuota o tasa), `401/403` (alcance de una clave restringida) y `400` (parámetros).

## 4. Telemetría existente: activada en el entorno aislado

| Lado | Cambio (copia local `.env`, ignorada por git) | Servicio recreado | Verificación |
|---|---|---|---|
| Bot | `MIRUBRO_AI_TELEMETRY_ENABLED=true` | `bot-e4a-run`, con las mismas opciones: solo `e4a-internal`, solo `root.crt` en solo lectura, `production`, sin puertos | Arranque: `AI telemetry on startup (enabled): 0 started, 0 ready, 0 dead`. `/health` → `botEnabled: true`. Recuperación 0, outbox 0 |
| Mi Rubro | `AGENT_AI_TELEMETRY_ENABLED=true` | Solo `mirubro-e3a-api` (`up -d --no-build --no-deps`). Se reconectó a `e4a-internal` con el alias `api`, porque Compose quita las redes agregadas a mano | Health 200. En el contenedor, `AGENT_AI_TELEMETRY_ENABLED=True`. POST firmado de prueba con body vacío a `/api/v1/integrations/agent/ai-executions/` → **400 `validation_error`** (antes, 503). No registra nada: `AgentAIExecution` sigue en 0 |

**Se conservan:**
- TLS interno estricto y HMAC;
- las redes `e4a-internal` y `e4a-edge`;
- el túnel ngrok y Caddy;
- la pasarela con solo dos SNI permitidos.

Webhook público revisado: challenge 200, firma inválida 401, POST firmado vacío 200 y demás rutas 404.

**Sin consumo:**
- sesiones del comercio 7: **1** (la de 10E5B), sin cambios;
- conexiones a Graph sin cambios desde el fallback;
- 0 secretos en los logs del bot, la API, la pasarela y ngrok.

**Qué registrará la telemetría en el próximo intento real:**
- `AIExecutionTelemetry` en el bot y `AgentAIExecution` en Mi Rubro, con `errorCode` (`authentication` | `rate_limited` | `invalid_request` | `provider_unavailable` | `timeout` | `network`) y la latencia.
- **No** separa `insufficient_quota` de un límite de tasa: ambos quedan como `rate_limited`.

## 5. Siguiente acción recomendada

1. **Sin costo, primero:** el administrador revisa en platform.openai.com, para el proyecto de esta clave:
   - **Facturación o crédito** disponible y límites de uso.
   - **Permisos de la clave:** si es *restricted*, que incluya escritura en **Responses** (`/v1/responses`), no solo lectura de modelos.
2. **Antes del próximo intento real** (consume 1 sesión), con autorización: aplicar el **log quirúrgico** propuesto en 10E5B en el `catch` de `OpenAIService`, que registra el estado HTTP y `error.type`/`error.code` sin contenido. La telemetría da la clase; el log da el código exacto.
3. Con lo anterior resuelto, reactivar la atención del comercio 7 y enviar un mensaje de prueba. Telemetría y log identificarán el resultado sin ambigüedad.

## 6. HEAD

- Mi Rubro: el commit de este reporte en `origin/feat/recepcionista`.
- Bot: `1f4b2d6`, sin cambios de código.
