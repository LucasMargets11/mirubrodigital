# PROD-14 — PR 4.2 — Privacidad, retención y eliminación de datos de la Recepcionista IA

> **Borrador interno.**
> - No se publica.
> - No es asesoramiento legal.
> - No fija plazos definitivos ni habilita purgas automáticas.
> - Mi Rubro todavía no está constituida: no se nombran razón social, CUIT, domicilio ni condiciones contractuales.
>
> Marcas usadas:
> - **[IMPL]** implementado y verificado en código;
> - **[PROP]** propuesta técnica;
> - **[DECISIÓN]** decisión empresarial pendiente;
> - **[LEGAL]** requiere revisión legal;
> - **[PROVEEDOR]** depende de Meta u OpenAI;
> - **[INFRA]** requiere verificar la infraestructura.

**Estado: implementado en local con la revisión acotada de cierre (§11). Commits locales en ambos repositorios (§10); sin push, sin merge, sin despliegue.**

- Todas las banderas están apagadas, incluidas las tres nuevas (por defecto `false`).
- No se ejecutó ninguna eliminación sobre datos reales. No se llamó a Meta real. No se tocó producción.
- Las pruebas y capturas usan solo datos ficticios y bases descartables.
- PR 4.3 no se inició.

## 0. Índice de entregables

| # | Entregable | Dónde |
|---|---|---|
| 1 | Hash del PR 4.1 | §1 |
| 2 | Inventario actualizado | §2 |
| 3 | Matriz de retención | §3 |
| 4 | Diseño del procedimiento de eliminación (A–E) | §4 |
| 5 | Implementación y funciones pendientes de aprobación | §5 |
| 6 | Capturas del Platform Admin | §6 |
| 7 | Pruebas y resultados | §7 |
| 8 | Decisiones empresariales y legales | §8 |
| 9 | Limitaciones y bloqueantes | §9 |
| 10 | Estado de ambos repositorios | §10 |
| 11 | Revisión acotada de cierre: correcciones, matriz de privacidad actualizada, riesgos y requisitos para PR 4.3 | §11 |

---

## 1. Cierre del PR 4.1

- **Commit local `e156cb0`**, en la rama `feat/whatsapp-embedded-signup-pr4` del worktree `D:\PROJECTS\mirubrodigital-embedded-signup`. Sin push.
- Revisión de cierre: ver `docs/PROD14_PR4_1_PREPARACION_OPERATIVA.md`, §11.
  - evaluación parcial explícita (más de 2000 canales);
  - los críticos no quedan ocultos por la espera entre avisos (cooldown);
  - latidos programados separados de los manuales;
  - referencia de inicio verificable;
  - códigos y notas solo para superadmin;
  - notificaciones visibles para los roles autorizados.
- Pruebas del cierre:
  - backend: 79 + 67 OK;
  - frontend: 8 OK;
  - `makemigrations --check`: sin cambios.
- PR 4.2 parte de `e156cb0` (Mi Rubro) y de `50fef6b` (bot, `agenterecep-pr3`). Rama `feat/whatsapp-privacy-deletion-pr4-2` en ambos repositorios.

---

## 2. Inventario de datos (actualiza `PROD14_PR3_1_MATRIZ_DATOS_RETENCION.md`)

Sistemas:
- **MR**: Mi Rubro (Django, app `leads`).
- **Bot**: `agenterecep` (NestJS + Prisma, PostgreSQL propio; sin Redis, colas ni archivos).

Origen de cada fila:
- **Código**: verificado leyendo el código de estas ramas.
- **Infra/Proveedor**: no se puede verificar desde el código.

### 2.1 Categorías

| # | Categoría | Ubicación | Finalidad | Relaciones y dependencias | Acceso | Eliminación hoy (tras PR 4.2) | Origen |
|---|---|---|---|---|---|---|---|
| 1 | **Conversaciones** (texto entrante y saliente, IA y equipo) | Bot: `Conversation`, `Message.text`. MR: `LeadAgentMessage` (réplica), `LeadStaffMessage.text` | Atender, derivar, mostrar en el CRM | Bot: `Message → Conversation` RESTRICT; `Conversation → Lead` CASCADE. MR: mensajes → `Lead` CASCADE | Comercio (CRM, según sus permisos). Plataforma: no se muestra en el Platform Admin | **[IMPL]** por contacto (C) y por comercio (D), con bandera; ver §4 | Código |
| 2 | **Identificadores del contacto** (E.164, nombre de perfil, nombre declarado) | Bot: `Conversation.phoneNumber`, `patientName`, `whatsappProfileName`, `Lead.phoneE164`. MR: `Lead` (teléfono, nombre). **También** `Appointment` (copia de nombre y teléfono) y `Customer` si el comercio lo vinculó | Identificar conversación y lead | `Lead → Customer/Appointment` SET_NULL: borrar el lead no borra turnos ni clientes | Comercio | **[IMPL]** se borra con 1. **No** se borran turnos ni clientes (otros módulos): se informan como dependencia | Código |
| 3 | **Leads, notas, actividad y propuestas de turno** | Bot: `Lead`, `LeadHandoffReason`, `LeadNotification`, `ProposalConfirmation`. MR: `Lead`, `LeadAgentState`, `LeadActivity`, `LeadNote`, `AppointmentProposal`, `ConversationControl`, `TakeoverCommand` | Gestión comercial y de turnos | MR: `AppointmentProposal.staff_message` PROTECT, por eso se borran primero. Sin claves foráneas de otros módulos hacia `leads` | Comercio | **[IMPL]** con 1 | Código |
| 4 | **Credenciales de Meta** (token de negocio cifrado con Fernet) | MR: `WhatsAppAuthorization.encrypted_access_token`; credencial propia de `WhatsAppDisconnection` | Operar el número del comercio | Se descarta al terminar la desconexión o al cumplirse el tope de 7 días | Nadie la ve (solo el proceso) | **[IMPL]** al desconectar (A) + `purge_whatsapp_signup_secrets` | Código |
| 5 | **Mensajes en cola** | Bot: `IntegrationOutbox` (snapshots `lead.sync` de hasta 500 mensajes, reintentos durante 7 días). MR: `LeadStaffMessage` pendientes; Bot: `HumanMessageDelivery` | Entrega confiable | Bot: `Outbox → Lead` CASCADE | Proceso | **[IMPL]** se borran con el lead (bot). En MR, los pendientes se **cancelan**. Si hay envíos en curso, se **impide** la aprobación | Código |
| 6 | **Metadatos de entrega** (wamid, estados, códigos de error) | Bot: `Message.*delivery*`, `HumanMessageDelivery`. MR: `LeadStaffMessage` | Confiabilidad | Cuelgan de los mensajes | Proceso; Platform Admin no | **[IMPL]** con 1. **Logs del bot**: wamid y `errorMessage` de Meta en logs de estado → ver fila 10 | Código / Infra |
| 7 | **Telemetría de IA** (proveedor, modelo, tokens, estado; sin prompts ni datos del paciente) | Bot: `AIExecutionTelemetry` (**sin `businessId`**). MR: `AgentAIExecution` | Costos y límites | No atribuible a un contacto | Plataforma | **Se conserva** (no tiene datos personales). Se informa como dependencia | Código |
| 8 | **Datos enviados al proveedor de IA** | OpenAI Responses API (`gpt-4.1-mini`), **`store: false`** en la única llamada (§11.2) | Generar respuestas | Se envía: nombre que dijo la persona, motivo, urgencia, horario preferido, contexto del comercio, estado y horarios de turnos **sin ids internos**, y los últimos 9 mensajes. **Ya no se envía el teléfono** estructurado | OpenAI | **Ninguno desde Mi Rubro.** Sin `store`, OpenAI no guarda la respuesta para recuperarla; el monitoreo de abuso (hasta 30 días) sigue aplicando: **no es Zero Data Retention** | Código + Proveedor |
| 9 | **Solicitudes de eliminación y auditoría** | MR: `MetaDataDeletionRequest`, `PrivacyRequest` (nuevo), `PrivacyErasureTombstone` (nuevo), `AccessAuditLog`. Bot: `PrivacyErasure` (nuevo), `MirubroInboundRequest` | Evidencia, idempotencia, evitar recreaciones | `PrivacyRequest.meta_request` PROTECT; `parent` PROTECT | Superadmin y operations (lectura); escritura solo superadmin | Se conservan como evidencia **[DECISIÓN]+[LEGAL]**. El teléfono cifrado de la solicitud se descarta al completar. `MirubroInboundRequest` se purga fuera de la ventana de deduplicación **[IMPL]** | Código |
| 10 | **Logs operativos** | Salida estándar de Django y del bot (contenedores) | Diagnóstico | Bot: wamid y error de Meta en logs de entrega. Los nuevos logs de privacidad no incluyen teléfono ni contenido | Infra | **Desconocido** | Infra |
| 11 | **Cachés** | MR: Redis (Celery y caché). Bot: sin caché | Colas y throttling | No se guardan conversaciones en caché (verificado en `leads`) | Infra | Expiración propia | Código / Infra |
| 12 | **Copias de seguridad** | `pg_dump` completo desde la infraestructura de Mi Rubro | Recuperación | Contienen todo lo anterior | Infra | **No hay borrado selectivo.** Retención **[INFRA]** | Infra |
| 13 | **Copias en Meta** | WhatsApp Cloud API | Entrega | — | Meta | No hay endpoint para borrar mensajes. Solo se pueden borrar medios con `DELETE /<MEDIA_ID>` (ver §5.4) | Proveedor |

### 2.2 Verificado en código vs. pendiente

**Verificado en código:**
- relaciones y cascadas de las filas 1, 2, 3 y 5;
- qué se envía a OpenAI (fila 8): `store: false`, sin teléfono estructurado ni ids internos (§11.2);
- que ningún otro módulo de Mi Rubro tiene claves foráneas hacia `leads`;
- que un `lead.sync` tardío podía recrear datos borrados: **resuelto** con la marca anti-recreación (§4.4);
- que `AIExecutionTelemetry` no tiene `businessId` ni datos del paciente.

**Requiere infraestructura o proveedor:**
- retención y destino de logs **[INFRA]**;
- retención de backups y quién accede **[INFRA]**;
- Sentry u otro APM, si existe **[INFRA]**;
- exposición del Django admin en producción **[INFRA]**;
- configuración real de la cuenta de OpenAI: ZDR, residencia, BAA **[PROVEEDOR]**;
- almacenamiento local o «No Storage» del número en Meta **[PROVEEDOR]**.

---

## 3. Matriz de retención (opciones, no plazos definitivos)

| Categoría | Implementado hoy (técnico) | Opciones propuestas **[PROP]** | Decisión pendiente | Legal | Proveedor |
|---|---|---|---|---|---|
| Conversaciones (bot y MR) | Sin plazo; borrado a pedido (C/D) | (a) conservar mientras el comercio esté activo; (b) X meses después de cerrar el lead; (c) minimizar: borrar el texto y conservar el resumen | **[DECISIÓN]** | **[LEGAL]** (datos de salud) | — |
| Identificadores del contacto | Ídem | Igual que las conversaciones | **[DECISIÓN]** | **[LEGAL]** | — |
| Leads, notas, propuestas | Ídem | Igual, o plazo comercial más largo para leads sin contenido clínico | **[DECISIÓN]** | — | — |
| Credenciales de Meta | Descarte al terminar la desconexión; **tope de 7 días** (`CREDENTIAL_MAX_PENDING`) | Mantener 7 días (ver evaluación debajo) | Confirmar | — | — |
| Mensajes en cola (outbox) | Reintentos 7 días; se borran con el lead | Purga técnica de entregados > N días **[PROP]** | **[DECISIÓN]** técnica | — | — |
| Metadatos de entrega | Sin plazo | Igual que la conversación a la que pertenecen | **[DECISIÓN]** | — | — |
| Telemetría de IA | Sin plazo | 12–24 meses agregados (costos) | **[DECISIÓN]** | — | — |
| Datos enviados a la IA | **`store: false` [IMPL]**; sin teléfono estructurado [IMPL]. Monitoreo de abuso del proveedor: hasta 30 días | ZDR o MAM si se aprueban | **[DECISIÓN]** (ZDR/MAM) | **[LEGAL]** (transferencia internacional) | **[PROVEEDOR]** |
| Solicitudes y auditoría | Sin plazo; el teléfono cifrado se descarta al completar | Conservar la evidencia sin datos personales durante el plazo de prescripción aplicable | **[DECISIÓN]** | **[LEGAL]** | — |
| Marcas anti-recreación | Sin plazo (contienen solo un digest HMAC) | Conservar mientras exista el canal del comercio | **[DECISIÓN]** | — | — |
| Logs | Desconocido | 14–30 días, sin contenido | **[DECISIÓN]** | — | **[INFRA]** |
| Backups | Desconocido | Rotación fija (por ejemplo, 30 días), documentada; lo borrado reaparece solo al restaurar, y se vuelve a borrar | **[DECISIÓN]** | **[LEGAL]** | **[INFRA]** |
| Copias en Meta | Máximo 30 días (documentado por Meta) | Evaluar «No Storage» (1 hora) para comercios de salud | **[DECISIÓN]** | — | **[PROVEEDOR]** |

**Evaluación del tope de 7 días para credenciales pendientes de eliminación** (`apps/leads/services/whatsapp_disconnection.py:77`):
- **Cuenta desde la desconexión.** Un reintento manual no lo extiende (verificado en PR 4.1).
- **A favor de 7 días:**
  - cubre un fin de semana largo más el escalamiento manual;
  - coincide con la ventana de reintentos de webhooks de Meta (7 días);
  - el token sigue cifrado y nadie lo ve.
- **En contra:** es una credencial con permisos sobre la WABA del comercio; cuanto menos tiempo exista, menor es la exposición.
- **Decisión aprobada:** se mantiene 7 días como máximo técnico. No se cambió el valor.

**Sin purgas automáticas:** este PR no programa ninguna tarea de borrado de datos personales. Todo borrado es una solicitud revisada y aprobada (§4).

---

## 4. Diseño del procedimiento de eliminación

### 4.1 Tipos de solicitud

| | Tipo | Estado en PR 4.2 | Alcance |
|---|---|---|---|
| **A** | Desconexión de WhatsApp | Ya existía (PR 3/3.1). Sin cambios | Descarta la credencial y desuscribe la app de la WABA. **No borra** conversaciones, leads ni contactos |
| **B** | Solicitud de Meta/Facebook (callback) | **[IMPL]** seguimiento (`meta_data_deletion`) | **Sin alcance propio**: el `user_id` firmado identifica a un usuario de Facebook de la app, **no** a un contacto de WhatsApp ni a un comercio (lo confirma la documentación de Meta, §5.4). Solo se borra a través de solicitudes C asociadas, cada una con su propia verificación. **Nunca se completa sola**: se resuelve (`scope_resolved`) por decisión explícita, sin declarar cumplimiento ante Meta ni cambiar su estado público (§11.6) |
| **C** | Datos de un contacto o paciente | **[IMPL]** (`contact_data_deletion`) | Un comercio + un número E.164. Ambos sistemas |
| **D** | Datos de la Recepcionista IA de un comercio | **[IMPL]** (`receptionist_data_deletion`) | Todo lo de la Recepcionista IA de **un** comercio. Exige canal desconectado y atención automática apagada |
| **E** | Cierre total del comercio | **Solo documentado** (§4.7) | No implementado |

### 4.2 Identidad y titularidad

Cada solicitud registra:
- **solicitante** (`requester_type`): titular, dueño, personal, usuario de Meta, sin determinar;
- **tipo**, **canal de recepción**, **comercio** (solo después de verificar);
- **método de verificación y base de autoridad** (tabla cerrada por tipo);
- **identificadores verificados**: el número se guarda cifrado; el digest HMAC se usa para buscar; se muestran solo los últimos 4;
- **referencia a la evidencia**: un ticket o expediente, 1 a 64 caracteres, sin datos personales;
- **quién revisó y cuándo**.

| Tipo | Método | Autoridad |
|---|---|---|
| C | `contact_same_whatsapp_number`: el comercio confirma que el pedido llegó desde el mismo número | titular |
| C | `contact_identity_document_reviewed`: documento revisado fuera del sistema | titular |
| C | `legal_representative_document_reviewed` | representante legal |
| C | `business_owner_verified`: **se comprueba en la base** que el usuario es dueño activo de **ese** comercio | responsable del comercio |
| D | `business_owner_verified` | responsable del comercio |
| B | `meta_signed_request` | usuario de Facebook (sin alcance) |

**Reglas, verificadas por pruebas:**
- Una decisión «insuficiente» deja la solicitud pendiente. Nunca se avanza por nombre, teléfono declarado ni coincidencias parciales.
- Una vez verificados, el comercio y el contacto no se cambian.
- Toda búsqueda y todo borrado se acotan a `business_ref`. No hay búsquedas entre comercios: el mismo número en otro comercio no se toca.
- No hay solicitudes abiertas duplicadas para el mismo alcance.

### 4.3 Flujo coordinado

```
recepción → revisión de identidad → identificación del alcance → simulación (dry-run)
   → aprobación (ligada a la huella) → ejecución controlada (bandera) → verificación
   → completada (C/D) | parcial (reintentable) | rechazada | cerrada sin datos | alcance resuelto (B)
```

| Estado | Significado |
|---|---|
| `received` / `review_pending` | Registrada; falta verificar o la evidencia fue insuficiente |
| `identity_verified` | Alcance fijo; se puede simular |
| `dry_run_ready` | Simulación hecha: categorías, conteos, dependencias, impedimentos y lo que queda fuera. **Sin contenido** |
| `approved` | Aprobada sobre la huella (sha256) de la simulación; vence a las 24 h |
| `executing` | En curso |
| `partially_completed` | Un paso falló o la verificación no dio cero. **Nunca se muestra como completada** |
| `completed` | Solo C y D. «Eliminación verificada (Recepcionista IA)»: ambos pasos terminados **y** verificación en cero en ambos sistemas (restricción en la base: exige `verified_at`). `verification.result` separa lo verificado de lo conservado y lo que queda fuera (§11.7) |
| `rejected` / `closed_no_data` | «Sin datos» solo con una simulación completa (ambos sistemas) en cero. Una B no se cierra «sin datos» |
| `scope_resolved` | Solo B: alcance revisado, todas las hijas cerradas sin errores parciales, revisión de datos de plataforma registrada. **No** declara cumplimiento ante Meta |

- **Simulación:** corte = ahora. La ejecución no toca nada posterior al corte.
  - Si el sistema del bot no se pudo consultar, se registra el impedimento `agent_not_checked` o `agent_error`, y no se puede aprobar.
- **Impedimentos:**
  - mensajes del equipo en envío;
  - comandos de toma de control pendientes;
  - en D: canal activo, atención automática encendida, desconexión en curso.
- **Cambio significativo = nueva revisión:** la huella liga la aprobación a solicitud, tipo, comercio, contacto, corte, **identidad de cada registro** y sus relaciones (no a cantidades). Si algo cambió (aunque las cantidades sean iguales), o el bot informa registros posteriores al corte, se anula la aprobación con `data_changed`: vuelve a `identity_verified` si no se ejecutó nada, o queda parcial sin aprobación si una parte ya se ejecutó. En ambos casos exige nueva simulación y aprobación (§11.3).

### 4.4 Coordinación entre ambos repositorios

**Orden de ejecución:**
1. Marca anti-recreación en MR (`PrivacyErasureTombstone`: comercio, digest del contacto o comercio entero, corte, ids externos borrados).
2. Bot: `POST /integrations/mirubro/privacy/erasures` con `mode=execute`.
3. MR: transacción local, en este orden: propuestas → leads (cascada) → controles.
4. Verificación con `mode=dry_run` en el bot y conteo local.

**Propiedades:**
- **Idempotencia:** una `execution_key` nueva por aprobación, **ligada al alcance aprobado** (comercio, tipo, contacto, corte y huella esperada). El bot guarda `PrivacyErasure` con esa huella; la misma clave con el mismo alcance devuelve `duplicate`, con cualquier otro parámetro recibe `execution_key_conflict`.
- **Reintentos seguros:** `partially_completed` se reintenta con la misma clave. Los pasos ya hechos no se repiten. Un intento interrumpido (`executing`) se retoma al vencer su arrendamiento (10 min); el resultado local se registra en la misma transacción que el borrado (§11.4).
- **Errores parciales:** cada paso registra `done` o `failed` con su código. Una falla del bot no impide borrar en MR, porque la marca ya evita la recreación. La solicitud queda parcial y visible como «requiere intervención».
- **Aislamiento estricto:** el bot filtra por `Conversation.businessId` y por wa_id. Las filas legadas sin `businessId` nunca entran en el alcance. MR filtra por `business_ref`.
- **Mensajes y tareas pendientes:** el outbox del bot se borra con el lead (cascada), así que no queda ningún `lead.sync` pendiente con datos borrados. En MR, los pendientes se cancelan; los que están en envío impiden la aprobación.
- **Replicación y eventos tardíos:** el receptor de MR aplica la marca **dentro de su transacción**, con un candado compartido por comercio que se serializa con la escritura de la marca (§11.5). Responde 409 `contact_erased` para un lead borrado o un episodio abierto antes del corte, y descarta los mensajes anteriores al corte. Lo posterior se acepta como datos nuevos (el contacto volvió a escribir).
- **409 en el bot:** el outbox lo envía a dead-letter sin reintentar, así que no hay un bucle de reenvíos.
- **Sin promesas sin mecanismo:** la simulación lista siempre lo que queda fuera: `meta_whatsapp`, `ai_provider`, `database_backups`, `operational_logs`.

**Autenticación MR → bot:** HMAC v1 existente (`X-Mirubro-*`, credencial AGENT_TAKEOVER).
- En el bot: guardas `PrivacyEnabledGuard` + `MirubroInboundGuard`.
- La ejecución exige además `MIRUBRO_PRIVACY_ERASURE_EXECUTION_ENABLED`.
- La validación de entorno impide que privacidad quede activa sin takeover, o la ejecución sin privacidad.

### 4.5 Banderas (todas apagadas por defecto)

| Sistema | Bandera | Efecto apagada |
|---|---|---|
| MR | `WHATSAPP_PRIVACY_REMOTE_ENABLED` | No se llama al bot. La simulación queda incompleta y no se puede aprobar |
| MR | `WHATSAPP_PRIVACY_DELETION_EXECUTION_ENABLED` | `execute` → 403 `execution_disabled`. Botón deshabilitado con explicación |
| Bot | `MIRUBRO_PRIVACY_ENABLED` | Endpoint → 403 `privacy_disabled` |
| Bot | `MIRUBRO_PRIVACY_ERASURE_EXECUTION_ENABLED` | `mode=execute` → 403 `erasure_execution_disabled` |

### 4.6 Platform Admin (pestaña «Eliminación de datos» de /admin/whatsapp)

- **Lectura** (superadmin y operations, `no-store`):
  - lista con filtros: abiertas, requieren intervención, cerradas, todas, y tipo;
  - detalle con identidad, simulación, aprobación, ejecución por sistema y verificación.
- **Operaciones** (solo superadmin, `confirm: true`, auditadas, con límite de frecuencia):
  - registrar y asociar a un aviso de Meta;
  - revisar identidad;
  - simular;
  - aprobar;
  - ejecutar o reintentar: además exige escribir `ELIMINAR`;
  - cerrar o rechazar;
  - resolver el alcance de un aviso de Meta (`resolve-meta`): no declara cumplimiento ante Meta.
- **Nunca se exponen:** tokens, conversaciones, datos clínicos, credenciales ni el teléfono (solo `•••• 1234`). Los códigos de Meta se muestran enmascarados salvo a superadmin (regla de PR 4.1).
- **Auditoría** (`WHATSAPP_PRIVACY_*`): tipo, estado, conteos, códigos. Las pruebas verifican que no incluya datos personales.
- Nueva señal en el resumen: `whatsapp.privacy_partial_execution`, que lleva a esta pestaña.
- La lista de avisos de Meta muestra si ya tienen una solicitud registrada, y refleja la bandera en `effective_deletion_available`.

### 4.7 E — Cierre total del comercio (solo diseño, NO implementado)

Requisitos previos:
- A (desconexión) completada;
- solicitud D completada;
- decisión sobre facturación, ventas e inventario, que son **otros módulos** y tienen obligaciones de conservación propias **[LEGAL]**.

Pasos propuestos:
1. Baja de la suscripción.
2. Exportación para el comercio, si se decide **[DECISIÓN]**.
3. D.
4. Borrado o anonimización de usuarios y miembros.
5. Conservación de la evidencia fiscal según la ley.
6. Marca final.

Abierto: qué pasa con turnos, clientes y comprobantes, que tienen copias de datos de pacientes en otros módulos. **Requiere decisión empresarial y legal antes de cualquier implementación.**

---

## 5. Implementación y funciones pendientes de aprobación

### 5.1 Mi Rubro (worktree `mirubrodigital-embedded-signup`)

**Modelos y migración:**
- `PrivacyRequest` y `PrivacyErasureTombstone` en `apps/leads/models.py`, con restricciones de base: estados válidos, «completada» exige verificación, unicidad de solicitudes abiertas por alcance.
- Migración `0023_pr4_2_privacy_requests`.

**Archivos nuevos:**
- `apps/leads/services/privacy_requests.py`: servicio con identidad, inventario, simulación, aprobación, ejecución, verificación, cierre y resolución del aviso de Meta.
- `apps/leads/privacy_client.py`: cliente HMAC hacia el bot; con la bandera apagada no hace la llamada.
- `apps/leads/privacy_request_views.py`: vistas del Platform Admin. Las rutas están en `apps/accounts/platform_admin_urls.py`.

**Cambios en archivos existentes:**
- `apps/leads/services/receiver.py`: aplica la marca anti-recreación.
- `apps/leads/errors.py`: nuevo error `contact_erased` (409).
- `whatsapp_operations.py` / `whatsapp_ops_alerts.py`: nueva señal, claves de auditoría seguras, enlace de cada aviso con su solicitud.
- `config/settings.py`: dos banderas nuevas, en `false`.

**Frontend:**
- nuevo panel `apps/web/src/app/admin/whatsapp/privacy-requests-panel.tsx`;
- cambios en `page.tsx` y `whatsapp-ops-content.tsx`;
- tipos y llamadas nuevos en `lib/admin/whatsapp.ts`.

### 5.2 Bot (`agenterecep-pr3`)

- Módulo nuevo `src/modules/mirubro-privacy/`:
  - controlador `POST integrations/mirubro/privacy/erasures`;
  - guarda de bandera;
  - `scanPrivacyScope`: conteos y huella de identidad (`scope_digest`) hasta el corte, y registros posteriores al corte;
  - `executePrivacyErasure`: una transacción con candado por clave, bloqueo `FOR UPDATE`, comparación con la huella aprobada (`data_changed`), borrado de `Message` y luego `Conversation` (cascada a `Lead`, outbox, entregas, motivos, avisos y confirmaciones), y registro en `PrivacyErasure`.
- `openai.service.ts`: `store: false`; sin teléfono estructurado ni ids internos en la entrada del modelo (§11.2).
- Modelo `PrivacyErasure` y migración `20261222120000_privacy_erasure` (con CHECK de alcance).
- Configuración y validación de entorno: dos banderas nuevas y sus dependencias.
- Logs sin teléfono ni contenido.

### 5.3 Pendiente de aprobación (no habilitado)

1. Encender las banderas en algún entorno: primero staging, con datos ficticios.
2. Ejecución destructiva real: requiere tu aprobación, staging previo y la revisión legal de §8.
3. ~~`store: false`~~: **aplicado** en la revisión de cierre (§11.2).
4. Endpoint para que el comercio inicie C desde su panel: no incluido (decisión: solo Platform Admin por ahora).
5. Purgas por plazo: no incluidas, hasta que se decidan los plazos (§3).
6. E (cierre total): solo diseño.

### 5.4 Datos de salud y proveedores de IA

**Qué recibe, persiste y transmite el bot** (verificado en código):
- **Recibe** de Meta: texto del paciente (puede incluir síntomas, medicación y estudios), número y nombre de perfil.
- **Persiste:**
  - Bot: `Conversation`, `Message`, `Lead` (motivo, urgencia, resumen generado por la IA);
  - MR: réplica y notas.
- **Transmite a OpenAI** (Responses API, `gpt-4.1-mini`):
  - instrucciones;
  - contexto del comercio;
  - nombre que dijo la persona, motivo, urgencia y horario preferido (**ya no el teléfono**);
  - estado y horarios de propuesta o turno, **sin ids internos**;
  - los últimos 9 mensajes (texto libre: puede contener teléfonos u otros datos que la persona escriba);
  - **`store: false`** (§11.2).

**Documentación oficial consultada** (2026-12-21). Se distingue lo que aplica a todos los clientes de lo que depende de la cuenta.

| Tema | Términos generales (aplican a todo cliente de la API) | Depende de la cuenta o contrato — **no verificable sin acceso** |
|---|---|---|
| `store` en Responses | Por defecto `true`: la respuesta se guarda **30 días** y puede borrarse con `DELETE /v1/responses/{id}` ([referencia](https://developers.openai.com/api/reference/resources/responses/methods/create.md), [estado de conversación](https://developers.openai.com/api/docs/guides/conversation-state)) | — |
| Monitoreo de abuso | Hasta 30 días ([your-data](https://developers.openai.com/api/docs/guides/your-data), [enterprise-privacy](https://openai.com/enterprise-privacy/)). La página no dice que `store:false` lo acorte | ZDR o Modified Abuse Monitoring: requieren aprobación de OpenAI |
| Entrenamiento | La API no entrena con los datos salvo opt-in explícito | — |
| ZDR | Con ZDR, `store` se trata siempre como `false`. `/v1/responses` es elegible con limitaciones | Si la organización tiene ZDR: **desconocido** |
| Residencia | Regiones documentadas. **Argentina no figura** ([data-residency](https://developers.openai.com/api/docs/guides/data-residency)) | Se elige por proyecto, al crearlo |
| Salud | Las políticas de uso exigen revisión humana en acciones de alto impacto en salud y profesional habilitado para consejo médico ([usage-policies](https://openai.com/policies/usage-policies/)) | BAA disponible para orgs elegibles ([BAA](https://help.openai.com/en/articles/8660679-how-can-i-get-a-business-associate-agreement-baa-with-openai)). HIPAA es un marco de EE. UU.: su relevancia en Argentina es **[LEGAL]** |
| Meta: retención Cloud API | Mensajes: máximo 30 días; medios: 30 días; identificadores de usuario: hasta 30 días desde el último estado ([data-privacy](https://developers.facebook.com/documentation/business-messaging/whatsapp/data-privacy-and-security)) | Almacenamiento local por número: **Argentina no está en la lista**. «No Storage» (1 h) se activa antes del registro del número ([no-storage](https://developers.facebook.com/documentation/business-messaging/whatsapp/no-storage.md)) |
| Meta: borrar mensajes | Solo medios: `DELETE /<MEDIA_ID>`. **No hay endpoint documentado para borrar mensajes** | — |
| Meta: callback de borrado | `user_id` = ID de usuario de Facebook acotado a la app. La página no menciona WhatsApp ([callback](https://developers.facebook.com/documentation/development/create-an-app/app-dashboard/data-deletion-callback.md)) | — |
| Meta: términos | Platform Terms §3.d: borrar los datos de la plataforma cuando el usuario lo pide o ya no se necesitan. Cloud API: Meta borra en 90 días tras dejar de usar el servicio ([terms](https://developers.facebook.com/terms/)) | Contratos firmados por la empresa: no existen todavía |

**Alternativas de minimización:**
1. **`store: false`**: **aplicado** (§11.2).
2. **No enviar el teléfono** al modelo: **aplicado** (§11.2).
3. Reducir la ventana de 9 mensajes, o resumir.
4. ZDR o Modified Abuse Monitoring con OpenAI (gestión comercial).
5. «No Storage» de Meta para números de comercios de salud (requiere registrar el número con esa opción).
6. Plazo de conservación del texto completo tras cerrar el lead (§3).
7. Aviso al paciente en el primer mensaje: lo atiende una IA y se tratan sus datos **[LEGAL]**.

---

## 6. Capturas del Platform Admin

Ubicación: `D:\PROJECTS\capturas-prod14-pr4-2\`. Regeneradas el 2026-12-22 en la revisión de cierre. Las de la ronda anterior se movieron a `_anterior-2026-12-21\`.

**Entorno:**
- base local descartable `mirubro_shots`, con comercios y números ficticios (serie 555);
- el servidor de capturas corre con **todas las banderas apagadas**: por eso se ve el aviso «ejecución deshabilitada» y el reintento bloqueado.

**Origen de cada estado: todos son de ejecución real; ninguno fue cargado a mano.**
- Cada solicitud recorrió el servicio real de Mi Rubro sobre datos ficticios: identidad, simulación, aprobación, ejecución, verificación y resolución de B.
- El bot fue un **agente simulado en proceso**, con el mismo contrato: huella, clave ligada al alcance y `data_changed`.
- Las banderas se encendieron solo dentro del proceso de carga (`override_settings`). Script: `seed_privacy2.py`, en el scratchpad de la sesión.
- La falla parcial es un 503 del agente simulado.
- Las fechas son coherentes: todo ocurrió en el mismo minuto.

| Archivo | Qué muestra | Origen |
|---|---|---|
| `01-lista-solicitudes.jpg` | Lista con todos los estados, incluidas las etiquetas nuevas «Eliminación verificada (Recepcionista IA)» y «Alcance resuelto · sin declarar cumplimiento ante Meta» | Ejecución real |
| `02-simulacion-lista.jpg` | Simulación con corte, conteos por sistema, dependencias, lo que queda fuera y la huella | Ejecución real |
| `03-parcial-ejecucion-verificacion.jpg` | Bot `http_503` y Mi Rubro eliminado; verificación con datos restantes en el bot; «no se declara completada»; reintento bloqueado por bandera | Ejecución real |
| `04-eliminacion-verificada-resultado.jpg` | Resultado separado: verificado, conservado en otros módulos, fuera de control, pendiente de expiración, revisión adicional; «no equivale a todos los datos personales eliminados» | Ejecución real |
| `05-aviso-meta-alcance-resuelto.jpg` | B resuelta con su hija verificada; datos de plataforma revisados; no declara cumplimiento ni cambia el estado público | Ejecución real |
| `06-recepcionista-impedimentos.jpg` | D: dueño verificado en la base; impedimentos (canal activo, atención automática) | Ejecución real |
| `07-revision-identidad.jpg` | Formulario de revisión de identidad y autoridad | Ejecución real |
| `08-movil-filtro-tipo.jpg` | Vista móvil (375 px): el filtro «Tipo» ya no desborda (ancho de scroll = viewport) | Ejecución real |

---

## 7. Pruebas y resultados

Todas con datos ficticios y bases descartables (contenedores locales: `es-pg` / `test_mirubro_b`, y `privacy-bot-pg-test`).

**Mi Rubro — `apps.leads.tests.test_privacy_requests_pr4_2` — 47 OK** (revisión de cierre; incluye 5 pruebas de concurrencia con hilos sobre PostgreSQL real, 6 de huella, 7 de interrupción y las de B rehechas).

| Cobertura pedida | Prueba(s) |
|---|---|
| Aislamiento entre comercios | El mismo paciente en el comercio B y otro contacto del comercio A quedan intactos (MR y bot) |
| Identidad no verificable | Una decisión «insuficiente» deja la solicitud pendiente; métodos y autoridades fuera de tabla rechazados; dueño no activo rechazado |
| Duplicados | Solicitud abierta duplicada por contacto, por comercio y por aviso de Meta |
| Accesos no autorizados | support y anónimo → 403; operations lee pero no opera |
| Dry-run no destructivo | Conteos sin cambios en los datos; sin contenido en la respuesta |
| Ejecución sintética | Borrado completo en ambos sistemas con el bot simulado (`FakeAgent`) |
| Fallas parciales | El bot falla → parcial, con la marca puesta; el reintento completa |
| Reintentos e idempotencia | Misma `execution_key`; una solicitud completada no se re-ejecuta |
| Mensajes tardíos | `lead.sync` viejo → 409; episodio previo al corte con otro id → 409; mensajes posteriores aceptados sin los viejos |
| Datos cambiados | Un cambio tras la aprobación → `data_changed` y nueva revisión |
| Módulos ajenos | Cliente y turno conservados |
| Auditoría sin datos sensibles | Ni el teléfono ni el texto aparecen en `AccessAuditLog` |
| No completar sin verificación | Restricción en la base + verificación con resto ≠ 0 → parcial |
| Banderas apagadas | Ejecución → 403; sin llamada remota; simulación con impedimento |
| Meta (B) | Sin alcance propio; una hija completada **no** resuelve el aviso; resolución con requisitos; B nunca `completed` ni «sin datos» |
| Huella con iguales cantidades | Mensaje reemplazado, cliente vinculado, registros del bot cambiados → `data_changed` |
| Concurrencia (PostgreSQL) | Doble ejecución, C contra D, `lead.sync` durante la ejecución, evento durante la marca, envío que empieza tras aprobar |
| Interrupciones | Caída tras el bot o tras el borrado local; arrendamiento; intento reemplazado sin resultado |

**Bot:**

| Suite | Resultado |
|---|---|
| Unitarias completas (incluye `store:false`, minimización y controlador con huella) | **1530 OK**, 226 omitidas (las pg); 58 suites OK |
| Todas las suites PostgreSQL (base descartable), incluidas 9 de privacidad | **226/226 OK** (12 suites) |
| Migración: aplicar, revertir (drop + registro) y reaplicar en base descartable | OK |
| `tsc` | sin errores |

**Frontend:**

| Suite | Resultado |
|---|---|
| `whatsapp-ops-content.test.tsx` + `privacy-requests-panel.test.tsx` | 16/16 |
| `tsc` en las rutas tocadas | sin errores |

**Regresiones de Mi Rubro y `makemigrations --check`:** ver §7.1.

### 7.1 Regresiones

| Suite | Resultado |
|---|---|
| Mi Rubro — receptor (`test_receiver_api`), takeover, desconexión 14, operaciones PR 4.1, propuestas de turno (2), derivación, PR 3.1, aislamiento PR 3.2 + versiones de regla, Embedded Signup 14, notificaciones del Platform Admin | **542 OK** |
| `makemigrations --check --dry-run` | «No changes detected» |
| Migración `leads 0023`: aplicar en base vacía, revertir a 0022 (tablas eliminadas) y reaplicar | OK |

---

## 8. Decisiones empresariales y legales (para tu aprobación)

**Empresariales [DECISIÓN]:**
1. Plazos de conservación por categoría (§3). Hoy: sin plazo, y sin purgas automáticas.
2. ~~¿Quién puede iniciar C?~~ **Aprobado:** solo Platform Admin por ahora.
3. ~~Tope de credenciales~~ **Aprobado:** se mantienen 7 días.
4. ~~Activar `store: false` y dejar de enviar el teléfono al modelo~~: **aprobado y aplicado** (§11.2).
5. ¿Gestionar ZDR o MAM con OpenAI? ¿Activar «No Storage» de Meta para comercios de salud?
6. Rotación de backups y de logs (con infraestructura).
7. Alcance de E (cierre total) y si se ofrece exportación al comercio.

**Legales [LEGAL]** (preguntas, sin respuestas inventadas):
1. Rol de Mi Rubro frente al comercio (encargado de tratamiento) y el instrumento que lo respalda.
2. Tratamiento de datos de salud escritos libremente por pacientes; ¿se requiere consentimiento o aviso específico?
3. Transferencia internacional a OpenAI y Meta: Argentina no figura en sus opciones de residencia.
4. Plazos de respuesta a solicitudes de supresión y cómo se informa una supresión parcial (Meta, IA y backups fuera de alcance).
5. Plazo de conservación de la evidencia (solicitudes y auditoría).
6. Qué datos de pacientes en turnos, clientes y facturación deben conservarse aunque se pida la supresión.
7. Texto del aviso al paciente y de la política de privacidad. **No se redactó ni publicó.**

---

## 9. Limitaciones y bloqueantes

- **No hay borrado en Meta, OpenAI ni backups.** Se informa en cada simulación. Una solicitud «completada» significa: Mi Rubro y el bot verificados en cero en el alcance de la Recepcionista IA; no significa «todos los datos personales eliminados» (§11.7).
- **Configuración real de las cuentas** (OpenAI: ZDR, residencia, BAA; Meta: almacenamiento del número) no verificada: requiere acceso a las cuentas.
- **Logs y backups:** retención desconocida **[INFRA]**. Los logs de entrega del bot incluyen wamid y el texto de error de Meta.
- **`AIExecutionTelemetry`** no tiene `businessId`: no se puede atribuir ni borrar por comercio (tampoco tiene datos personales).
- **Turnos y clientes** conservan copias de nombre y teléfono. Fuera de alcance por diseño (otros módulos); se informan como dependencia.
- **Solicitudes B** requieren trabajo manual para encontrar contactos. Es intencional: no se infiere identidad.
- **Un contacto que vuelve a escribir** genera datos nuevos (aceptados). La marca solo impide recrear lo anterior al corte.
- **Ejecución real no probada contra un bot real:** solo con `FakeAgent` (MR) y PostgreSQL descartable (bot). La prueba extremo a extremo requiere staging con las banderas encendidas.
- **`store: false` no es Zero Data Retention:** el monitoreo de abuso del proveedor (hasta 30 días) sigue aplicando, y los mensajes pueden contener datos personales escritos libremente.
- **Bloqueantes para producción:**
  - tu revisión;
  - las decisiones de §8;
  - revisión legal;
  - staging extremo a extremo;
  - despliegue coordinado de ambos repositorios: primero la migración del bot y del MR, después las banderas.

---

## 10. Estado de ambos repositorios

| Repo | Rama | Base | Estado |
|---|---|---|---|
| Mi Rubro (`D:\PROJECTS\mirubrodigital-embedded-signup`) | `feat/whatsapp-privacy-deletion-pr4-2` | `e156cb0` (PR 4.1) | Commit local del PR 4.2 |
| Bot (`D:\PROJECTS\agenterecep-pr3`) | `feat/whatsapp-privacy-deletion-pr4-2` | `50fef6b` | Commit local del PR 4.2 |

- Sin push, merge ni despliegue.
- PR 4.3 no iniciado.

---

## 11. Revisión acotada de cierre (2026-12-22)

Decisiones aprobadas que se aplicaron:
- `store: false` en OpenAI;
- teléfono fuera del contexto del modelo;
- 7 días de tope para credenciales;
- solicitudes solo desde Platform Admin.

Siguen igual, por decisión:
- sin purgas automáticas;
- sin cierre total del comercio (E);
- decisiones legales y plazos de retención pendientes.

### 11.1 Correcciones realizadas

| # | Tema | Antes | Ahora |
|---|---|---|---|
| 1 | OpenAI | Sin `store` (30 días por defecto); teléfono e ids internos en la entrada del modelo | `store: false`; sin teléfono estructurado; contexto de turnos sin ids |
| 2 | Huella de la simulación | MR: ids. Bot: **solo cantidades** | MR: ids **y relaciones** (turno, cliente, réplica, conversación). Bot: `scope_digest` sha256 de ids y relaciones. Corte y tipo dentro de la huella |
| 3 | Clave de ejecución | Una por solicitud; el bot comparaba comercio, alcance y contacto | Una **por aprobación**; el bot la liga además al corte y a la huella esperada, y compara la huella con los registros **bloqueados** antes de borrar |
| 4 | Corte en la ejecución | El chequeo previo comparaba el inventario **sin** corte (un episodio nuevo bloqueaba) | Compara con corte. Lo posterior dentro del alcance (mensajes o notas nuevas en un lead aprobado) anula la aprobación: nunca se borra |
| 5 | Interrupciones | Una caída tras el paso remoto dejaba la solicitud en `executing` para siempre | Arrendamiento de 10 min y reintento al vencer. El borrado local registra su resultado en la misma transacción. Un intento reemplazado no escribe resultado (auditoría `EXECUTION_SUPERSEDED`) |
| 6 | Concurrencia | Sin exclusión entre solicitudes del mismo comercio | Una ejecución a la vez por solicitud y por comercio (C contra D): `execution_in_progress` / `another_execution_in_progress` |
| 7 | Marca anti-recreación | Se leía **fuera** de la transacción del receptor | Se lee dentro, con candado compartido por comercio. Escribirla toma el exclusivo. Una nueva simulación la **amplía**. Se retira si la solicitud se cierra sin haber borrado nada |
| 8 | Envíos que empiezan después de aprobar | Chequeo sin bloqueo | Los mensajes del equipo del alcance se bloquean antes de comparar. Uno «en envío» impide el borrado local (parcial, reintentable) |
| 9 | Meta (B) | Se completaba sola con la primera hija completada y pasaba el aviso a `deleted` (texto público «eliminamos los datos») | Nunca se completa sola. `resolve-meta` exige alcance revisado, hijas cerradas sin errores y revisión de datos de plataforma. Estado `scope_resolved`. **No cambia el estado público ni declara cumplimiento**. Cierre «sin datos» prohibido para B |
| 10 | Resultado | «Completada y verificada» | «Eliminación verificada (Recepcionista IA)» + `verification.result` separado por categoría (§11.7) |
| 11 | Móvil | El filtro «Tipo» desbordaba | `max-width` local del filtro (sin tocar el componente compartido) |

### 11.2 Minimización de datos enviados a OpenAI

- **Una sola ruta** llama al proveedor: `OpenAIService.generateAgentResponse` → `responses.create`. El reintento de cierre usa la misma función.
  - No hay `chat.completions`, `embeddings` ni otro cliente.
  - Una prueba comprueba que `store: false` llega en el primer turno y en el reintento.
- **Sin estado remoto:**
  - no se usa `previous_response_id` ni `conversation`;
  - cada turno envía instrucciones, contexto y los últimos 9 mensajes;
  - la prueba verifica que esos campos no existen en el body.
- **Entrada del modelo, revisada campo por campo:**

| Bloque | Antes | Ahora |
|---|---|---|
| Datos actuales del lead | teléfono, nombre dicho, motivo, urgencia, horario | **sin teléfono**; el resto igual |
| Contexto de turnos | JSON completo, con `external_lead_id`, id de propuesta e id de turno | estados, horarios, servicio y profesional; **sin ids** |
| Contexto del comercio | datos públicos del comercio | sin cambios (no son datos del paciente) |
| Historial | últimos 9 mensajes | sin cambios: texto libre |
| Nombre de perfil de WhatsApp | no se enviaba | sin cambios |

- **Lo que sigue funcionando** (las pruebas existentes pasan sin cambios de comportamiento):
  - creación y sincronización de leads (identidad por teléfono, **interna**);
  - turnos (la confirmación de propuestas usa los ids en código, no el modelo);
  - derivación;
  - contexto conversacional (nombre, motivo, horario e historial).
- El prompt ya decía «el teléfono ya lo tiene el sistema». No se cambió el modelo, el prompt ni la lógica comercial.
- **No equivale a Zero Data Retention:**
  - el monitoreo de abuso del proveedor (hasta 30 días) sigue aplicando;
  - los mensajes pueden contener teléfonos, síntomas u otros datos escritos libremente.

### 11.3 Simulación y alcance aprobado

**La huella** (sha256) incluye:
- solicitud, tipo, alcance, comercio, digest del contacto y corte;
- en Mi Rubro, por registro:
  - leads: id, turno, cliente, `external_lead_id`, conversación;
  - propuestas: id, lead, turno;
  - controles: id, conversación;
  - ids de mensajes, notas, actividad y comandos;
- la huella de identidad del bot: ids de conversaciones, mensajes, leads, motivos, avisos, confirmaciones, outbox y entregas, cada uno con su relación.

El detalle de identidades (`scope_snapshot`) es interno: la API no lo devuelve.

**Pruebas:**
- reemplazar un mensaje manteniendo las cantidades → `data_changed`;
- vincular un cliente (misma cantidad, otra relación) → `data_changed`;
- cambiar registros del bot con iguales cantidades → el bot rechaza y Mi Rubro no borra nada;
- cada campo de la huella cambia el resultado;
- una nueva simulación da otra huella y otra clave.

### 11.4 Concurrencia (PostgreSQL real)

| Caso | Mi Rubro (hilos, conexiones propias) | Bot (pg) |
|---|---|---|
| Dos ejecuciones simultáneas de una solicitud | Una completa; la otra `execution_in_progress`; el bot recibe **un** `execute` | Misma clave en paralelo: una `erased`, otra `duplicate`, un solo registro |
| C contra D del mismo comercio | C completa; D `another_execution_in_progress`. Su reintento exige simular de nuevo | — |
| Mensajes creados durante la eliminación | Un `lead.sync` confirmado antes de la marca cambia el alcance → `data_changed` | Un mensaje insertado durante la ejecución (incluso con fecha anterior al corte) la hace esperar y la rechaza |
| Eventos durante la creación de la marca | El evento espera a la marca y recibe 409 `contact_erased`; nada se guarda | — |
| Envíos que empiezan después de aprobar | Un mensaje que pasa a «en envío» mientras se ejecuta → el borrado local espera y se frena (parcial, reintentable) | — |
| Interrupción entre ejecución remota y registro | Caída tras el borrado del bot → `executing`; con arrendamiento vigente se rechaza; al vencer se retoma, el bot responde `duplicate` y completa. Caída tras el borrado local → el resultado ya estaba registrado | — |
| Reintentos sobre otro alcance | La misma clave con otro alcance → `execution_key_conflict`, sin borrar | Otro corte u otra huella con la misma clave → `execution_key_conflict` |

### 11.5 Marcas anti-recreación y reaparición de datos

| Origen | Mi Rubro | Bot |
|---|---|---|
| Eventos tardíos | 409 `contact_erased`: lead borrado o episodio abierto antes del corte | — |
| Outbox | — | `IntegrationOutbox` no guarda payload (se arma desde el lead) y se borra en cascada con el lead |
| Dead-letter | — | Las filas muertas también se borran con el lead (prueba pg). No conservan snapshots ni contenido. Un revive manual reenvía y Mi Rubro lo rechaza |
| Avisos de derivación | — | `LeadNotification.snapshot` (nombre, motivo) se borra con el lead (prueba pg) |
| Reintentos de sincronización | Rechazados por la marca | — |
| Mensajes enviados antes del corte | En un episodio nuevo se descartan | Se borran con la conversación |
| Respuestas de procesos iniciados antes | Rechazadas por la marca | La referencia de la conversación incluye su id: con la conversación borrada, la respuesta no se guarda ni la recrea. El envío a WhatsApp de esa respuesta puede salir |

- **Conversación nueva:**
  - el contacto puede volver a escribir;
  - el bot crea una conversación nueva sin historial;
  - Mi Rubro acepta el episodio nuevo (posterior al corte) sin los mensajes anteriores.
- **Raw payloads:** Mi Rubro no guarda payloads crudos de `lead.sync`; solo su hash.

**Procedimiento al restaurar un backup** (no automatizado; no se modificó la infraestructura):
1. Restaurar en un entorno aislado, sin el receptor ni el bot conectados.
2. Listar las eliminaciones ejecutadas **después** de la fecha del backup. Fuentes:
   - Mi Rubro: `PrivacyRequest` con estado `completed`/`partially_completed` y `execution_started_at` posterior al backup, y sus `PrivacyErasureTombstone`;
   - bot: `PrivacyErasure` con `executedAt` posterior.
   Si la base restaurada no las tiene, se toman de un export de evidencia conservado aparte **[INFRA]**.
3. Reaplicar cada una con una simulación y aprobación nuevas (el corte original queda como referencia).
4. Restaurar las marcas **antes** de reconectar el receptor.
5. Verificar ambos sistemas en cero y recién entonces reconectar.

**Riesgo:** sin un export de evidencia fuera de la base, un backup anterior pierde también el registro de qué hay que reaplicar **[INFRA]+[DECISIÓN]**.

### 11.6 Solicitudes de Meta (B)

- Una hija terminada nunca resuelve la B. La B tampoco cambia sola el aviso de Meta.
- **`resolve-meta` exige:**
  - `scope_review=children_complete`: no quedan contactos por asociar, sin presuponer que el usuario de Facebook es un contacto;
  - todas las hijas cerradas;
  - ningún error parcial;
  - `platform_data`: `no_platform_records` o `platform_records_reviewed` (autorizaciones de la app);
  - una referencia de evidencia.
- **Resultado:**
  - estado `scope_resolved`;
  - `meta_compliance = not_declared_pending_procedure_validation`;
  - `meta_public_status_changed = false`.
- **El estado público del aviso de Meta no cambia desde este flujo.** `deleted` sigue prohibido por `record_review`, y la página pública mantiene «pendiente de revisión».
- Restricciones en la base:
  - una B nunca es `completed`;
  - `scope_resolved` solo para B.

### 11.7 Estados y comunicación de resultados

`verification.result` de una C o D completada:

| Clave | Significado |
|---|---|
| `verified_deleted` | Datos de la Recepcionista IA en Mi Rubro y en el bot, verificados en cero |
| `preserved_in_other_modules` | Turnos y Clientes vinculados: se conservan (módulos ajenos, intactos) |
| `outside_direct_control` | Meta / WhatsApp y el proveedor de IA |
| `backups_pending_expiry` | Copias de seguridad |
| `additional_review` | Logs operativos y auditoría (evidencia sin datos personales) |
| `all_personal_data_deleted` | Siempre `false` |

- **Interfaz:**
  - etiqueta «Eliminación verificada (Recepcionista IA)»;
  - bloque con las cinco categorías;
  - la leyenda «No equivale a todos los datos personales eliminados».
- **Auditoría:** `scope=receptionist_ai_only`.
- **Página pública de Meta:** sin cambios.

### 11.8 Seguridad y permisos

- **HMAC entre repos:**
  - el esquema v1 existente firma método, ruta, timestamp, request_id, clave y hash del body;
  - un body modificado invalida la firma;
  - el mismo request_id se rechaza como repetición.
- **Clave de idempotencia:** ligada al alcance (§11.3).
- **Permisos:**
  - lectura: superadmin y operations;
  - toda operación, `resolve-meta` incluida: solo superadmin, con `confirm: true` y auditada.
- **Logs:**
  - los módulos de privacidad de Mi Rubro no loguean;
  - el bot loguea request_id, comercio, alcance, clave y resultado;
  - nunca teléfono, contenido clínico, credenciales ni evidencia (las pruebas lo comprueban).
- **Banderas:** independientes para consulta (`*_REMOTE_ENABLED` / `MIRUBRO_PRIVACY_ENABLED`) y para ejecución destructiva (`*_EXECUTION_ENABLED`). Todas apagadas por defecto (prueba).

### 11.9 Matriz de privacidad actualizada

| Categoría | Dónde | Eliminación (C/D) | Verificación | Lo que queda | Estado |
|---|---|---|---|---|---|
| Conversaciones y mensajes | Bot, MR | Sí, hasta el corte, con huella | Cero en ambos | — | [IMPL] |
| Identificadores del contacto | Bot, MR | Sí | Cero en ambos | Copias en Turnos y Clientes | [IMPL] + [DECISIÓN] |
| Leads, notas, propuestas, controles | Bot, MR | Sí | Cero en ambos | — | [IMPL] |
| Outbox y dead-letter | Bot | Sí (cascada) | Cero | — | [IMPL] |
| Mensajes del equipo pendientes / en envío | MR | Se cancelan / impiden | — | — | [IMPL] |
| Datos enviados a la IA | OpenAI | No | — | Monitoreo de abuso ≤ 30 días; sin `store` | [IMPL] `store:false` + [PROVEEDOR] |
| Copias en Meta | Meta | No | — | ≤ 30 días (Meta) | [PROVEEDOR] |
| Backups | Infra | No | — | Hasta su rotación; procedimiento al restaurar (§11.5) | [INFRA] |
| Logs | Infra | No | — | Retención desconocida; sin teléfono en los nuevos | [INFRA] |
| Telemetría de IA | Bot, MR | No (sin datos personales) | — | Se conserva | [IMPL] |
| Solicitudes, marcas, auditoría | MR, bot | No (evidencia) | — | Sin teléfono en claro; digest HMAC | [IMPL] + [LEGAL] |
| Credenciales de Meta | MR | Al desconectar (A) | — | Tope 7 días | [IMPL] |

### 11.10 Riesgos y decisiones pendientes

- **Riesgos:**
  - `store:false` no es ZDR: el monitoreo de abuso sigue;
  - texto libre con datos personales en los mensajes enviados al modelo;
  - backups sin export de evidencia independiente (§11.5);
  - sin prueba contra un bot real;
  - la respuesta de un proceso en vuelo puede salir por WhatsApp aunque no se guarde;
  - el candado de la marca solo funciona en PostgreSQL (en otra base se omite).
- **Decisiones pendientes:**
  - plazos de retención;
  - ZDR/MAM con OpenAI;
  - «No Storage» de Meta;
  - rotación de backups y logs, y export de evidencia;
  - copias en Turnos y Clientes;
  - validación del procedimiento ante Meta antes de cualquier declaración pública;
  - preguntas legales de §8.

### 11.11 Requisitos para la validación integral del PR 4.3

1. **Entorno de staging** con ambos repos en estas ramas, migraciones aplicadas (bot primero, luego Mi Rubro) y datos **ficticios**.
2. **Banderas en staging, en orden:**
   1. `MIRUBRO_PRIVACY_ENABLED` + `WHATSAPP_PRIVACY_REMOTE_ENABLED`: solo simulaciones;
   2. recién después, las dos de ejecución.
   En producción, todas siguen apagadas.
3. **Credencial HMAC** de takeover configurada en ambos lados; `AGENT_TAKEOVER_BASE_URL` del bot de staging, con TLS.
4. **Recorrido extremo a extremo con un bot real:** C, D, B con hijas, parcial con reintento, interrupción y `data_changed`, con captura de cada estado.
5. **Concurrencia en staging:**
   - mensaje entrante durante la ejecución;
   - envío del equipo en curso;
   - C y D simultáneas.
6. **Respaldo y restauración** en un entorno aislado, siguiendo §11.5, con evidencia exportada.
7. **Verificación del payload a OpenAI** en staging: `store:false` y sin teléfono, con un proxy o log de diagnóstico **sin contenido**.
8. **Revisión legal y del procedimiento de Meta** antes de cualquier texto público o cambio del estado del aviso.
