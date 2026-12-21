# PROD-14 PR 3.1: cierre de seguridad, desconexión y privacidad

Este documento complementa a `PROD14_PR3_SEGURIDAD_DESCONEXION_PRIVACIDAD_WHATSAPP.md`.

- **Ramas:** `feat/whatsapp-embedded-signup-pr3` (Mi Rubro) y `feat/whatsapp-account-update-forwarding` (bot, `D:\PROJECTS\agenterecep-pr3`). Sin commits.
- **Flags:** nada se habilita. `META_DATA_CALLBACKS_ENABLED` y `WHATSAPP_EMBEDDED_SIGNUP_ENABLED` siguen en `false`.
- **Llamadas reales:** ninguna a Meta, al bot ni a cuentas reales. Todo se probó con dobles.

La matriz de datos y retención está en `PROD14_PR3_1_MATRIZ_DATOS_RETENCION.md`.

---

## 1. Mensajes pendientes después de desconectar

### El riesgo del PR 3

1. Un mensaje del equipo quedaba encolado en Mi Rubro o en el bot durante una desconexión.
2. Mientras tanto, el comercio se reconectaba.
3. El mensaje salía por la conexión nueva, dentro de la ventana de reintentos de 24 h.

### La protección: identidad y generación de la conexión

Se resuelve con `connection_ref`, opaca:

- Es `sha256("mirubro-whatsapp-connection:v1:<canal>:<autorización>")` en hex, 64 caracteres.
- **Cambia** con cada vinculación (una reconexión siempre crea un `AgentChannel` nuevo) y con cada cambio de autorización del canal.
- **No cambia** al rotar el token de la misma autorización.
- No expone ids internos ni secretos.
- Mi Rubro la recalcula para comparar, así que no se guarda una tabla aparte.

| Dónde | Qué se hizo |
|---|---|
| Mi Rubro, al escribir (`enqueue_staff_message`) | El mensaje guarda la `connection_ref` del canal del lead. Si la conexión está **cerrada** (canal inactivo, autorización revocada o invalidada), no se encola: `409 whatsapp_disconnected`. |
| Mi Rubro, al entregar al bot (`deliver_staff_message`) | Antes del HTTP: conexión cerrada → `failed/whatsapp_disconnected`; `connection_ref` distinta → `failed/connection_changed`. La referencia viaja en el comando como 6.ª clave opcional. |
| Mi Rubro, al desconectar | En la misma transacción local, los mensajes `pending` de los leads de ese canal pasan a `failed/whatsapp_disconnected`. Los `delivering` (ya en vuelo hacia el bot) no se tocan. La auditoría registra `staff_messages_canceled`. |
| Bot, al aceptar | `HumanMessageDelivery.connectionRef` guarda la referencia del comando. |
| Bot, al enviar | `sendTextMessage` pide la credencial (contrato v2 con `connection_ref`) justo antes de llamar a Meta. Si no coincide con la del mensaje, no llama a Meta (`connection_changed`). |
| Bot, clasificación | Las fallas de la tabla siguiente terminan el mensaje en el acto, sin los 24 h de reintentos y sin llegar a Meta. Todo lo demás (Mi Rubro caído, credencial vencida o sin configurar) se reintenta acotado, y el pin impide que salga por otra conexión. |

Motivos de descarte del bot:

| Motivo | Causa |
|---|---|
| `authorization_revoked` | Autorización revocada o invalidada |
| `channel_unavailable` | Desconectado, ajeno, reasignado o negocio inactivo |
| `connection_changed` | La conexión actual no es la del mensaje |
| `credential_rejected` | Meta respondió 190, 102, 0 o HTTP 401 |

### Envíos iniciados frente a envíos cancelables

- **Cancelable:**
  - En Mi Rubro: un mensaje `pending`. Se cancela al desconectar o falla en su próximo intento.
  - En el bot: un mensaje sin intento vigente. Muere en su próximo intento, antes de llamar a Meta.
- **Iniciado:**
  - En Mi Rubro: `delivering`.
  - En el bot: la credencial ya se validó y el pedido está en Meta.
  - Termina con la respuesta real. Si Meta lo aceptó, queda aceptado: no se puede retirar.
  - El lease impide que otro worker lo tome dos veces (probado con dos dispatchers concurrentes sobre PostgreSQL).

### Estados auditables

- Mi Rubro: `LeadStaffMessage.status=failed` con `last_error`. Visible en el CRM; la propuesta asociada pasa a `delivery_failed`.
- Bot: `HumanMessageDelivery.deadReason` (enum nuevo) más `Message.deliveryStatus=failed`. Mi Rubro lo recibe por la sincronización existente del lead.

### Compatibilidad y mensajes anteriores a `connection_ref` (cierre 3.1)

- La credencial v2 incluye además `connection_origin` (`embedded_signup` | `assisted`).
- **Mensaje sin `connection_ref`** (escrito antes de 3.1):
  - En un canal asistido o de plataforma: comportamiento anterior.
  - En un canal de **Embedded Signup**: no se puede demostrar que la conexión sea la original. Mi Rubro lo termina como `failed/connection_unverifiable` y el bot como `deadReason=connection_unverifiable`, sin llegar a Meta, en cada intento (incluidos los reintentos).
  - Si el canal original fue desconectado: `whatsapp_disconnected` (el lead sigue atado al canal viejo).
- Con credencial v1 (Mi Rubro anterior): el origen es desconocido y se mantiene el comportamiento anterior. Embedded Signup nunca estuvo habilitado en producción, así que no existen mensajes ES sin referencia.
- Mensaje con referencia y una credencial v1 (sin referencia): falla cerrado (`connection_changed`).
- Un canal sin autorización (asistido antiguo) no lleva referencia. Un canal ES siempre tiene autorización, y por lo tanto referencia.

### Límites del envío ya iniciado (no se retira de Meta)

- **Mi Rubro:** un mensaje en `delivering` ya salió hacia el bot. La desconexión no lo cancela.
- **Bot:** la credencial se resuelve y se compara justo antes del `POST` a Meta. Entre esa comprobación y la respuesta de Meta queda una ventana (milisegundos a segundos, hasta el timeout de la llamada). Si la desconexión ocurre dentro de esa ventana, el mensaje puede salir.
- Un mensaje aceptado por Meta **no puede retirarse**. La UI avisa que los mensajes que ya se estaban enviando podrían terminar de enviarse.
- Dos workers nunca envían el mismo mensaje dos veces (lease, probado con PostgreSQL).
- Ver el orden de despliegue en la sección 6.

## 2. Credenciales inválidas

Códigos verificados en la documentación oficial de Meta el 2026-12-21: Graph API «Handling errors» y Cloud API «Error codes», tabla *Authorization errors*.

| Código | Significado oficial | Tratamiento |
|---|---|---|
| 190 (subcódigos 458, 459, 460, 463, 464, 467, 492) | Token vencido, revocado o inválido (OAuthException) | Categoría `token`: se informa y Mi Rubro **confirma** |
| 102 | Sesión de la API: token vencido, revocado o inválido | `token` |
| 0 | No se pudo autenticar al usuario de la app | `token` |
| 10, 3, 200–299 | Permiso no otorgado o quitado, o capacidad | Categoría `permission`: solo se registra |
| 1, 2, 4, 17, 341, 80007, 130429, 131000, 131016, 131056 | Transitorios o límites | Se reintentan; nunca se informan como rechazo |

Flujo:

1. El bot informa por `POST /api/v1/integrations/agent/whatsapp/credential-rejections/` (HMAC).
   - Envía solo códigos y `connection_ref`.
   - Una vez por conexión y código cada 10 min; sin esperar ni romper el envío.
2. Mi Rubro (`services/whatsapp_credential_rejections.py`) ignora el aviso si el canal está inactivo, si `connection_ref` no es la vigente (conexión anterior) o si la autorización ya no está activa.
3. **Autorización de plataforma:** nunca se invalida por esta vía. Queda `recorded` para el equipo.
4. **Categoría `token`:**
   - Se confirma con `GET /debug_token` (token de app).
   - `is_valid=false` → la autorización pasa a `invalid`. Es el mismo estado que `account_update`, así que el agente deja de recibir la credencial.
   - Válido → `not_confirmed`, sin cambios.
   - Error transitorio → hasta 5 intentos con espera creciente, después `inconclusive`.
5. **Categoría `permission`:** queda `recorded` para el equipo, sin efecto.
6. **Auditoría:** `WHATSAPP_CREDENTIAL_REJECTED_BY_META` y `WHATSAPP_CREDENTIAL_REJECTION_RESOLVED`. Solo códigos.
7. **Resultados tardíos (cierre 3.1):**
   - Antes de llamar a `debug_token` se toma la versión de la credencial (cifrado del token más `updated_at` de la autorización).
   - Al invalidar, bajo los locks Business → autorización → canal → fila del rechazo, se revalidan:
     - la conexión (`connection_ref` vigente y canal activo);
     - la versión de la credencial;
     - que la fila siga siendo de **ese** intento.
   - Si el token rotó o la conexión cambió mientras Meta respondía → `stale` (`credential_rotated` si fue la rotación). Si el lease venció y otro trabajador tomó la fila → `superseded`, sin cerrar ni invalidar nada.

## 3. Desconexión remota: qué es cada cosa

| Efecto | ¿Lo hace Mi Rubro? | Estado |
|---|---|---|
| Desconexión local | Sí, en una transacción: el canal queda inactivo y el agente deja de recibir la credencial | `steps.local = completed` |
| Desuscripción de webhooks | Sí, si es seguro (ver abajo). Corta los avisos de Meta hacia la app; **no revoca permisos** | `steps.webhooks` |
| Revocación de permisos en Meta | **No.** Meta no documenta una API para que el socio revoque el token de integración del comercio (verificado 2026-12-21). | `steps.meta_permissions = not_revoked`, siempre |
| Eliminación local de credenciales | Sí. El token cifrado se reemplaza por una marca al terminar la parte remota. | `steps.credential`: `deleted`, `pending` o `not_owned` (usada por otro canal activo o de plataforma) |

Sobre la revocación en Meta:

- Lo documentado es que un administrador del portfolio puede revocar todos los tokens de un system user propio desde Business settings → Users → System users. Es una acción del comercio que afecta a todas sus apps.
- La UI y los textos dicen explícitamente que los permisos siguen otorgados en la cuenta de Meta y que Mi Rubro no puede quitarlos.

**Concurrencia con una vinculación nueva sobre la misma WABA:**

- La limpieza remota se evalúa y ejecuta bajo `lock_waba`, el mismo lock que toman la vinculación y la reserva de Embedded Signup.
- Si hay un canal activo en la WABA (de cualquier comercio) → `kept_in_use`. No desuscribe.
- **Nuevo en 3.1:** si hay un alta en curso que reservó esa WABA (`exchanged`, `registering`, `registered` o `linked`) → `waba_link_in_progress` y reintento.
  - Si el alta termina, su canal activo mantiene la suscripción.
  - Si falla, la desuscripción procede.
- La suscripción de una vinculación nueva siempre ocurre sobre un canal ya activo. La activación se confirma bajo el mismo lock, así que un reintento viejo nunca retira una suscripción necesaria.
- WABA de plataforma o autorización de plataforma: `not_applicable`. Nunca se desuscribe.
- Canales de otros comercios: solo se leen para decidir `kept_in_use`. Nunca se modifican.

### Credenciales pendientes y escalamiento (cierre 3.1)

- **Escalamiento:**
  - Sin reintento automático restante (8 intentos o error no reintentable) → `escalated_at`, una sola vez la auditoría `WHATSAPP_DISCONNECTION_ESCALATED` y un log de error.
  - Se lista con `manage.py whatsapp_disconnection_escalations list`.
- **Resolución manual** (equipo de plataforma, con nota y auditada):
  - `retry`: reinicia el contador (`WHATSAPP_DISCONNECTION_RETRY_REQUESTED`).
  - `close`: descarta el token y deja `webhook=unconfirmed` (`WHATSAPP_DISCONNECTION_FORCE_CLOSED`).
  - Ninguna llama a Meta ni toca canales.
- **Tope de conservación:** `CREDENTIAL_MAX_PENDING` = 7 días desde la desconexión. Al vencer, el barrido cierra el caso como `unconfirmed` y descarta el token igual. El valor es una **decisión pendiente**, no un plazo legal.
- `unconfirmed` no afirma que Meta haya dejado de enviar avisos ni revoca permisos. Los avisos que lleguen corresponden a un número ya desconectado.

### Retirar permisos en Meta (texto de la UI, verificado 2026-12-21)

- Fuente: documentación oficial de Meta, «Migrating customers off solutions via Meta Business Suite» y «Manage accounts».
- Pasos: Business settings (business.facebook.com/settings) → Messaging accounts → dejar de compartir con la app → WhatsApp accounts → dejar de compartir.
- Meta **no documenta** qué pasa con los tokens ni las suscripciones del socio al dejar de compartir. La UI no lo afirma.

## 4. Solicitudes de eliminación de datos

Antes (PR 3) quedaban `no_linked_data`. Eso afirmaba que no había datos solo porque Mi Rubro no guarda el ASID. Corregido:

| Estado (`status`) | Identificación (`identification`) | Cuándo |
|---|---|---|
| `received` | `pending` | Recién recibida (transitorio, en la misma transacción) |
| `review_pending` | `unidentifiable` | Estado automático: no se puede asociar sola; **no significa ausencia de datos** |
| `no_data_confirmed` | `identified` o `unidentifiable` | Una revisión manual confirmó que no hay datos |
| `deleted` | `identified` | Una revisión registró que la eliminación ya se hizo por el procedimiento aprobado |
| `error` | — | Una revisión registró un problema; un pedido repetido la reabre |

- **Revisión segura:** `manage.py review_meta_data_deletion list|show|resolve`, más `meta_callbacks.record_review`.
  - Solo registra. Exige un usuario del equipo de la plataforma (`is_platform_staff`) y una nota operativa.
  - `deleted` **no se puede registrar** por esta vía: una decisión administrativa no completa una eliminación. Se habilita con el procedimiento operativo aprobado (PR 4).
  - No busca personas ni comercios, no muestra el digest ni la nota.
  - Audita `META_DATA_DELETION_REVIEWED` con `local_effect=record_only`.
- **Repetición:** una solicitud repetida después de una decisión final vuelve a `review_pending`.
- **Sin borrado automático:** nada se borra solo. Ventas, inventario, facturación y módulos ajenos a WhatsApp no forman parte de este flujo.
- **Página pública:**
  - Muestra estado, identificación y fechas, con textos que no prometen ausencia de datos.
  - Para solicitudes pendientes o con error, remite al contacto **ya publicado** en la Política de Privacidad vigente (mirubrodigital@gmail.com), indicando el código.
- **Migración 0021:** pasa las filas `no_linked_data` de 0020 (nunca desplegada) a `review_pending` + `unidentifiable`.

## 5. Aislamiento en base de datos

El borrador de SQL que estaba en esta sección quedó **reemplazado** por el diseño definitivo del PR 3.2 (alternativa A, revisada): `docs/PROD14_PR3_2_AISLAMIENTO_POSTGRESQL.md` (migración `leads/0022_waba_isolation_triggers.py`). Diferencias principales con el borrador:

- Evalúa el estado final de cada fila al confirmar, no `NEW`.
- Además del lock por WABA, toma un lock por número, en orden fijo.
- Cubre las reservas y el canal que un alta convierte en ES.
- Rechaza REPEATABLE READ.
- Valida los datos existentes bajo lock antes de instalar los triggers.

## 6. Webhooks y dependencias entre repositorios

### Revocación con el endpoint de Mi Rubro ausente

- El bot clasifica la respuesta de `account-updates`:
  - Solo `400`, `413` y `422` (contrato rechazado) se descartan, con log de error.
  - Todo lo demás se reintenta: red, timeout, `401`, `403`, `404`, `409`, `429`, `5xx`. El webhook responde `500` y Meta lo reenvía.
- La documentación de Cloud API (Webhooks overview) dice que Meta reintenta con frecuencia decreciente hasta 7 días.
- Mi Rubro aplica los eventos de forma idempotente. Una WABA desconocida devuelve `200 ignored`, nunca `404`.
- El costo: mientras dure la caída, Meta reenvía el lote completo. Los mensajes del lote se deduplican por `wamid`.
- No encontré en la documentación si Meta desactiva el webhook tras fallas repetidas. Por eso la ventana de despliegue tiene que ser corta.

### Orden obligatorio de despliegue

1. **Bot primero.**
   - Acepta la credencial v1 y v2 y el comando de 5 o 6 claves.
   - Reintenta los `account-updates` y no rompe si `credential-rejections` responde `404` (es best-effort; el próximo rechazo vuelve a avisar).
2. **Mi Rubro después.**
   - Migración 0021 (aditiva) y los endpoints `account-updates` y `credential-rejections`.
   - Empieza a enviar la credencial v2 y `connection_ref` en el comando.
3. **Rollback:**
   - Volver atrás Mi Rubro es seguro: el bot nuevo acepta v1. Los mensajes con referencia fallan cerrados en vez de salir por otra conexión.
   - Volver atrás el bot **exige** volver atrás Mi Rubro primero. Un bot viejo rechaza la credencial v2 y el comando de 6 claves (falla cerrado: no envía).

## 7. Decisiones pendientes

1. **Revisar el PR 3.2** (aislamiento en PostgreSQL, sección 5, alternativa A aprobada conceptualmente). Sin una mitigación aceptada, Embedded Signup no se habilita en producción.
2. **Política de retención** por categoría (ver la matriz) y procedimiento de eliminación a pedido. Requiere decisión empresarial y revisión legal.
3. **Procedimiento de revisión de solicitudes de Meta:** quién revisa, cómo se verifica la identidad del solicitante y plazo de respuesta.
4. **Revisión legal** de los textos de privacidad (siguen en borrador).
5. **Marketing Messages API:** quitarla del panel o mantenerla sin uso.
6. **Ventana de despliegue:** coordinar bot → Mi Rubro sin dejar Mi Rubro caído más de lo necesario mientras Meta reintenta.

## 8. Pendiente para PR 4 (no se define en 3.1 ni en 3.2)

- Procedimiento operativo de eliminación (y habilitar `deleted`).
- Verificación de identidad del solicitante.
- Responsable de las solicitudes.
- Retención por categoría (ver la matriz, que sigue siendo un borrador interno).
- Tratamiento de datos de salud.
- Condiciones del proveedor de IA.
- Marketing Messages API.
- Publicación de los textos legales.
- Revisión operativa del tope técnico de 7 días para conservar la credencial de una desconexión sin confirmar (`CREDENTIAL_MAX_PENDING`); no se cambió en 3.1 ni en 3.2.
- Separar el rol de base de la aplicación del dueño de las tablas (ver `PROD14_PR3_2_AISLAMIENTO_POSTGRESQL.md`, sección 4).
