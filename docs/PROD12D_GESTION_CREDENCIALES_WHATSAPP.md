# PROD-12D — Gestión operativa de credenciales WhatsApp no disponibles (Mi Rubro)

Rama `feat/recepcionista`. La parte del bot (clasificación, webhook y cierre
de lotes) está en `docs/PROD12D_CREDENCIALES_WHATSAPP_NO_DISPONIBLES.md` del
bot, misma rama.

## 1. Problema

Platform Admin ya mostraba el estado local de cada canal: vencida, revocada,
inválida, evidencia de Meta rechazada, canal desactivado. Lo que faltaba:

- **Rechazos invisibles:** no se veía que el agente estuviera intentando
  operar un canal y recibiendo rechazos. Esos mensajes se descartan, y nada
  lo dejaba registrado.
- **Checklist incompleto:** no avisaba de un vencimiento próximo ni de una
  negativa de Meta cuando la credencial seguía vigente en Mi Rubro.
- **Sin señal única:** no había un indicador único de «requiere
  intervención».

## 2. Qué cambia

- **Registro de rechazos.** `agent_whatsapp_credential` (GET HMAC de 04C)
  llama a `record_credential_refusal(channel, code)` cuando niega la
  credencial de un canal **activo de la instancia autenticada**:
  - **Motivos:** autorización vencida, revocada, inválida, faltante, de otro
    dueño, sin WABA, o token que no se puede descifrar
    (`credential_undecryptable`).
  - **Registro:** auditoría existente (`AccessAuditLog`), acción
    `WHATSAPP_CREDENTIAL_REFUSED`, actor de sistema, entidad
    `agent_channel`. Los detalles son solo código, número, autorización e
    instancia; nunca token, paciente ni mensajes.
  - **Deduplicación:** uno por canal y código cada 15 minutos.
  - **Sin efecto sobre la respuesta:** si el registro falla, solo se loguea
    el tipo de error. Respuesta, códigos y HTTP no cambian.
  - **No se registra** nada para números desconocidos, de otra instancia,
    canales inactivos ni comercios inactivos: ahí Mi Rubro no confirma de
    quién es el canal.
- **Platform Admin** (`GET .../whatsapp-connections/`, campos aditivos por
  canal, contrato v1):
  - **`credential_refusals`:** último rechazo para la credencial actual
    (`last_refused_at`, `code`), de los últimos 7 días; si no hay, `null`.
    Una rotación, revocación o nueva autorización deja afuera los rechazos
    anteriores. Se lee con una sola consulta para todos los canales.
  - **`attention`** (`required`, `reasons`): regla del backend. Un canal
    desactivado no requiere intervención. En uno activo, los motivos son:
    - el `local_status` que impide entregar la credencial o la instancia
      deshabilitada;
    - `meta_verification_rejected`;
    - `agent_requests_refused`;
    - `authorization_expiring_soon` (vence en 7 días o menos).
  - **La lectura sigue sin escribir,** sin descifrar y sin consultar a Meta.
- **Web:**
  - **«Conexiones WhatsApp»:** caja «Requiere intervención» con cada motivo.
    El de rechazos indica el último y aclara que esos mensajes no se guardan
    ni se recuperan. Un motivo desconocido se muestra como «no reconocido».
  - **Checklist «Preparación del agente»:** con la credencial vigente, los
    rechazos al agente o la negativa de Meta la pasan a «Bloqueada», y el
    vencimiento próximo a «Pendiente». Un estado local bloqueante tiene
    prioridad sobre esos motivos.

## 3. Reutilizado / creado / evitado

| Necesidad | Reutilizado |
|---|---|
| Regla de entrega | `channel_credential_problem` (08E1), sin cambios |
| Registro | `AccessAuditLog` con actor `SYSTEM` (como `RECEPTIONIST_CONFIG_UPDATED`) |
| Estados y evidencia | `local_status`, `_verification_block` (10C1/10C2) |
| Pantallas | sección de conexiones (08E2) y checklist (09B), con las mismas queries |

Creado: `record_credential_refusal`, `credential_refusals_by_channel` y
`channel_attention` (en `whatsapp_authorizations.py`), los campos aditivos y
los dos bloques de UI.

Evitado: tablas, columnas, migraciones, notificaciones nuevas, monitoreo
paralelo y llamadas a Meta. La acción no se agrega a `ACTION_CHOICES` para
no generar una migración, igual que `WHATSAPP_CHANNEL_DEACTIVATED` (10C3B).

## 4. Validaciones

- `test_whatsapp_credential_refusals_12d.py` (nuevo, 19 tests):
  - **Registro:**
    - un registro por motivo, sin secretos;
    - faltante, sin WABA y no descifrable;
    - deduplicación y ventana;
    - nada sin identidad, nada en el éxito;
    - un fallo del registro no cambia la respuesta;
    - la rotación vuelve a entregar la credencial.
  - **Platform Admin:**
    - canal listo y canal revocado con rechazos;
    - vencida e inválida;
    - la rotación limpia los rechazos;
    - antigüedad y negativa de Meta;
    - vencimiento próximo e instancia deshabilitada;
    - canal desactivado;
    - aislamiento entre comercios;
    - la lectura no escribe.
- Regresión de las suites de WhatsApp de `apps.leads`: 04B, 04C, 08E1, 10B2,
  10C1, 10C2, 10C3A, 10C3B y 10D3.
- Web:
  - `receptionist-admin-whatsapp` +1 y `receptionist-readiness` +2;
  - admin + reception: 19 archivos, 255/255;
  - `tsc` solo con los 4 errores conocidos de `google-place-autocomplete`;
  - ESLint limpio en los archivos tocados.

No se tocó producción, el comercio 7, `.env` reales, POS, Gestión Comercial
ni Turnos. Sin llamadas a Meta.

## 5. Riesgos residuales

- **Visibilidad solo a demanda:** hay que abrir la ficha del cliente; no hay
  alerta ni notificación al owner ni a plataforma (P1-6 de 12A).
- **Cobertura del registro:** solo cubre lo que pasa por Mi Rubro. Un 401 de
  Meta al enviar no invalida la autorización (P2-9). Los mensajes que nunca
  llegan al bot, por ejemplo con el webhook desuscripto, no dejan rastro.
- **Precisión:** `last_refused_at` tiene una precisión de 15 minutos, por la
  deduplicación. El aviso de vencimiento es fijo en 7 días.
- **Auditoría general:** la acción no está en `ACTION_CHOICES`, así que se
  muestra como código.
