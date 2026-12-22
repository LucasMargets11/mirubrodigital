# PROD-14 · PR 4.1 — Preparación operativa de WhatsApp: administración, monitoreo y seguridad

**Estado: implementado en local, sin commit, sin push, sin despliegue.**

- Rama: `feat/whatsapp-embedded-signup-pr4`, creada desde `324322b` (PR 3.2).
- Worktree: `D:\PROJECTS\mirubrodigital-embedded-signup`.
- Bot: sin cambios. La integración sigue en `agenterecep-pr3` `50fef6b`.
- Banderas: todas apagadas, incluida la nueva `WHATSAPP_OPS_ALERTS_ENABLED` (por defecto `false`).
- No se llamó a Meta real ni se tocó producción. Las capturas usan una base local descartable con comercios ficticios.

Alcance de este documento: solo PR 4.1. PR 4.2 (privacidad, retención y eliminación) y PR 4.3 (QA integral, despliegue y App Review) quedan fuera.

---

## 1. Diagnóstico del Platform Admin

| Pieza existente | Estado antes de PR 4.1 | Decisión |
|---|---|---|
| Navegación y permisos (`IsPlatformStaff`, `HasInternalRole`, `INTERNAL_ROLE_SECTIONS`) | Secciones por rol interno: superadmin, operations, support_agent y content_admin | Reutilizado. Se agrega la sección `whatsapp` solo para superadmin y operations. |
| Ficha del cliente › WhatsApp (PROD-10C1/10C2, PR 3) | Estado por canal (`admin_whatsapp_channel`): `local_status`, `meta_verification`, `attention` y operaciones por canal | Reutilizado. La vista global envuelve la **misma** fila (sin lógica paralela) y enmascara el número. |
| Auditoría `AccessAuditLog` y `record_platform_action` | Acciones `WHATSAPP_*` de PR 1–3.2 | Reutilizado para consultas, operaciones y resoluciones manuales. |
| Centro de notificaciones `AdminNotification` | Tipos de soporte, facturación, seguridad y sistema; `dedupe_key` y `target_role` | Reutilizado. Se agrega el tipo `whatsapp_operational`. |
| Monitor PROD-13F (`infra/recepcionista/monitor.sh` + `receptionist_monitor`) | Hallazgos TSV con deduplicación new/ongoing/escalated/recovered, email a `OPERATIONS_EMAIL` con filtro de datos sensibles. Ya cubre el webhook vía nginx: `webhook.public`, `http.5xx_sustained`, `meta.signature_rejected`, `whatsapp.channel_unresolved`, y las credenciales `channel.<motivo>.b<id>` | Reutilizado. Las señales nuevas se suman al mismo `evaluate_receptionist_health` cuando la bandera está encendida. No hay email ni servicio nuevos. |
| Servicios de desconexión (PR 3.1): `request_manual_retry` y `close_unconfirmed` | Exigen staff de plataforma y nota, y auditan | Reutilizados tal cual. Las vistas solo agregan confirmación explícita, cooldown y throttle. |
| Chequeo detectivo de aislamiento (PR 3.2) | Auditaba solo si encontraba violaciones | Se agregó un latido: cada corrida deja `WHATSAPP_ISOLATION_CHECK_COMPLETED`, que permite detectar su ausencia. |
| Solicitudes de eliminación de Meta (PR 3.1) | `record_review` no permite marcar `deleted` | Solo lectura en el panel. |
| Componentes UI (`DataTable`, `FilterBar`, `Pagination`, `StatCard`, `SectionCard`, `StatusBadge`, `Modal`, `ReasonField`) | Usados en Clientes, Reportes y Notificaciones | Reutilizados sin modificarlos. |

Faltaba una vista transversal: hasta PR 3.2 el estado de WhatsApp solo se veía cliente por cliente.

## 2. Funcionalidades reutilizadas y nuevas

### 2.1 Sección «WhatsApp» del Platform Admin (`/admin/whatsapp`)

Lectura para superadmin y operations; ningún otro rol entra. Respuestas `Cache-Control: no-store`.

| Pestaña | Contenido | Filtros |
|---|---|---|
| Resumen | KPIs, señales operativas (críticas en rojo, advertencias en ámbar) y último chequeo de aislamiento | — |
| Conexiones | Comercio; número enmascarado (`•••• 1234`) e id; WABA; vinculación (asistida o Embedded Signup) y modalidad (Cloud API o Coexistence); **Registrado en Mi Rubro** (estado local y autorización); **Verificado en Meta** (última evidencia guardada, con fecha); webhook observado; atención automática; intervención e incidentes abiertos | Estado, vinculación, intervención, comercio |
| Altas | Altas de Embedded Signup: estado, «sin progreso», falla (código, paso y código de Meta), última actividad y vencimiento | En curso, sin progreso, fallidas, terminadas, todas |
| Desconexiones | Estado, escalada, sin credencial propia, efectos, intentos, último código y fecha de descarte de la credencial (tope de 7 días) | Abiertas, escaladas, sin credencial, todas |
| Credenciales | Rechazos de token o permiso reportados por el agente, estado de confirmación con Meta y resolución registrada | Abiertos, para revisión del equipo, todos |
| Aislamiento | Violaciones en vivo con la regla vigente, último chequeo y detecciones recientes con su resolución | — |
| Eliminación de datos | Solicitudes de Meta: código, estado, identificación, días abierta y revisión. **Solo seguimiento.** | Abiertas, todas |
| Auditoría | Acciones `WHATSAPP_*` con actor, comercio y un allowlist de claves de detalle | Acción, comercio |

**Nunca se muestran:** tokens, códigos de autorización, PIN, secretos, digests, `meta_session_id`, número completo ni contenido de conversaciones. El número completo sigue disponible solo en la ficha del cliente, con sus permisos de siempre.

### 2.2 Operaciones

| Operación | Rol | Salvaguardas | Efecto |
|---|---|---|---|
| Reintentar la limpieza remota de una desconexión | superadmin | `confirm: true`; motivo de 1 a 280 caracteres; solo en `action_required`; 409 `retry_cooldown` si hubo otro reintento manual en los últimos 10 min; throttle `admin_whatsapp_ops` (10/min); el servicio rechaza si la credencial propia ya no sirve | `request_manual_retry` de PR 3.1 (auditado). No extiende el tope de 7 días. |
| Cerrar una desconexión como no confirmada | superadmin | Igual que la anterior, más la explicación de que no revoca nada en Meta | `close_unconfirmed(reason='manual')` de PR 3.1: descarta la credencial propia (auditado). |
| Registrar la resolución manual de un incidente | superadmin | `confirm: true`; nota; resultado `resolved_manually`, `no_action_required` o `escalated_externally`; solo rechazos `inconclusive`/`recorded`, altas `failed` o detecciones de aislamiento | **Solo auditoría** (`WHATSAPP_INCIDENT_RESOLUTION_NOTED`, `local_effect=none`). No cambia estados, credenciales ni canales. |
| Ejecutar el chequeo de aislamiento | superadmin u operations | `confirm: true`; throttle | Mismo servicio que la tarea diaria. Solo lee y deja el latido con el actor. |

No se implementó (a propósito): reintentar un alta, porque requiere un código nuevo de Meta que solo el comercio puede generar; editar canales o autorizaciones desde la vista global; borrar o marcar como «eliminada» una solicitud de eliminación. Las operaciones por canal (verificar, suscribir, rotar, revocar) siguen en la ficha del cliente, con sus validaciones de siempre.

### 2.3 Monitoreo y alertas

Se detallan en la sección 5.

### 2.4 Inmutabilidad de la regla de la migración 0022

**Problema.** La 0022 importaba el SQL de `waba_isolation_sql.py`. Si ese módulo cambiaba, la migración histórica cambiaba retroactivamente: una base nueva quedaría con una regla distinta de la que tiene producción.

**Solución.**
- `apps/leads/waba_isolation_rule_v1.py`: copia **congelada** de la regla v1 (`RESERVING`, `CLASSIFYING`, `channel_is_es`, `VIOLATIONS_QUERY`). Su encabezado dice «INMUTABLE, NO EDITAR».
- La 0022 importa de `waba_isolation_rule_v1`. Se comprobó que el SQL renderizado es idéntico al de `324322b` (SHA-256 `953a47a8…31ba03c`).
- `waba_isolation_sql.py` pasa a ser la «regla vigente»: reexporta v1 y declara `RULE_VERSION = 1` y `RULE_INSTALLED_BY = ('leads', '0022_waba_isolation_triggers')`. El chequeo detectivo y el panel usan la regla vigente.
- `test_waba_isolation_rule_versions.py` fija el hash, verifica que la 0022 no importe la regla vigente, que modificar la vigente no altere la 0022 y que la vigente coincida con la instalada.

**Procedimiento para cambiar la regla en el futuro:**
1. Crear `waba_isolation_rule_v2.py`.
2. Crear una migración nueva que reemplace funciones y triggers con v2.
3. Apuntar `waba_isolation_sql.py` a v2, con `RULE_VERSION = 2`.
4. Actualizar la prueba de coherencia.

v1 y la 0022 no se tocan nunca. No se reabrió el diseño de PR 3.2: los triggers y el chequeo son los mismos.

## 3. Archivos modificados

Las rutas del backend son relativas a `services/api/src/`; las del frontend, a `apps/web/src/`.

**Backend: archivos nuevos**
- `apps/leads/services/whatsapp_operations.py`: lecturas transversales, paginación, enmascarado, hallazgos operativos y resumen.
- `apps/leads/services/whatsapp_ops_alerts.py`: sincronización deduplicada con `AdminNotification`.
- `apps/leads/whatsapp_operations_views.py`: vistas de lectura y operaciones.
- `apps/leads/waba_isolation_rule_v1.py`: regla v1 congelada.
- `apps/accounts/migrations/0038_admin_notification_whatsapp_operational.py`: solo `choices` (AlterField, sin SQL).
- `apps/leads/tests/test_whatsapp_operations_pr4_1.py`: 43 pruebas.
- `apps/leads/tests/test_waba_isolation_rule_versions.py`: 4 pruebas.

**Backend: archivos modificados**
- `apps/leads/waba_isolation_sql.py`: ahora es la regla vigente.
- `apps/leads/migrations/0022_waba_isolation_triggers.py`: solo cambia el import.
- `apps/leads/services/waba_isolation_check.py`: agrega el latido y el actor.
- `apps/leads/services/receptionist_monitoring.py`: incluye las señales de WhatsApp cuando la bandera está encendida.
- `apps/leads/tasks.py`: nueva tarea `leads.sync_whatsapp_ops_alerts`.
- `config/settings.py`: bandera, entrada de beat (cada 10 min) y throttle `admin_whatsapp_ops`.
- `apps/accounts/admin_notification.py`: tipo `WHATSAPP_OPERATIONAL`.
- `apps/accounts/platform_admin_urls.py`: 12 rutas `whatsapp/…`.
- `apps/accounts/platform_permissions.py`: sección `whatsapp` para superadmin y operations.
- `apps/accounts/tests/test_admin_notification_model.py`: el catálogo fijado de tipos incluye el nuevo.

**Frontend: archivos nuevos**
- `app/admin/whatsapp/page.tsx`: página server con pestaña, filtros permitidos y sesión.
- `app/admin/whatsapp/whatsapp-ops-content.tsx`: componente cliente.
- `app/admin/whatsapp/__tests__/whatsapp-ops-content.test.tsx`: 7 pruebas.
- `lib/admin/whatsapp.ts`: contrato y operaciones.

**Frontend: archivos modificados**
- `lib/admin/index.ts`: lecturas server-side.
- `lib/admin/types.ts`: `AdminSection` y `AdminNotificationType`.
- `components/admin/admin-shell.tsx`: ítem de navegación «WhatsApp».
- `app/admin/notificaciones/notificaciones-content.tsx`: etiqueta y filtro del tipo nuevo.

## 4. Capturas reales

**Ubicación:** `D:\PROJECTS\capturas-prod14-pr4-1\`
- `escritorio\`: 14 capturas a 1366 × 900.
- `movil\`: 10 capturas a 375 × 812.

**Cómo se tomaron.** La app corrió en local:
- backend de esta rama con `runserver`, sobre la base descartable `mirubro_shots` en el contenedor `es-pg`;
- frontend con `next dev --webpack`;
- navegador integrado, con un superadmin de prueba con MFA de prueba;
- datos ficticios: cinco comercios «(demo)», ids de la serie 555 y ningún dato real.

Las operaciones se ejecutaron de verdad contra el backend local:
- el reintento quedó auditado;
- el segundo reintento inmediato fue rechazado con `retry_cooldown`;
- el chequeo manual dejó su latido.

**Escritorio**
- 01: resumen.
- 02: señales; es anterior al reintento, por eso todavía muestra la desconexión escalada.
- 03: conexiones, con «Registrado en Mi Rubro» y «Verificado en Meta» en columnas separadas.
- 04: altas.
- 05: desconexiones.
- 06: modal de reintento.
- 07: reintento programado.
- 08: cooldown.
- 09: credenciales.
- 10: aislamiento.
- 11: eliminación (solo seguimiento).
- 12: auditoría.
- 13: modal del chequeo.
- 14: chequeo ejecutado.

**Móvil**
- 01–02: resumen.
- 03: conexiones.
- 04: altas.
- 05: desconexiones.
- 06: modal de cierre.
- 07: credenciales.
- 08: aislamiento.
- 09: eliminación.
- 10: auditoría.

En móvil la barra de pestañas se desplaza y centra la pestaña activa; las tablas se desplazan horizontalmente, como el resto del admin.

**Observación visual previa (no se corrigió).** El botón primario de los modales usa `Button` con `bg-primary`, que en el tema del admin se ve sin relleno. Es el mismo aspecto que los modales existentes de la ficha WhatsApp; se mantuvo para respetar la estética actual.

## 5. Arquitectura de alertas

```
              whatsapp_operational_findings(now)        ← una sola fuente de señales
                   │                    │
   (bandera ON)    ▼                    ▼   (bandera ON)
 evaluate_receptionist_health      sync_admin_notifications (beat cada 10 min)
   │  (PROD-13F, ya existente)        │  advisory lock 0x57414F50
   ▼                                  ▼
 manage.py receptionist_monitor     AdminNotification (tipo whatsapp_operational,
   │  TSV severity/key/message        related_object_id = clave del hallazgo,
   ▼                                  target_role=operations, action_url=/admin/whatsapp?tab=…)
 monitor.sh: new/ongoing/escalated/recovered
   │  críticas cada 6 h, advertencias cada 24 h
   ▼
 receptionist_ops_alert → email OPERATIONS_EMAIL (filtro: sin \d{8,}, @, +, cadenas ≥32, http, token)
```

**Deduplicación en el panel.**
- Una notificación abierta por clave.
- Si una advertencia pasa a crítica, se crea la crítica y la advertencia se resuelve con `escalated`.
- Si la condición desaparece, la notificación se resuelve con `condition_cleared`.
- Una **advertencia** resuelta hace menos de 1 h no se reabre, para evitar el aleteo.
- Una **crítica** nunca queda suprimida: si reaparece (por ejemplo, una violación de aislamiento resuelta que vuelve), se notifica en la siguiente corrida.
- Mientras sigue abierta, si el texto del hallazgo cambia (otros comercios u otro conteo), se actualiza el mensaje.
- El email ya deduplica en `monitor.sh`.

**Contenido de los mensajes.** Solo claves, conteos e ids numéricos de comercio. Sin teléfonos, WABA, tokens, URLs ni contenido. Las pruebas pasan cada mensaje por el filtro de `receptionist_ops_alert`.

**Canal.** No se configuró ninguno nuevo. Encender `WHATSAPP_OPS_ALERTS_ENABLED=true` activa:
1. las notificaciones del panel, sin infraestructura adicional;
2. las señales en el email del monitor, que ya usa `OPERATIONS_EMAIL`.

No se contrató ningún servicio.

### Señales, severidad y umbrales

| Clave | Severidad | Condición |
|---|---|---|
| `whatsapp.isolation_violation` | **Crítica** | Hay violaciones de aislamiento en vivo (regla vigente). |
| `task.check_whatsapp_waba_isolation.missing` | Advertencia → **crítica** | Último latido **programado** a más de 26 h; crítica a más de 74 h. Las corridas manuales no cuentan. Sin ningún latido programado, la antigüedad se mide desde la aplicación de la migración `accounts.0038` en esa base (`django_migrations.applied`) y escala igual. Sin esa referencia: advertencia explícita. |
| `whatsapp.evaluation_partial` | Advertencia | Solo en el resumen: hay más canales activos que `MAX_EVALUATED_CHANNELS`; el resumen es parcial. |
| `task.expire_whatsapp_pending_credentials.overdue` | **Crítica** | Credencial de una desconexión que superó el tope de 7 días por más de 1 h sin descartarse. |
| `whatsapp.credential_review.b<id>` | Advertencia | Rechazo de credencial `inconclusive`/`recorded` sin resolución registrada. |
| `whatsapp.webhook_subscribe_unconfirmed` | Advertencia | Suscripción del webhook no confirmada en las últimas 24 h. |
| `whatsapp.webhook_not_subscribed` | Advertencia | Canal activo cuya evidencia vigente dice `app_subscribed=false`. |
| `whatsapp.signup_stalled` | Advertencia | Alta abierta sin actividad por más de 30 min. |
| `whatsapp.signup_failures` | Advertencia | 3 o más altas fallidas en 24 h. |
| `whatsapp.disconnection_escalated` | Advertencia | Desconexión escalada con limpieza pendiente. |
| `whatsapp.disconnection_escalated_no_credential` | Advertencia | Escalada sin credencial propia: solo se puede cerrar. |
| `task.retry_whatsapp_disconnections.overdue` | Advertencia | Reintento programado vencido por más de 30 min (beat cada 5 min). |
| `task.retry_whatsapp_credential_rejections.overdue` | Advertencia | Confirmación de rechazo vencida por más de 20 min (beat cada 2 min). |
| `task.purge_whatsapp_signup_secrets.overdue` | Advertencia | Secretos de altas terminadas sin purgar por más de 2 h (beat cada hora). |
| `whatsapp.deletion_review_overdue` | Advertencia | Solicitud de eliminación sin revisar por más de 7 días. |

**Reutilizadas sin duplicar:**
- credenciales revocadas, inválidas o vencidas en canales activos: `channel.<motivo>.b<id>` (PROD-13F);
- fallas de entrega del webhook: nginx (PROD-13F).

**Por qué se detecta así la falla de tareas.** Se infiere por el trabajo atrasado (backlog vencido) y por la ausencia del latido del aislamiento, sin tabla de heartbeat nueva: si el beat o el worker se caen, el backlog crece y la señal aparece.

## 6. Propuesta de roles de PostgreSQL

**Solo propuesta. No se modificaron roles ni credenciales de producción.**

### 6.1 Situación actual

- Un único usuario, `POSTGRES_USER` (por defecto `mirubro`), dueño de la base y de las tablas.
- Ese usuario se usa para la app (gunicorn), Celery worker y beat, y para `docker-entrypoint.sh migrate`.
- Consecuencia: el proceso web tiene DDL, `TRUNCATE` y puede deshabilitar o eliminar los triggers de la 0022.

### 6.2 Roles propuestos

| Rol | Tipo | Uso | Permisos |
|---|---|---|---|
| `mirubro_owner` | NOLOGIN | Dueño de esquema, tablas, secuencias y funciones (incluidas las de la 0022) | Todo sobre `public`. Nadie inicia sesión con él. |
| `mirubro_migrator` | LOGIN, `IN ROLE mirubro_owner` con `SET ROLE` | Solo `docker-entrypoint.sh migrate`, en el despliegue | Hereda del dueño. Contraseña distinta, guardada solo en el job de migración. |
| `mirubro_app` | LOGIN | gunicorn, Celery worker y beat | `CONNECT`; `USAGE` sobre `public`; `SELECT, INSERT, UPDATE, DELETE` sobre tablas; `USAGE, SELECT` sobre secuencias. **Sin** DDL, `TRUNCATE`, `REFERENCES`, `TRIGGER` ni propiedad de objetos. |
| `mirubro_readonly` | LOGIN | Soporte o análisis puntual y monitor | `SELECT` sobre un subconjunto, o vistas sin columnas cifradas. Nunca `encrypted_*`. |
| `mirubro_backup` | LOGIN | `pg_dump` | `pg_read_all_data` (PG ≥ 14) o `SELECT` sobre todo. Sin escritura. |
| Rol administrativo de la nube | — | Emergencias y restauración | Fuera de la app y de los contenedores, con acceso auditado. |

### 6.3 SQL de referencia (para revisión; no ejecutar sin plan aprobado)

```sql
CREATE ROLE mirubro_owner NOLOGIN;
CREATE ROLE mirubro_migrator LOGIN PASSWORD :'pw_migrator' IN ROLE mirubro_owner;
CREATE ROLE mirubro_app LOGIN PASSWORD :'pw_app';
ALTER DATABASE mirubro OWNER TO mirubro_owner;
ALTER SCHEMA public OWNER TO mirubro_owner;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT CONNECT ON DATABASE mirubro TO mirubro_app;
GRANT USAGE ON SCHEMA public TO mirubro_app;
-- Reasignar objetos existentes (una vez, en ventana):
REASSIGN OWNED BY mirubro TO mirubro_owner;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO mirubro_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO mirubro_app;
-- Objetos futuros creados por migraciones:
ALTER DEFAULT PRIVILEGES FOR ROLE mirubro_owner IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO mirubro_app;
ALTER DEFAULT PRIVILEGES FOR ROLE mirubro_owner IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO mirubro_app;
-- La app no debe poder alterar los triggers de aislamiento:
-- (ya cubierto: sin propiedad de tablas no hay ALTER TABLE … DISABLE TRIGGER).
```

### 6.4 Compatibilidad

**Django**
- `migrate` corre con `mirubro_migrator`, mediante `POSTGRES_USER`/`POSTGRES_PASSWORD` del job de migración.
- Para que los objetos queden del dueño y no del migrador, el job ejecuta `SET ROLE mirubro_owner`. Esto se puede hacer con `OPTIONS: {'options': '-c role=mirubro_owner'}` en un alias de settings usado solo por el job; los `ALTER DEFAULT PRIVILEGES` aplican a los objetos creados por ese rol.
- `django_migrations`, `django_session` y `django_content_type` necesitan solo DML para la app.
- `manage.py check --database` funciona con `mirubro_app`.

**Celery.** Worker y beat usan `mirubro_app`. Las tareas no hacen DDL, y los advisory locks no requieren privilegios.

**Contenedores y despliegue**
- `infra/docker-compose.yml` hoy encadena `migrate && gunicorn` en el mismo contenedor. Habría que separarlo en un job `docker compose run --rm --no-deps api migrate` con las credenciales del migrador, que el propio compose ya documenta como camino para cortes coordinados. El servicio `api` arranca después con `mirubro_app` y `RUN_MIGRATIONS=false`.
- Los triggers de la 0022 son `SECURITY INVOKER` y no requieren privilegios extra de la app: solo leen y escriben tablas sobre las que ya tiene DML. Hoy las funciones `leads_*` conservan el `EXECUTE` que PostgreSQL da a `PUBLIC` por defecto; si se endurece con `REVOKE EXECUTE … FROM PUBLIC`, hay que otorgar `EXECUTE` sobre esas funciones a `mirubro_app` (y a `mirubro_readonly` para el chequeo), o los triggers fallarían.

**Migraciones futuras**
- Las crea siempre el migrador.
- Los privilegios de la app llegan por `ALTER DEFAULT PRIVILEGES`.
- Una migración con `RunSQL` que cree funciones o vistas debe crearlas como `mirubro_owner`.
- Agregar al checklist de PR: no usar `GRANT … TO PUBLIC`.

**Respaldos**
- `pg_dump --no-owner --no-privileges` con `mirubro_backup`.
- Los roles y privilegios se versionan aparte (este SQL), para no depender del dump.

**Restauración**
1. Crear los roles.
2. Restaurar como `mirubro_owner` con `pg_restore --no-owner --role=mirubro_owner`.
3. Reaplicar los GRANT y los DEFAULT PRIVILEGES.
4. Ejecutar `manage.py check --database` y el chequeo de aislamiento (`run_waba_isolation_check`), que debe dar 0 violaciones, y verificar que los triggers estén habilitados (`pg_trigger.tgenabled`).

**Rollback del cambio de roles**
1. Mantener el usuario `mirubro` intacto, con su contraseña, hasta confirmar el corte.
2. Si algo falla, volver a apuntar `POSTGRES_USER` a `mirubro`. `REASSIGN OWNED` se revierte con `REASSIGN OWNED BY mirubro_owner TO mirubro`.
3. Eliminar `mirubro_app` y `mirubro_migrator` solo después.

**Orden sugerido en PR 4.3**
1. Ensayo en una copia de staging.
2. Ventana con backup previo.
3. Crear roles y reasignar.
4. Separar el job de migración.
5. Rotar la contraseña de `mirubro` y dejarlo NOLOGIN.

## 7. Runbooks

Reglas comunes a todos:
- Nunca SQL directo sobre tablas de WhatsApp en producción.
- Nunca deshabilitar triggers.
- Nunca copiar tokens, teléfonos ni contenido de mensajes en tickets, chats o notas de auditoría.
- Toda acción manual se registra en el panel, con motivo o resolución.

### 7.1 Violación de aislamiento entre comercios
- **Detección:** señal crítica `whatsapp.isolation_violation`; auditoría `WHATSAPP_WABA_ISOLATION_VIOLATION`; pestaña Aislamiento.
- **Diagnóstico:** en Aislamiento, ver el motivo (WABA o número compartido, o alta en curso) y los dos comercios. Revisar la ficha de cada comercio y la auditoría de vinculación de esos canales.
- **Acciones permitidas:** pausar la atención automática del comercio afectado desde su configuración; desactivar el canal que no corresponde desde la ficha (operación existente, auditada); contactar a ambos comercios; registrar la resolución en Aislamiento.
- **Prohibido:** editar `waba_id` o `phone_number_id` por SQL; deshabilitar los triggers de la 0022; reasignar canales entre comercios; borrar conversaciones.
- **Verificación:** «Ejecutar chequeo» da 0 violaciones y la señal se resuelve sola (`condition_cleared`).
- **Evidencia:** ids de auditoría de la detección, del chequeo posterior y de la resolución; ids de canal y de comercio (no números).

### 7.2 Credencial rechazada por Meta
- **Detección:** pestaña Credenciales, señal `whatsapp.credential_review.b<id>` y, si Meta confirmó, `channel.whatsapp_authorization_invalid.b<id>` (PROD-13F).
- **Diagnóstico:** estado del rechazo. `pending` significa que Mi Rubro está confirmando; `confirmed`, que la autorización ya quedó inválida; `inconclusive`/`recorded`, que corresponde revisión del equipo. Revisar en la ficha la verificación vigente y la fecha.
- **Acciones permitidas:** reverificar desde la ficha; pedir al comercio que vuelva a vincular con Embedded Signup (si la credencial inválida sigue asociada a un canal activo, el comercio debe **desconectar primero** el canal desde «Mi agente»; si no, el alta se rechaza con `channel_credential_conflict`. Verificado en PR 4.3, §4.2); rotar la credencial asistida desde la ficha; registrar la resolución.
- **Prohibido:** marcar la autorización válida a mano; reutilizar una credencial de otro comercio o de plataforma; pegar tokens en chats.
- **Verificación:** la fila de Conexiones vuelve a «Credencial lista» y a «Verificado», con fecha nueva; la señal desaparece.
- **Evidencia:** ids de auditoría de reverificación o rotación, y la resolución registrada.

### 7.3 Webhook que dejó de responder
- **Detección:** monitor PROD-13F (`webhook.public`, `http.5xx_sustained`, `meta.signature_rejected`); en el panel, `whatsapp.webhook_not_subscribed` y `whatsapp.webhook_subscribe_unconfirmed`.
- **Diagnóstico:** si falla la entrega, mirar nginx, el estado del bot y los certificados (runbook del monitor). Si falta la suscripción, abrir la ficha y ver la evidencia `app_subscribed`.
- **Acciones permitidas:** «Suscribir webhook» desde la ficha (operación existente, confirmada y auditada); reiniciar el bot según el runbook de PROD-13F.
- **Prohibido:** cambiar la URL de callback en Meta sin el procedimiento de despliegue; desactivar la verificación de firma.
- **Verificación:** la evidencia muestra `app_subscribed=true` con fecha nueva y el monitor informa `recovered`.
- **Evidencia:** salida del monitor (claves y horarios) y auditoría de la suscripción.

### 7.4 Embedded Signup interrumpido
- **Detección:** `whatsapp.signup_stalled` y `whatsapp.signup_failures`; pestaña Altas.
- **Diagnóstico:** paso fallido y código (`failure_code`, `meta_error_code`). Las altas abiertas vencen solas en `expires_at` y sus secretos se purgan (`task.purge_whatsapp_signup_secrets`).
- **Acciones permitidas:** contactar al comercio para que reinicie el alta (código nuevo); registrar la resolución de las fallidas; si el código de error indica configuración de la app de Meta, escalar a quien administra la app.
- **Prohibido:** reintentar con un código ya usado; completar el alta a mano; crear el canal por fuera del flujo.
- **Verificación:** el alta nueva queda «Completada» y aparece el canal en Conexiones con «Verificado».
- **Evidencia:** id del alta fallida, id de la resolución e id del alta exitosa.

### 7.5 Desconexión remota pendiente
- **Detección:** pestaña Desconexiones con «Limpieza pendiente» y la señal `task.retry_whatsapp_disconnections.overdue` si el reintento automático se atrasa.
- **Diagnóstico:** último código. Un error transitorio de Meta se reintenta solo; `access_lost` significa que Meta ya no acepta la credencial.
- **Acciones permitidas:** esperar el reintento automático; «Reintentar» después de corregir la causa (cooldown de 10 min); explicar al comercio que puede quitar la app desde Meta.
- **Prohibido:** usar otra credencial para desuscribir; extender el tope de 7 días; afirmar al comercio que Meta dejó de enviar avisos sin confirmación.
- **Verificación:** el estado pasa a «Completada» con webhooks «App desuscripta» o «Se mantiene».
- **Evidencia:** auditoría `WHATSAPP_DISCONNECTION_RETRY_REQUESTED` y `…_COMPLETED`.

### 7.6 Desconexión escalada sin credencial
- **Detección:** `whatsapp.disconnection_escalated_no_credential`; en Desconexiones, «Sin credencial propia».
- **Diagnóstico:** la credencial propia fue descartada, es ilegible o no es del comercio. Un reintento no puede funcionar y el backend lo rechaza.
- **Acciones permitidas:** «Cerrar como no confirmada» con motivo; indicar al comercio cómo quitar la app desde Meta.
- **Prohibido:** reintentar con credencial de plataforma o de otro comercio; recrear la autorización.
- **Verificación:** queda «Completada» con webhooks «No confirmada» y la señal desaparece.
- **Evidencia:** auditoría `WHATSAPP_DISCONNECTION_FORCE_CLOSED` con la nota.

**Tope provisorio de 7 días (`CREDENTIAL_MAX_PENDING`).** Se mantiene como límite técnico: pasados 7 días desde la desconexión, la credencial propia se descarta y la desconexión se cierra como no confirmada, aunque nadie intervenga. La señal crítica `task.expire_whatsapp_pending_credentials.overdue` avisa si eso no ocurre.

Consecuencias:
- después de ese plazo Mi Rubro ya no puede desuscribir la app de la WABA por su cuenta; queda en manos del comercio desde Meta;
- un reintento manual no extiende el plazo;
- reduce el tiempo durante el cual Mi Rubro conserva una credencial que ya no usa.

**La aprobación definitiva del plazo queda pendiente de revisión operativa.**

### 7.7 Falla de una tarea crítica
- **Detección:** claves `task.*`:
  - `check_whatsapp_waba_isolation.missing`;
  - `expire_whatsapp_pending_credentials.overdue` (crítica);
  - `retry_whatsapp_disconnections`;
  - `retry_whatsapp_credential_rejections`;
  - `purge_whatsapp_signup_secrets`.
- **Diagnóstico:** confirmar que celery-beat y el worker están en ejecución (`docker ps`, logs), que Redis responde, y buscar excepciones de la tarea en los logs.
- **Acciones permitidas:** reiniciar worker o beat según el procedimiento de despliegue; ejecutar el chequeo de aislamiento desde el panel; dejar que las tareas procesen el atraso, porque son idempotentes y usan leases.
- **Prohibido:** ejecutar a mano el SQL de las tareas; cambiar umbrales en producción para silenciar la señal.
- **Verificación:** las claves pasan a `recovered` en el monitor y se resuelven en el panel; el latido del chequeo es reciente.
- **Evidencia:** horario de la caída y de la recuperación, y los logs relevantes sin datos personales.

## 8. Pruebas y resultados

Todo con Graph simulado (dobles de PR 1–3), sobre PostgreSQL descartable (contenedor `es-pg`, base de prueba `test_mirubro_b`).

| Suite | Resultado |
|---|---|
| `leads.test_whatsapp_operations_pr4_1` (nueva) | **43 OK** |
| `leads.test_waba_isolation_rule_versions` (nueva) | **4 OK** |
| PR 4.1 + regresiones de leads: `admin_whatsapp_link_10c1`, `whatsapp_pr3_1`, `whatsapp_disconnection_14`, `whatsapp_embedded_signup_14`, `receptionist_monitoring_13f`, `whatsapp_reverify_subscribe_10c2` | **303 OK** (519 s) |
| `leads.test_waba_isolation_pr3_2` (TransactionTestCase) | **47 OK** (904 s) |
| accounts: `admin_context_01e`, `admin_hardening_01g`, `admin_notification_model`, `admin_notification_service`, `platform_admin_notifications_views`, `admin_dashboard_and_client_tickets` | 143: 142 OK y 1 falla esperada (catálogo fijado de tipos de notificación). Tras agregar `whatsapp_operational` al catálogo: `admin_notification_model` **27 OK**. |
| Frontend `tsc --noEmit` | **0 errores** |
| Frontend `eslint` (archivos tocados) | 0 errores. Advertencias: 3 previas en `notificaciones-content.tsx` y 1 `any` en el mock de `next/link` de la prueba nueva, el mismo patrón que las pruebas existentes. |
| Frontend `vitest`: `admin/whatsapp` (nueva) + `admin/__tests__/layout` + `components/admin` | **238 OK**. En una corrida con el servidor de desarrollo cargando la máquina, `add-reception-service` falló 1 vez por tiempo; repetida sola pasó 16/16. |
| `vitest admin/notificaciones` | 4 OK y 2 fallas **previas**: fallan igual sin los cambios de esta rama, comprobado con `git stash`. |

**Cobertura de las pruebas nuevas.**
- **Permisos:** lectura para superadmin y operations; 403 para support_agent, content_admin y usuarios del comercio; operaciones solo superadmin, salvo el chequeo.
- **Navegación:** la sección aparece según el rol.
- **Aislamiento entre comercios:** filtros por comercio; una autorización de plataforma no expone otros comercios.
- **Sin secretos:** en respuestas, auditoría, notificaciones y mensajes del monitor. Se busca token, PIN, digests, `meta_session_id`, número completo y claves `encrypted_*`.
- **Exactitud:** la fila global coincide con la de la ficha del cliente; KPIs y conteos.
- **Operaciones:** confirmación obligatoria, cuerpo exacto, cooldown, `retry_not_applicable`, `already_completed`, sin credencial y 404; auditoría con actor y motivo; la resolución no cambia estados; el throttle real devuelve 429.
- **Señales:** cada clave, su severidad y la escalada de advertencia a crítica del chequeo ausente.
- **Deduplicación:** una notificación por clave, escalamiento, recuperación y cooldown contra el aleteo.
- **Compatibilidad:** con la bandera apagada no se crea nada y el monitor PROD-13F no cambia; `run_waba_isolation_check` mantiene su retorno.
- **Frontend (7 pruebas):** críticos y advertencias diferenciados; aviso de bandera apagada; botones según rol; columnas local y Meta separadas; número enmascarado; el reintento exige motivo y confirmación antes de llamar al backend; traducción del cooldown; Eliminación sin acciones.

No se corrió la suite completa, siguiendo el criterio acordado de correr solo lo necesario.

## 9. Pendientes para PR 4.2

1. Procedimiento efectivo de eliminación de datos: verificación de identidad del solicitante, responsable, plazos, qué se borra en Mi Rubro y en el agente, y recién entonces habilitar el estado «eliminada».
2. Política de retención por categoría (conversaciones, leads, datos de pacientes, auditoría y evidencia de Meta) y tareas de purga correspondientes.
3. Tratamiento de datos de salud y términos del proveedor de IA.
4. Textos legales y su publicación (Mi Rubro todavía no está constituido legalmente: no se inventan datos).
5. Aprobación operativa definitiva del tope de 7 días.
6. Decidir si `actor` en la auditoría global debe mostrarse como email o como nombre interno.

Para PR 4.3:
- encender `WHATSAPP_OPS_ALERTS_ENABLED` en staging;
- ensayar los roles de PostgreSQL;
- separar el job de migración;
- QA integral;
- App Review.

## 10. Limitaciones y bloqueantes

- **Sin Meta real.** «Verificado en Meta» es la última evidencia guardada, no una consulta en vivo, y el panel lo dice. No se probó contra Meta.
- **Banderas apagadas.** Sin `WHATSAPP_OPS_ALERTS_ENABLED`, las señales se ven solo en el panel; no hay notificaciones ni email.
- **Fallas previas que no corresponden a este PR y no se tocaron:**
  - el error de build en `ventas/[id]`;
  - las migraciones fiscales 0002/0003, parcheadas solo en el entorno de prueba local;
  - las 2 pruebas de `notificaciones-content`;
  - las advertencias de eslint previas.
- **Entorno local:** `next dev` con Turbopack no arranca en este worktree porque `node_modules` es un junction fuera del árbol; se usó `--webpack`. No afecta el build de producción.
- **Escala:** la evaluación está acotada a 2000 filas (`MAX_EVALUATED_CHANNELS`). Desde el cierre, toda respuesta que la alcanza lo declara (`truncated`, `evaluation`) y el resumen agrega `whatsapp.evaluation_partial`.
- **Detección de tareas:** se infiere por atraso. Una tarea que no tenga trabajo pendiente y esté caída no se detecta hasta que haya trabajo, salvo el chequeo de aislamiento, que tiene latido propio.
- **Sin commit, push, merge ni deploy.** Pendiente de la revisión del usuario.

## 11. Cierre del PR 4.1: verificaciones finales

| # | Verificación | Resultado | Cambio |
|---|---|---|---|
| 1 | Límite `MAX_EVALUATED_CHANNELS` (2000) | Antes solo `channels/` informaba `truncated`; el resumen contaba como canales activos solo los primeros 2000. | Todas las listas devuelven `truncated` y `evaluation` (`complete`, `evaluated`, `total`, `limit`). El KPI `active_channels` es el conteo real; los no evaluados quedan en `active_unclassified`. Con evaluación parcial, el resumen agrega la advertencia `whatsapp.evaluation_partial` y el panel muestra un aviso. |
| 2 | Violación crítica que reaparece | El cooldown de 1 h la ocultaba. Lo confirmaba una prueba que esperaba `suppressed`. | Las críticas nunca se suprimen. Si cambia el texto de una abierta, se actualiza. Las advertencias mantienen el cooldown. |
| 3 | Latido programado frente a manual | Una corrida manual reiniciaba el reloj del chequeo diario. | La señal usa solo latidos programados: sistema, sin actor, `trigger=scheduled`. El panel muestra los dos por separado. |
| 4 | Ausencia total de latidos | Quedaba en advertencia para siempre. | Referencia verificable: `django_migrations.applied` de `accounts.0038_admin_notification_whatsapp_operational`. Escala a crítica a las 74 h. Sin referencia, la advertencia lo dice. |
| 5 | Exposición de datos | El código público de seguimiento completo llegaba a operations. Las notas libres del equipo aparecían en la auditoría y en las resoluciones para operations. | Mismo criterio `internal_role` de lectura y escritura: superadmin ve código y notas; operations ve el código enmascarado (`••••XXXX`) y `note_restricted`. Las notificaciones y los logs ya contenían solo claves, conteos e ids numéricos de comercio: verificado sin cambios. Los emails de actor son del equipo, o del usuario del comercio que operations ya ve en Clientes. |
| 6 | Acceso a las notificaciones | `target_role=operations`: las ven superadmin, que ve todas, y operations. support_agent no las ve. | Prueba ampliada con superadmin. |
| 7 | Pruebas y `makemigrations --check` | Ver abajo. | — |

**Pruebas del cierre** (PostgreSQL descartable `es-pg`, Graph simulado):

| Suite | Resultado |
|---|---|
| `leads.test_whatsapp_operations_pr4_1` + `leads.test_waba_isolation_rule_versions` + `accounts.test_admin_notification_model` | **79 OK** |
| Regresión: `leads.test_receptionist_monitoring_13f` + `accounts.test_platform_admin_notifications_views` | **67 OK** |
| Frontend `vitest admin/whatsapp` | **8 OK**, con una prueba nueva de evaluación parcial y latido manual |
| Frontend `tsc --noEmit` en los archivos tocados | 0 errores |
| `makemigrations --check --dry-run` | `No changes detected` |

Pruebas nuevas o ajustadas:
- evaluación parcial declarada, sin un resumen sano engañoso;
- una crítica que reaparece se notifica, sin cooldown, y se actualiza el texto si sigue abierta;
- una advertencia que aletea sigue suprimida durante el cooldown;
- un chequeo manual no oculta una tarea programada caída;
- sin latidos: la referencia de inicio escala; sin referencia, se avisa;
- código de seguimiento y notas libres solo para superadmin;
- las notificaciones las ve superadmin además de operations.
