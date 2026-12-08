# PROD-10E5B — Diagnóstico de la primera respuesta real (fallback)

Fecha: 2026-12-01 (UTC).
- Bot `1f4b2d6` y Mi Rubro `c89d40e`.
- Entorno aislado `mirubro-e3a` / `agenterecep-e4a`.
- Rastreo **solo lectura**: logs, bases en `READ ONLY` y una validación offline del esquema.
- Sin nuevas llamadas a OpenAI, sin reenvíos y sin cambios de código ni configuración.

## 1. Ejecución completa (03:16:52 → 03:17:07 UTC)

| Paso | Evidencia | Resultado |
|---|---|---|
| Webhook y comercio | `Incoming WhatsApp message`, credencial `biz=7 status=200 result=resolved` | ✅ |
| Lote | `processing batch (waited 5001ms)` sobre la conversación del comercio 7 | ✅ |
| Configuración dinámica | `MIRUBRO RECEPTIONIST CONFIG … status=200 result=ready v=7` (atención activada) | ✅ |
| Contexto | `OpenAI context … 1 history messages + batch of 1` | ✅ |
| Autorización comercial | `ai_usage_authorization … authorization_allowed … status=200` (815 ms). `MIRUBRO AI interaction=… allowed=true` | ✅ |
| **Llamada a OpenAI** | **`ERROR [OpenAIService] OpenAI request failed: provider_error`** a las 03:17:05, **unos 7 s** después de autorizar | ❌ **Origen del fallback** |
| Manejo del error | `Batch processing failed … Failed to get response from OpenAI`. Se vuelve a verificar la configuración (`ready`, atención activa), así que el fallback está permitido | Diseño existente |
| Lead | `agent_error recorded on lead …`. Sincronización `v=2 status=200 result=applied`. Motivos en Mi Rubro: `agent_error` y `agent_handoff_required` | ✅ |
| Envío por Graph | `Sending WhatsApp message` → `WhatsApp message sent (wamid=…)` → `Fallback reply sent` (03:17:07) | ✅ (es el fallback) |
| Estados de entrega | 3 webhooks de estado: `sent`, `delivered` y `delivered`, **ignorados como `unknown wamid`**: el fallback no se guarda en el historial, así que su wamid no tiene fila (diseño existente) | ⚠️ Sin seguimiento del fallback |
| Persistencia en el bot | Mensaje del usuario `handledBy=bot`, con `repliedAt`. El fallback no se guarda. Lead v1 → **v2**. Outbox `acked=2`, último estado 200 | ✅ |

## 2. Consumo de IA y cargos (Mi Rubro)

| Registro | Valor |
|---|---|
| `AppointmentAIUsageAuthorization` | 1 (la interacción autorizada) |
| `AppointmentAIUsageSession` | 1 (`reception_300`) |
| `AppointmentAIUsageCharge` | 1, `unit_price=0`, **`amount=0`** (incluida en el plan) |
| Settlement / BillingIntent | 0 |
| Cuota | **1/300 usada**, 299 disponibles, sin excedente |
| `AgentAIExecution` | 0: la telemetría de IA está **deshabilitada** |

**Consecuencia:** la sesión se consume al autorizar, **aunque OpenAI falle**. Cada nuevo intento fallido puede abrir más sesiones, según la ventana de sesión.

## 3. Causa: lo establecido y lo que falta

**Lo establecido (con evidencia):**
1. **El fallo es la llamada `responses.create` a OpenAI.** Todo lo anterior (credencial, configuración, autorización) y lo posterior (sincronización, envío) funcionó.
2. **Hubo respuesta HTTP de OpenAI** y no fue un error de red:
   - la pasarela de salida registró la conexión `sni=api.openai.com … status=200 bytes_out=4682`;
   - el TLS se estableció y validó (no hubo `APIConnectionError`, que habría fallado de inmediato);
   - **4.682 bytes** hacia el bot equivalen al handshake TLS más una respuesta corta. Es una **respuesta de error**, no una respuesta del modelo (la API Responses devuelve un objeto grande que incluye las instrucciones).
3. **No es el esquema:** la validación offline de `agent_response` (`strict: true`) cumple las reglas del modo estricto. Todos los objetos tienen `additionalProperties:false` y todas las propiedades son `required`, con solo palabras clave admitidas (`type`, `properties`, `required`, `enum`, `items`).
4. **No son el modelo ni los parámetros:** `OPENAI_MODEL=gpt-4.1-mini` (SDK `openai` 6.42.0) admite `temperature` y `text.format=json_schema`.
5. **La clave está presente** en el entorno del bot (no se leyó su valor).

**Lo que falta: el código exacto no quedó registrado en ningún lado**, por dos decisiones existentes:
- `OpenAIService` registra un texto constante (`provider_error`) y descarta el error del SDK (estado HTTP y `error.code`) para no filtrar contenido.
- El único mecanismo que guarda la clasificación (`classifyProviderError` → `authentication` | `rate_limited` | `invalid_request` | …) es la **telemetría de IA**, que está **deshabilitada** (`MIRUBRO_AI_TELEMETRY_ENABLED` / `AGENT_AI_TELEMETRY_ENABLED`). Por eso hay 0 filas en el bot y en Mi Rubro.

**Con la evidencia actual, el error es un 4xx de OpenAI.** Los candidatos compatibles con una respuesta corta son:
- `401` (clave inválida o revocada);
- `429 insufficient_quota` (cuenta sin crédito o sin facturación);
- `403` o `404` (el proyecto de la clave no tiene acceso al modelo).

**No se afirma cuál sin evidencia.**

## 4. Cómo obtener el error concreto (requiere autorización)

| Opción | Qué hace | Costo y riesgo |
|---|---|---|
| **A (recomendada)** | Un único `GET /v1/models/gpt-4.1-mini` con la clave del bot, desde la red del bot y por la misma pasarela, imprimiendo solo el estado HTTP y `error.code`/`type` | **Sin inferencia ni tokens.** Distingue 401 (clave), 403/404 (acceso al modelo) y 200 (clave y modelo OK, con lo que queda la cuota) |
| B | El administrador revisa en platform.openai.com el estado de la clave, el proyecto, los límites y la **facturación o crédito** | Sin costo |
| C | Habilitar la telemetría existente y repetir con un mensaje | Registra `errorCode` y latencia, pero consume otra sesión y requiere una nueva inferencia |

**Mientras tanto, se recomienda pausar `automatic_attention_enabled` del comercio 7** en Platform Admin. Así cada mensaje nuevo no consume una sesión ni recibe el fallback, y vuelve a la derivación humana sin IA.

## 5. Propuesta quirúrgica de solución

1. **Causa operativa:** según lo que muestren A o B, regenerar la clave, cargar crédito o facturación en OpenAI, o dar acceso al modelo al proyecto de la clave. No requiere código.
2. **Diagnosticabilidad (bot, 1 archivo, a autorizar):** en el `catch` de `OpenAIService.generateAgentResponse`, registrar la **clasificación ya existente** (`classifyProviderError(error).errorCode`) junto con el estado HTTP y el `error.code`/`type` de OpenAI, **sin** mensaje ni contenido. Por ejemplo: `OpenAI request failed: provider_error code=rate_limited status=429 type=insufficient_quota`. Se reutiliza la función ya testeada; no hay modelos, endpoints ni dependencias nuevas.
3. **Opcional, aparte:**
   - activar la telemetría de IA en el entorno de prueba para tener `AgentAIExecution` por intento;
   - evaluar si una sesión debe considerarse consumida cuando el proveedor falla antes de generar (decisión de producto y facturación).

## 6. Estado

**NO-GO** para continuar la prueba de respuesta hasta identificar y corregir el error de OpenAI. Recepción, autorización, sincronización, derivación y envío por Graph están validados.

## 7. HEAD

- Mi Rubro: el commit de este reporte en `origin/feat/recepcionista`.
- Bot: `1f4b2d6`, sin cambios.
