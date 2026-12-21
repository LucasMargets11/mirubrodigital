# PROD-14 PR 3.1: matriz de categorías de datos de WhatsApp (BORRADOR)

> **Borrador interno.**
> - No se publica.
> - No es asesoramiento legal.
> - No fija plazos: los marca como **[DECISIÓN]** (empresarial) o **[LEGAL]** (requiere revisión legal).
> - Mi Rubro todavía no está constituida: no se nombran razón social, CUIT, domicilio ni contratos.
> - Las condiciones de Meta y de OpenAI se marcan **[VERIFICAR]**: no se transcriben ni se suponen.

Alcance:

- Datos que intervienen en la Recepcionista IA por WhatsApp, verificados contra el código de las ramas PR 3.1.
- Mi Rubro: Django, app `leads`.
- Bot: NestJS + Prisma, `agenterecep`.
- Ventas, inventario, facturación y otros módulos quedan **fuera** de esta matriz y de cualquier eliminación vinculada a WhatsApp.

## 1. Matriz

| # | Categoría | Dónde se guarda | Para qué | Entidades | Mecanismo de eliminación hoy | Plazo |
|---|---|---|---|---|---|---|
| 1 | **Contenido de conversaciones con pacientes o clientes** (textos entrantes y salientes, incluidas respuestas de la IA y del equipo) | Bot: `Message.text`, `Conversation`. Mi Rubro: `LeadAgentMessage` (réplica), `LeadStaffMessage.text` | Atender, derivar, mostrar la conversación en el CRM | Comercio (responsable de su relación con el paciente) · Mi Rubro (procesa por cuenta del comercio **[LEGAL]**) · Meta/WhatsApp (transporte) · OpenAI (procesa los textos para generar respuestas **[VERIFICAR] condiciones y retención**) | **No hay borrado programado ni a pedido.** La desconexión los conserva. | **[DECISIÓN] + [LEGAL]** |
| 2 | **Identidad del contacto** (teléfono E.164, nombre de perfil de WhatsApp, nombre declarado) | Bot: `Conversation.phoneNumber`, `patientName`, `whatsappProfileName`, `Lead.phoneE164` y snapshots. Mi Rubro: `Lead` | Identificar la conversación y el lead | Las mismas que la fila 1 | Ninguno automático | **[DECISIÓN] + [LEGAL]** |
| 3 | **Datos del lead y de la derivación** (motivo, urgencia, horario preferido, resumen, estado) | Bot: `Lead`, `LeadHandoffReason`. Mi Rubro: `Lead`, `LeadAgentState`, `LeadActivity`, `LeadNote`, `AppointmentProposal` | Gestión comercial y de turnos | Comercio · Mi Rubro · OpenAI (el resumen y la clasificación los genera la IA) | Ninguno automático | **[DECISIÓN]** |
| 4 | **Notas internas del equipo** | Mi Rubro: `LeadNote` | Coordinación del comercio | Comercio · Mi Rubro | Edición o borrado según los permisos del CRM | **[DECISIÓN]** |
| 5 | **Metadatos de entrega** (wamid, estados, códigos de error) | Bot: `Message.*delivery*`, `HumanMessageDelivery`. Mi Rubro: `LeadStaffMessage` | Confiabilidad y auditoría de envíos | Mi Rubro · Meta | Ninguno automático | **[DECISIÓN]** (técnico, sin contenido sensible) |
| 6 | **Telemetría de IA** (proveedor, modelo, tokens, estado; **sin** prompts, respuestas ni datos del paciente) | Bot: `AIExecutionTelemetry`. Mi Rubro: `AgentAIExecution` | Costos y límites | Mi Rubro | Ninguno automático | **[DECISIÓN]** |
| 7 | **Credenciales de integración** (token de negocio de Meta, cifrado) | Mi Rubro: `WhatsAppAuthorization.encrypted_access_token` | Enviar y recibir por el número del comercio | Mi Rubro · Meta | Se reemplaza por una marca al terminar la desconexión. `purge_whatsapp_signup_secrets` limpia los intentos de alta vencidos. | Implementado (borrado al desconectar) |
| 8 | **Identificadores de la cuenta del comercio** (WABA, phone_number_id, número visible, nombre verificado) | Mi Rubro: `AgentChannel`, `WhatsAppAuthorization`, `WhatsAppEmbeddedSignup` | Operar el canal y aislar comercios | Comercio · Mi Rubro · Meta | Se conservan inactivos al desconectar (auditoría y aislamiento) | **[DECISIÓN]** |
| 9 | **Registros de desconexión, rechazos de credencial y auditoría** | Mi Rubro: `WhatsAppDisconnection`, `WhatsAppCredentialRejection`, audit log | Trazabilidad y seguridad | Mi Rubro | Ninguno | **[DECISIÓN] + [LEGAL]** (evidencia) |
| 10 | **Solicitudes de eliminación de Meta** (digest HMAC del ASID, código, estado, revisor, nota) | Mi Rubro: `MetaDataDeletionRequest` | Responder y rastrear la solicitud | Mi Rubro · Meta | Ninguno (es la evidencia de la solicitud) | **[DECISIÓN] + [LEGAL]** |
| 11 | **Idempotencia técnica** (request_ids recibidos) | Bot: `MirubroInboundRequest` | Evitar dobles efectos | Mi Rubro | **Sí:** se borran fuera de la ventana de deduplicación | Implementado |
| 12 | **Perfil personal de Facebook** | **No se guarda** (verificado: ni el ASID en claro, ni el email, ni el perfil) | — | — | — | — |

## 2. Atención especial: comercios de salud

- En consultorios, centros médicos y odontológicos, las filas 1 a 4 pueden contener **datos de salud** escritos libremente por el paciente: síntomas, diagnósticos, medicación, estudios. El sistema no los clasifica ni los separa: viajan y se guardan como texto común.
- Pasan por un proveedor de IA externo (fila 1). La finalidad, las condiciones de retención y entrenamiento del proveedor y la transferencia internacional requieren **[VERIFICAR] + [LEGAL]** antes de habilitar comercios de salud a escala.
- Hoy no existe:
  - borrado por paciente;
  - plazo de conservación;
  - minimización (por ejemplo, no guardar el texto completo después de cerrar el lead);
  - acceso restringido por rol dentro del comercio a conversaciones de salud.
- Decisiones a tomar **[DECISIÓN] + [LEGAL]**:
  1. ¿Mi Rubro procesa por cuenta del comercio? ¿Qué acuerdo formal lo respalda?
  2. ¿Plazo de conservación de conversaciones después de cerrar el lead y después de la baja del comercio?
  3. ¿Borrado a pedido del paciente? ¿Vía el comercio o directa? ¿Con qué verificación de identidad?
  4. ¿Se avisa al paciente, en el primer mensaje, que lo atiende una IA y que procesa sus datos?
  5. ¿Hay que restringir o deshabilitar la IA para ciertos rubros de salud hasta tener lo anterior?

## 3. Lo que este PR NO hace

- No borra datos.
- No define plazos.
- No publica textos.
- Las solicitudes de eliminación de Meta solo se registran y quedan a revisión manual (ver el documento de cierre, sección 4).
- Un borrado real necesita un procedimiento aprobado que respete esta matriz y no toque ventas, inventario ni facturación.
