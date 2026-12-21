# PROD-14 PR 3: seguridad, desconexión y privacidad de WhatsApp Embedded Signup

- Rama: `feat/whatsapp-embedded-signup-pr3`, creada desde `5c9d63c`. Sin commit, push, merge ni deploy.
- Banderas: todas siguen apagadas.
  - `WHATSAPP_EMBEDDED_SIGNUP_ENABLED` y `WHATSAPP_COEXISTENCE_ENABLED`, sin cambios.
  - `META_DATA_CALLBACKS_ENABLED` es nueva y queda apagada por defecto.
- Rama del bot: `feat/whatsapp-account-update-forwarding` en `D:\PROJECTS\agenterecep-pr3`, desde `origin/feat/recepcionista` `562c038`. Ver su `docs/PROD14_PR3_ACCOUNT_UPDATE_MIRUBRO.md`.
- Propuesta de privacidad: [PROD14_PR3_PROPUESTA_PRIVACIDAD.md](PROD14_PR3_PROPUESTA_PRIVACIDAD.md).

## 1. Hechos de Meta verificados (2026-12-21) y lo que no se pudo verificar

| Tema | Estado | Consecuencia en el diseño |
|---|---|---|
| Data Deletion Request Callback: POST con `signed_request`; respuesta `{url, confirmation_code}`; página de estado legible; `user_id` es el ID de la app (ASID); HTTPS | Verificado | Implementado tal cual. |
| `signed_request`: `firma.payload` en base64url, HMAC-SHA256 con el App Secret, `algorithm: HMAC-SHA256` | Verificado | Validación estricta con comparación en tiempo constante. |
| Deauthorize Callback: existe | Verificado | Endpoint que valida y audita. |
| Deauthorize Callback: contenido exacto y si se dispara con los tokens de negocio de Embedded Signup | **No encontrado** | No produce efectos: solo se valida y se audita. |
| `account_update`: `PARTNER_REMOVED`, `PARTNER_APP_UNINSTALLED` (con `partner_app_id`), `ACCOUNT_DELETED`, `ACCOUNT_OFFBOARDED`, `ACCOUNT_RECONNECTED`, etc.; la WABA está en `value.waba_info.waba_id` (`entry.id` no es confiable) | Verificado | Solo tres eventos revocan; nada reactiva. |
| `DELETE /{WABA}/subscribed_apps`: corta los webhooks de la app para esa WABA | Verificado | Se usa en la desconexión, nunca si otro canal activo usa la WABA. |
| `POST /{phone}/deregister`: deja el número inutilizable en Cloud API (límite de 10 cada 72 h) | Verificado | **No se usa**: es disruptivo para el comercio. |
| Revocar el token de negocio de Embedded Signup desde la API (`DELETE /me/permissions` o equivalente) | **No encontrado** | No se revoca en Meta. Se descarta el token localmente y se informa `meta_token_revocation: not_available`. |
| Marketing Messages API | Verificado: **no es automática**, es un producto opcional de la configuración de Login for Business | No se usa ni se declara. Ver la propuesta de privacidad. |

## 2. Contratos

### 2.1 Desconexión voluntaria (comercio)

`POST /api/v1/whatsapp/embedded-signup/channels/<channel_id>/disconnect/`

- **Requisitos:** sesión, negocio activo (`X-Business-Id`) y rol dueño o administrador (`require_business_link_actor`, la misma regla que para vincular).
- **Cuerpo:** `{"confirm": true}`. Cualquier otro valor devuelve 400 `confirmation_required`.
- **Respuestas:** 200 si quedó `completed`; 202 si queda `in_progress` o `action_required`. El cuerpo es `WhatsAppDisconnection`:
  ```json
  {"contract_version": 1, "disconnection_id": "…", "channel_id": "…", "display_phone_number": "+54…",
   "status": "in_progress|action_required|completed",
   "webhook": "pending|unsubscribed|kept_in_use|not_applicable|access_lost",
   "attention_paused": true, "error": {"code": "…", "retryable": true} | null,
   "created_at": "…", "completed_at": "…" | null}
  ```
- **Errores:**

  | Código HTTP | Código de error |
  |---|---|
  | 403 | `actor_not_authorized` (además, el 403 de suscripción o rol existente) |
  | 404 | `channel_not_found` (incluye canales de otro negocio) |
  | 409 | `channel_not_active`, `channel_managed_by_team` (vía asistida), `channel_changed_concurrently` |

- **Idempotencia:** repetir el pedido devuelve la misma desconexión y, si no terminó, reintenta el paso remoto.
- `GET /api/v1/whatsapp/embedded-signup/` (readiness) suma `disconnection`, la desconexión más reciente que todavía importa mostrar:
  - si no terminó;
  - durante 24 h después de terminar, salvo que exista un canal activo más nuevo.
- `connection.channels[].status` suma `authorization_revoked`.

### 2.2 `account_update` reenviado por el agente

`POST /api/v1/integrations/agent/whatsapp/account-updates/`

- Firmado con el HMAC del agente, igual que el resto de `integrations/agent/`.
- Cuerpo: `{"contract_version": 1, "events": [{"event": "PARTNER_REMOVED", "waba_id": "…", "partner_app_id": "…" | null}]}`, con un máximo de 50 eventos.
- Respuesta: `{ok, contract_version, applied, ignored, authorizations_invalidated}`.

### 2.3 Callbacks de Meta

Son públicos, con throttle `meta_callbacks` de 60/min, `Cache-Control: no-store`, y devuelven 404 con la bandera apagada.

| Método y ruta | Entrada | Salida |
|---|---|---|
| `POST /api/v1/meta/deauthorize/` | form `signed_request` | `{"ok": true}`, o 400 `invalid_signed_request` |
| `POST /api/v1/meta/data-deletion/` | form `signed_request` | `{"url": "<FRONTEND_URL>/privacidad/eliminacion-de-datos?codigo=XXXXXXXXXXXXXXXX", "confirmation_code": "XXXXXXXXXXXXXXXX"}` |
| `GET /api/v1/meta/data-deletion/<código>/` | código de 16 caracteres hexadecimales | `{confirmation_code, status, explanation, received_at}`, o 404 |

### 2.4 URLs propuestas para cargar en Meta, después del deploy

El host de la API se debe confirmar contra el despliegue real. `django_allowed_hosts` del ejemplo de Terraform incluye `api.mirubro.com` y `www.mirubro.com`.

- Deauthorize Callback URL: `https://api.mirubro.com/api/v1/meta/deauthorize/`
- Data Deletion Request URL: `https://api.mirubro.com/api/v1/meta/data-deletion/`
- Página de estado, la que se devuelve en `url`: `https://www.mirubro.com/privacidad/eliminacion-de-datos?codigo=…`. Requiere `FRONTEND_URL=https://www.mirubro.com`.
- Política de privacidad: `https://www.mirubro.com/privacidad`. Ya existe; sus textos están pendientes de aprobación.
- Webhook de WhatsApp: el del bot, sin cambios. Hay que **agregar la suscripción al campo `account_update`** en el panel de la app.

## 3. Estrategia de desconexión y revocación

Hay dos cosas distintas que no se mezclan:

- **Desconectar de Mi Rubro:** Mi Rubro deja de usar el número.
- **Eliminar una cuenta de WhatsApp Business:** Mi Rubro nunca lo hace. No borra la WABA, el número, los chats ni ningún activo del negocio en Meta.

La desconexión tiene dos pasos.

**Paso local, en una transacción.** Orden de locks: Business → config → `lock_waba` → autorización → canal.

1. Desactiva el canal. Desde ese instante el agente recibe `channel_disabled` en cada pedido de credencial, porque la pide en cada webhook, lote y envío, sin caché.
2. Revoca la autorización **propia** del comercio si ningún otro canal activo la usa, y lo audita (`WHATSAPP_AUTHORIZATION_REVOKED`). Una autorización de plataforma no se toca nunca.
3. Pausa la atención automática si estaba habilitada y no queda otro canal operable (`automatic_attention = paused_by_whatsapp_disconnection`, origen `business`).
4. Cancela las altas de Embedded Signup abiertas del comercio (`channel_disconnected`).
5. Decide el destino del webhook:
   - `not_applicable` si no hay WABA o la autorización es de plataforma (vía asistida compartida);
   - `kept_in_use` si otro canal activo usa esa WABA;
   - `pending` en los demás casos.
6. Crea `WhatsAppDisconnection` y audita `WHATSAPP_CHANNEL_DISCONNECTED`, con `meta_token_revocation: not_available` y `phone_deregistered: false`.

**Paso remoto** (`run_remote_cleanup`). Tiene un lease para que no corra dos veces en paralelo.

- Bajo `lock_waba` vuelve a comprobar que ningún canal activo use la WABA y recién ahí llama a `DELETE /{WABA}/subscribed_apps` con el token del comercio.
  - Si Meta confirma, queda `unsubscribed`.
  - Si el acceso ya no existe (token inválido o vencido, permisos retirados, recurso inexistente), queda `access_lost`, que es terminal: Meta ya no nos envía nada.
- **Fallas transitorias:** reintento con espera de 5 min·2^(n−1), con un tope de 6 h. Lo hace la tarea `leads.retry_whatsapp_disconnections` (cada 5 min, máximo 50 por pasada). Después de 8 intentos automáticos queda `action_required` sin próximo reintento; el comercio puede reintentar y el equipo lo ve.
- **Respuesta no confirmada:** `webhook_subscription_unconfirmed`, reintentable.
- **Token faltante o ilegible:** `action_required`, no reintentable por el comercio; lo termina el equipo.
- **Al terminar:** el token cifrado de la autorización propia revocada se reemplaza por una marca (`disconnected`). No queda una credencial utilizable guardada. Se audita `WHATSAPP_DISCONNECTION_COMPLETED`.

**Reconexión.** El mismo comercio puede volver a conectar el número si todas sus bajas anteriores de ese número fueron desconexiones voluntarias. La historia de otro comercio, o una baja hecha por el equipo, sigue bloqueando, como antes.

**Revocación desde Meta** (`account_update` vía el agente):

- `PARTNER_REMOVED`, `PARTNER_APP_UNINSTALLED` (solo si `partner_app_id` es nuestra app) y `ACCOUNT_DELETED` pasan a `INVALID` las autorizaciones **propias** activas de los canales activos de esa WABA **en esa instancia de agente**.
- El canal muestra «Autorización revocada» y el agente deja de recibir la credencial (`whatsapp_authorization_invalid`).
- Las autorizaciones de plataforma solo se auditan (`platform_authorization_untouched`).
- Ningún evento reactiva nada: después de `ACCOUNT_RECONNECTED`, el comercio vuelve a conectar.

## 4. Eliminación de datos (Meta)

- Mi Rubro **no guarda el ASID** de Facebook (verificado: no aparece en Graph, en la vinculación ni en Embedded Signup). Por eso una solicitud firmada no se puede asociar de forma segura a ningún comercio.
- Tampoco se asocia por identificadores no verificados, como se pidió.
- Comportamiento:
  - Se registra la solicitud por un digest HMAC del `user_id`, nunca el valor en claro, con deduplicación y un contador de repeticiones.
  - Se devuelve un código de confirmación estable y se muestra el estado `no_linked_data`. **Reemplazado en PR 3.1:** ahora queda `review_pending` + `unidentifiable`, con revisión manual auditada (ver `PROD14_PR3_1_CIERRE_SEGURIDAD_DESCONEXION_PRIVACIDAD.md`, sección 4). No poder identificar al solicitante no significa que no haya datos.
  - **No se borra nada.**
  - Se audita `META_DATA_DELETION_REQUESTED`, sin negocio y sin el ASID.
- Categorías y decisión propuesta. **Toda eliminación irreversible queda pendiente de aprobación.**

  | Categoría | Hoy | Propuesta (requiere aprobación) |
  |---|---|---|
  | Credenciales de integración (token de negocio) | Se descartan al terminar la desconexión | Mantener |
  | Datos obtenidos de Meta del canal (WABA, número, nombre verificado, verificación) | Se conservan con el canal inactivo (auditoría y reconexión) | Plazo de retención por definir |
  | Conversaciones y contactos (bot y Mi Rubro) | Se conservan | Política de retención y borrado a pedido del comercio, por definir |
  | Leads | Se conservan (son datos del comercio) | Ídem |
  | Datos del negocio independientes de WhatsApp (ventas, stock, otros módulos) | Nunca se tocan por una solicitud de Meta | Mantener |
  | Registros con obligación de conservación (fiscales, auditoría) | Se conservan | Definir con asesoría legal |

## 5. Aislamiento a nivel base de datos (observación pendiente del PR 1.1)

**Riesgo.** La regla «una WABA vinculada por Embedded Signup es exclusiva del comercio» se aplica bajo `lock_waba` en los servicios y en `AgentChannel.save()`. SQL directo, `update()`, `bulk_create`, fixtures y migraciones no pasan por ahí.

| Alternativa | Cubre | Costo y riesgo |
|---|---|---|
| A. Trigger de Postgres en `leads_agentchannel` (y en `leads_whatsappembeddedsignup`) que repite `embedded_signup_claim` | Toda escritura, de cualquier origen | Lógica duplicada en PL/pgSQL; consultas por fila; tiene que convivir con `lock_waba`; complica fixtures y tests. Migración delicada. |
| B. Columna desnormalizada `link_source` + restricción de exclusión `btree_gist` | Solo pares donde **ambas** filas están aisladas | No cubre un asistido de otro comercio sobre una WABA de Embedded Signup; requiere extensión y backfill. Insuficiente. |
| C. Chequeo detectivo (solo lectura) programado y antes de cada deploy | Detecta cualquier violación ya escrita | No previene; ventana hasta la próxima corrida. Sin migración. |
| D. Permisos de rol en la base (la app sin DDL ni escritura directa fuera del ORM) | Reduce los orígenes posibles | No impide `update()` del ORM; cambio operativo en producción. |

**Implementado en este PR (sin migración):** la alternativa C.

- `waba_isolation_violations()` aplica a cada canal activo **la misma** `embedded_signup_claim` que usan los servicios, así que hay una sola definición de la regla.
- El comando `manage.py check_whatsapp_waba_isolation` es de solo lectura y sale con código 1 si encuentra violaciones.
- Probado contra un bypass con `update()` y contra WABA de plataforma compartida.

**Recomendación (requiere aprobación, no ejecutada):**

- A + C: un trigger `BEFORE INSERT OR UPDATE OF waba_id, phone_number_id, is_active, business_id` que llame a una función SQL equivalente a `embedded_signup_claim` y tome el mismo `pg_advisory_xact_lock`. Así queda un orden de locks compatible.
- Mantener C como control.
- Mientras A no esté aprobada y desplegada, **Embedded Signup no se habilita en producción**, como pidieron. Como mínimo, C tiene que correr antes de habilitarlo y en forma programada.

## 6. Bot y webhooks

- **El bloqueo ya funciona sin cambios en el bot** (verificado): la credencial se vuelve a pedir justo antes de cada POST a Graph, sin caché ni token de respaldo en el entorno. Un 403 `revoked` o `channel_disabled` corta todas las vías de envío: entrante, lote, IA, bienvenida y equipo.
- **Rama del bot:** reenvía `account_update` (sección 2.2). La firma de webhooks de Meta no cambia. Coexistence, history sync y message echoes siguen apagados y fuera de alcance.
- **Brechas pendientes de decisión:**
  1. Los mensajes del equipo encolados se reintentan hasta 24 h. Si el número se reconecta dentro de ese plazo, salen por la conexión nueva.
  2. Los rechazos 190/401 de Meta no se informan a Mi Rubro: solo `account_update` invalida.
  3. Hay una ventana de hasta unos 15 s entre la obtención de la credencial y el POST.

## 7. Cambios de modelo y migración

`leads/migrations/0020_whatsapp_disconnection_meta_callbacks.py` es aditiva: solo crea tablas, índices y restricciones, sin tocar las tablas existentes.

- `WhatsAppDisconnection`:
  - una por canal (OneToOne);
  - restricciones de estados válidos;
  - coherencia: `completed` ⇔ webhook ≠ `pending` y `completed_at` presente;
  - índices por negocio y por reintento.
- `MetaDataDeletionRequest`: código de confirmación único, digest único, estado.

## 8. Frontend

- **Sección WhatsApp de «Mi agente»:**
  - botón «Desconectar de Mi Rubro», solo en canales de Embedded Signup y sin un alta en curso;
  - confirmación con consecuencias explícitas;
  - estados: desconectando, en curso, completada, falta un paso con Meta (con reintento si corresponde), error del pedido, autorización revocada y requiere atención;
  - el estado se actualiza solo: cada 5 s en curso, cada 60 s con acción pendiente, e invalidación después del pedido;
  - un pedido a la vez, sin almacenamiento local.
- **Página pública** `/privacidad/eliminacion-de-datos?codigo=`: `noindex`; valida el formato antes de consultar.
- **Capturas:** `D:\PROJECTS\capturas-prod14-pr3\`, con hojas de contacto de escritorio y móvil, PNG individuales y el HTML fuente.

## 9. Pruebas

Ver el informe final para los números de cada corrida. Todas usan dobles de Meta y recursos locales.
