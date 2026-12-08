# PROD-10E5A — Preparación de la primera respuesta real

Fecha: 2026-12-01 (UTC). Bot `1f4b2d6` y Mi Rubro `5cb586f`, sin cambios de código. Entorno aislado `mirubro-e3a` / `agenterecep-e4a`.

**Cambio realizado:** únicamente `BOT_ENABLED=true` en la copia local `.env` del worktree del bot (ignorada por git), y recreación de `bot-e4a-run` con las mismas opciones:
- solo la red `e4a-internal`;
- solo `root.crt` montado en solo lectura;
- `NODE_ENV=production`;
- sin puertos publicados.

`automatic_attention_enabled` del comercio 7 sigue en **`false`**. Meta, producción y el método de pago no se tocaron.

## 1. Correlación de la verificación del webhook

El log de ngrok registra la IP de origen de cada conexión. Se clasificaron sin exponerlas:

| Hora (UTC) | Origen | Qué fue |
|---|---|---|
| 02:47–02:50 (36 conexiones) | Red local del equipo de trabajo (mismo prefijo IPv6 /64 que estas pruebas) | Pruebas de 10E4B: 2 challenges exitosos y 4 inválidos a propósito |
| **03:00:34 (1 conexión, 210 GET fallidos en 27 s)** | **Misma red local, no Meta** | Ráfaga de challenges con token o modo inválido sobre **una sola** conexión. **No es Meta.** Lo más probable es un navegador u otra herramienta en la red local abriendo la URL. No hay evidencia para atribuirlo a otra fuente |
| 03:02:07 | **Meta** (AS32934, `2a03:2880::/32`) | POST firmado sin mensajes (evento posterior a la suscripción) |
| 03:03:38 | **Meta** | El mensaje real de 10E4C |
| Después de 03:03:38 (hasta la recreación del bot, 03:10) | — | **Ninguna conexión nueva, de ninguna fuente** |

- **La nueva «Verificar y guardar» en Meta no llegó al túnel ni al bot:** no hay conexión de Meta ni ningún log de verificación (ni éxito ni fallo) después de 03:03:38.
- **No hay evidencia de que Meta haya verificado contra este bot en ninguna de las dos ocasiones.** Hipótesis: Meta no repite el challenge si la URL y el token no cambiaron, o se guardó en otra pantalla o en otra app.
- **Sin impacto en la recepción:** el callback está activo, `messages` está suscripto, la WABA está suscrita y la entrega de Meta llega (03:02 y 03:03).

## 2. Protección contra ráfagas inválidas (sin cambios)

| Capa | Estado |
|---|---|
| Bot | Sin rate limiting (no hay *throttler*). El challenge inválido es barato: compara el token y responde 403, sin base de datos ni llamadas a Mi Rubro. El POST sin firma válida se rechaza en `WhatsappSignatureGuard` (401) antes de procesar |
| Caddy (`:8080`) | Solo `GET`/`POST` exactos a `/webhooks/whatsapp` y cuerpo de hasta 1 MB. Sin rate limiting: el módulo no viene en la imagen estándar |
| ngrok | Sin política de tráfico configurada. Ofrece *traffic policy* con `rate-limit` por IP, aplicable por configuración y sin código |

**Conclusión:** no hay protección de volumen. El costo por solicitud inválida es bajo, así que no bloquea la prueba. **Recomendación** para un slice aparte: una política `rate-limit` en ngrok, o en el borde de producción.

## 3. Precondiciones (solo lectura)

| Verificación | Resultado |
|---|---|
| Canales | 3 activos en la base aislada. Solo el del **comercio 7** entrega credencial (`credential_problem=null`). Los 2 del comercio 3 son antiguos y **no tienen autorización** (`whatsapp_authorization_missing`): el bot no puede resolverlos |
| Atención automática posible | **Ningún comercio** tiene configuración `ready` con `automatic_attention_enabled=true` (solo existe la del comercio 7, en `false`). Las 51 conversaciones heredadas no tienen comercio y el runtime nunca las sirve |
| Lead existente (comercio 7) | `status=new`, pendiente de atención (`needs_attention_at` 03:03:43), sin acuse y sin asignar |
| Takeover | 0 `ConversationControl` del comercio 7. Conversación del bot sin pausa (`botPausedAt` vacío, versión 0) |
| Mensajes pendientes | 0 mensajes de usuario sin tratar, tanto en conversaciones verificadas como heredadas. Outbox 0 pendientes. Entregas humanas abiertas: 0 |
| Cuota | Fuente `reception`: 0/300, `can_start_new_session=true` |
| Configuración | `ready` v6, `automatic_attention_enabled=false` |
| Credenciales | Canal 7 con credencial entregable. La resolución HMAC funciona (10E4C) |
| Conectividad | Bot → `https://mirubro-api.e4a.internal`: 200 con `authorized=true`. Salida permitida solo a Graph y OpenAI (10E4B) |

## 4. Activación de `BOT_ENABLED=true` y verificación

| Verificación | Resultado |
|---|---|
| Arranque | `production`. Recuperación: **0 reprogramados**. Outbox 0 y mensajes humanos 0 pendientes. `/health` → `botEnabled: true` |
| Aislamiento conservado | Montajes: `volume:/work` (ro) y `bind:/etc/mirubro-ca/root.crt` (ro). Red: solo `e4a-internal`. Sin puertos publicados |
| Sin reprocesamiento | Mensajes del bot 196 → **196**. El mensaje real sigue `handledBy=system` y sin `repliedAt`. 0 líneas de lote, bloqueo, autorización ni envío desde el arranque |
| Sin IA | `AIExecutionTelemetry` 0, cuota 0/300, sin autorizaciones. Conexiones por la pasarela de salida: 16 → **16**, sin nuevas a OpenAI ni a Graph |
| Sin envíos | No hay mensajes salientes nuevos. Los 90 salientes existentes son históricos de las conversaciones heredadas |
| Webhook público hacia el contenedor recreado | Challenge válido 200, token inválido 403, firma incorrecta 401, POST firmado vacío 200 y demás rutas 404 |
| Secretos en logs | 0 apariciones en los logs del bot, ngrok, Caddy y la pasarela |

## 5. Decisión: activar la atención del comercio 7 desde Platform Admin

**GO**, con estas condiciones y observaciones:
1. El bot ya está habilitado globalmente. El único freno restante es `automatic_attention_enabled` del comercio 7, que se activa en Platform Admin («Preparación del agente»), con superadmin y MFA.
2. **Al activarla:**
   - el **próximo** mensaje que entre generará la primera respuesta real: autorización de IA y consumo de 1 de las 300 sesiones, llamada a OpenAI por la pasarela y envío por Graph;
   - el mensaje anterior **no** se responderá, porque ya está tratado.
3. **Ventana de 24 horas:** la respuesta automática funciona dentro de la ventana que abre el cliente. El método de pago pendiente (141006) solo bloquea los mensajes iniciados por el negocio.
4. **Verificación del webhook:** la nueva verificación en Meta **no se observó** (§1). No bloquea la recepción, pero conviene confirmarla otra vez mientras se miran los logs, por ejemplo cambiando temporalmente el token en Meta para forzar el challenge, si se quiere evidencia.
5. **Para volver atrás:**
   - el comercio, apagando `automatic_attention_enabled`;
   - el bot entero, con `BOT_ENABLED=false` y recreando el contenedor.

## 6. HEAD

- Mi Rubro: el commit de este reporte en `origin/feat/recepcionista`.
- Bot: `1f4b2d6`, sin cambios de código.
