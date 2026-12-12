# PROD-10E4C — Cierre y primera recepción real

Fecha: 2026-12-01 (UTC).
- Bot `1f4b2d6` y Mi Rubro `8f3edb3`, sin cambios de código ni configuración.
- Entorno aislado `mirubro-e3a` / `agenterecep-e4a`.
- Rastreo **solo lectura**: logs, bases en `READ ONLY` y GET a Graph.
- Ambos interruptores siguen desactivados: `BOT_ENABLED=false` y `automatic_attention_enabled=false`.
- No se reenviaron mensajes ni se modificó Meta. Tampoco se agregó un método de pago.

## 1. Acciones del administrador (confirmadas)

1. Verificó el callback en Meta, con `messages` suscripto.
2. Suscribió la app central a la WABA desde Platform Admin (flujo 10C2).
3. Envió un mensaje real desde su WhatsApp al número de prueba. No hubo respuesta automática.

## 2. Recorrido del mensaje (03:03:38 → 03:03:43 UTC)

| Paso | Evidencia | Resultado |
|---|---|---|
| Webhook de Meta | Túnel `e4a-ngrok` → Caddy `:8080` → bot. Log del bot: `Incoming WhatsApp message id=wamid.…`, `Webhook handled in 344ms (1 messages, 0 statuses)` | ✅ Recibido |
| Firma | El POST pasó `WhatsappSignatureGuard` (`X-Hub-Signature-256` con el App Secret). Antes, firma ausente o incorrecta: 401 (10E4B) | ✅ Válida |
| Resolución del comercio | `MIRUBRO WHATSAPP CREDENTIAL pnid=… biz=7 status=200 result=resolved` (GET HMAC por HTTPS interno) | ✅ Comercio **7** |
| Persistencia en el bot | Conversación nueva con `businessId=7` y el número de prueba (la única del comercio). 1 mensaje `user`, `origin=whatsapp_inbound`, `senderType=patient`, con wamid. **0 mensajes salientes** | ✅ |
| Debounce y lote | `processing batch (waited 5001ms)` y una segunda resolución de credencial OK | ✅ |
| Bloqueo global | `AUTO ATTENTION BLOCKED (automatic attention disabled globally (BOT_ENABLED=false)) pnid=… biz=7`. El mensaje queda `handledBy=system`, `handledAt` registrado y **sin `repliedAt`**: no se responde al reactivar | ✅ |
| Lead en el bot | Lead `open`, versión 1, `syncRevision=1`, `externalConversationId` `wac1_…`, motivo de handoff **`agent_handoff_required`** | ✅ |
| Sincronización con Mi Rubro | Log `MIRUBRO SYNC … biz=7 lead=…`. Outbox `mirubro`: `targetVersion=1`, **`ackedVersion=1`**, `lastStatus=201`, 0 reintentos, no muerto | ✅ |
| Lead en Mi Rubro | 1 lead del comercio 7, `source=whatsapp_agent`, `status=new`, **`needs_attention_at` = 03:03:43** (pendiente de atención), sin asignar. `LeadAgentState` `active`, con `last_message_at` 03:03:38 | ✅ |
| Derivación humana | `BusinessNotification` `agent_lead_handoff` (no leída) para el comercio 7 | ✅ |
| Sin OpenAI | 0 filas `AIExecutionTelemetry` en el bot, 0 `AgentAIExecution` y 0 sesiones de IA del comercio en Mi Rubro, 0 logs de autorización de IA. La pasarela de salida registra **solo** los 2 handshakes de prueba de 10E4B hacia `api.openai.com` | ✅ |
| Sin envíos de WhatsApp | 0 mensajes salientes en la conversación. Ninguna conexión del bot hacia `graph.facebook.com` (ver §3) | ✅ |
| Cuota | Fuente `reception`: **0/300 usadas**, 300 disponibles | ✅ |
| Atención del comercio | `automatic_attention_enabled=false`, configuración `ready` | ✅ |

## 3. Suscripción de la WABA: auditoría y evidencia

| Verificación | Resultado |
|---|---|
| Auditoría | `WHATSAPP_WEBHOOK_SUBSCRIBED` (03:02:08, comercio 7) y `WHATSAPP_CHANNEL_VERIFIED` (03:02:23), más los 3 eventos de la vinculación (10E3B) |
| Evidencia del canal | Vigente: `operation=reverify`, `result=verified`, **`app_subscribed=true`**, `override_callback_configured=false`, verificada a las 03:02:22. Platform Admin la muestra como `valid`. Canal activo |
| GET `/{WABA}/subscribed_apps` | **«Mi Rubro Recepcionista» (app central) suscrita**, además de la app de primera parte de Meta. Ninguna con callback alternativo |
| Tráfico a Graph | La pasarela de salida registra conexiones a `graph.facebook.com` a las 03:02:02–06 y 03:02:22–23, que coinciden con la suscripción y la reverificación de Mi Rubro. **No** corresponden al bot: ninguna coincide con el mensaje (03:03:38–43) |

**Observación:** como `mirubro-e3a-api` también está en `e4a-internal`, sus llamadas a Graph resolvieron por el alias de la pasarela y salieron por ella, dentro de la lista permitida. No es un problema, pero conviene saberlo al leer el log de salida.

## 4. Hallazgo: verificación del webhook en los logs

- El bot registró **2** `Webhook verification succeeded` (02:47:54 y 02:50:28), que son **las pruebas de 10E4B**.
- Entre 02:47:55 y 03:01:01 registró **214** `Webhook verification failed`. 4 son pruebas negativas propias; los otros **210** son GET de challenge externos con **token o modo que no coinciden**, en ráfagas (unos 8 por segundo hacia las 03:00:49).
- **No hay ninguna verificación exitosa posterior** que pueda atribuirse a Meta.
- **Causa probable:** el token de verificación configurado en Meta no es igual al `WHATSAPP_VERIFY_TOKEN` del bot (espacios o salto de línea al pegarlo, u otro valor). Los logs no permiten determinar la causa con certeza, porque no registran el token recibido (correcto por seguridad).
- **Impacto actual: ninguno sobre la recepción.** La entrega de eventos (POST firmados) no depende del verify token: funcionó con el callback activo y la suscripción de la WABA.
- **Acción recomendada (administrador, sin urgencia):** en Meta → Webhook, volver a «Verificar y guardar» pegando el token sin espacios, y confirmar que el bot registre un `Webhook verification succeeded` en ese momento.

## 5. Decisión: PROD-10E5

**GO condicionado.** La recepción real de punta a punta funciona:

> Meta → firma → comercio 7 → persistencia → lead → sincronización → derivación humana

Todo con **cero** ejecuciones de IA, envíos y consumo de cuota.

Condiciones para 10E5, que es la activación controlada:
1. Resolver la observación del verify token (§4) con una verificación exitosa registrada.
2. Activación explícita y por pasos, con autorización:
   - `BOT_ENABLED=true` en el bot;
   - después, `automatic_attention_enabled=true` del comercio 7 desde Platform Admin.
3. **Método de pago de la WABA (141006):** no bloquea responder dentro de la ventana de 24 horas que abre el cliente, pero sí cualquier mensaje iniciado por el negocio.
4. Mantener la pasarela de salida: el bot ya tiene ruta a `api.openai.com` y `graph.facebook.com`, y solo a esos destinos.

## 6. HEAD

- Mi Rubro: el commit de este reporte en `origin/feat/recepcionista`.
- Bot: `1f4b2d6`, sin cambios.
