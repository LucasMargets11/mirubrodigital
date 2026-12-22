# YC-1 — Soporte YCloud en Mi Rubro (backend)

Fecha: 2026-12-22. Rama `feat/whatsapp-ycloud-yc1`, worktree `D:\PROJECTS\mirubrodigital-ycloud-yc1`, creada sobre PROD-14 `863b084` (HEAD de `feat/whatsapp-qa-release-pr4-3`). **Sin commit, sin push, sin merge, sin deploy.** No se tocó producción, Meta ni YCloud, y no se usaron credenciales reales ni datos de pacientes. Todas las banderas nuevas están apagadas por defecto.

Base: arquitectura A de la auditoría YC-0 (`D:\traspasos\ycloud-yc0-2026-12-22\YCLOUD_YC0_AUDITORIA_INTEGRACION.md`). Solo YC-1: YC-2 (bot) no se empezó.

---

## 1. Resumen

- Mi Rubro ya puede **registrar** un número conectado por YCloud: `AgentChannel(provider='ycloud')` + `YCloudConnection` con credenciales propias cifradas (API key y secreto del webhook), sin usar `WhatsAppAuthorization`.
- La vinculación es **administrativa** (comando `manage.py ycloud_connection`, solo superadmin), con la atención automática pausada, la revisión del tratamiento de datos registrada y la referencia a la autorización escrita del comercio. No llama a YCloud ni a Meta.
- **Exclusión mutua** Meta/YCloud y unicidad de identidad (pnid entre proveedores, número visible con equivalencia 54/549) en los servicios **y** en PostgreSQL (índices únicos, CHECK y triggers diferidos compatibles con 0022).
- **Contrato v3** discriminado por proveedor en una ruta nueva, detrás de `AGENT_WHATSAPP_CREDENTIAL_V3_ENABLED`. v2 no cambia para Meta y **rechaza** canales YCloud.
- **Endpoint del secreto del webhook** para el bot: HMAC del agente + instancia dueña + comercio habilitado + conexión no revocada; `no-store`; sin enumeración ni fallback.
- **Coexistencia**: todo canal YCloud es coexistencia. Las respuestas automáticas quedan **bloqueadas por defecto** y, en YC-1, **no hay forma de habilitarlas** en un canal real: falta un bot con capacidad de echoes atestiguada y la lista de contratos admitidos está vacía.
- **Eventos de cuenta y número** (contrato v1, normalizados por el bot): restricciones, bajas, recuperaciones y calidad, con alcance correcto, deduplicación, eventos tardíos y de conexiones anteriores. Nunca se reactiva nada automáticamente.
- **Migración 0024** con preflight de solo lectura dentro de la misma transacción, y una reversión que **se niega** si eliminaría datos YCloud.

## 2. Estados verificados antes de empezar

| Qué | Estado |
|---|---|
| PROD-14 | `863b084` = HEAD de `feat/whatsapp-qa-release-pr4-3` en `D:\PROJECTS\mirubrodigital-embedded-signup`, limpio. No se modificó. |
| Repo principal | `docs/plan-fiscal-productivo` `4b016c0` con 3 archivos sin seguimiento ajenos a esto. No se tocó. |
| develop / master / producción | Sin cambios. |
| Demostración | Contenedores `demo-dp-*` y `demo-dp-real-*` corriendo: no se tocaron. `prod14-qa` detenido. |
| Pruebas | Contenedores propios `yc1-pg`, `yc1-pg2`, `yc1-redis`, `yc1-redis2` en la red interna `yc1-net` (sin salida). |

## 3. Arquitectura final

```
AgentChannel (provider='ycloud')  1 ── 1  YCloudConnection  ── N  YCloudConnectionEvent
     │ business, agent_instance             │ business, agent_instance (iguales al canal; inmutables)
     │ phone_number_id (pnid real de Meta)  │ endpoint_ref (64 hex, generado por Mi Rubro, solo enruta)
     │ waba_id, display_phone_e164          │ webhook_endpoint_id (id del endpoint en YCloud)
     │ whatsapp_authorization = NULL        │ encrypted_api_key, encrypted_webhook_secret (Fernet)
     │ meta_verification = NULL             │ credential_generation, status (active|restricted|revoked)
                                            │ restricción (alcance waba|phone, código, fechas)
                                            │ aprobación de respuestas automáticas (generación)
                                            │ autorización/revisión de datos, history_import='disabled'

AgentCapabilityAttestation: (AgentInstance, AgentCredential) × 'ycloud_echo_handling' × contract_version × build_ref
```

**Cardinalidad.** Una conexión ↔ un canal ↔ un comercio ↔ una instancia. Como máximo **una conexión no revocada por comercio** y por `webhook_endpoint_id`. Comercio, instancia, canal y `endpoint_ref` son inmutables (trigger): una conexión no puede reasignarse en silencio. Reconectar = canal y conexión nuevos (la historia queda).

**Datos separados** (todo en columnas distintas): id de la conexión, WABA ID, Phone Number ID real de Meta, número visible normalizado, API key, secreto del webhook, id del endpoint, estado, aprobación operativa, revocación. No se inventan ids: los aporta el operador desde YCloud/WhatsApp Manager y `phone_number_id` solo admite dígitos.

**Banderas** (todas `False` / vacías por defecto, `config/settings.py`):

| Bandera | Efecto |
|---|---|
| `WHATSAPP_YCLOUD_ENABLED` | Altas, rotación, aprobación y lecturas del bot. La revocación funciona igual con la bandera apagada (es restrictiva). |
| `AGENT_WHATSAPP_CREDENTIAL_V3_ENABLED` | Existen las rutas v3, secreto del webhook y eventos (503 si no). v2 no depende de ella. |
| `WHATSAPP_YCLOUD_AUTOREPLY_PILOT_ENABLED` | Primera condición para respuestas automáticas en YCloud. |
| `WHATSAPP_YCLOUD_ECHO_CONTRACTS` | Versiones del contrato de echoes que Mi Rubro admite. Vacía: no se puede atestiguar ninguna capacidad. |

## 4. Archivos afectados

| Archivo | Cambio |
|---|---|
| `apps/leads/models.py` | `Provider.YCLOUD`, `display_phone_e164`, nuevas restricciones de `AgentChannel`, `phone_identity_key`, `ycloud_exclusivity_conflict`, modelos `YCloudConnection`, `YCloudConnectionEvent`, `AgentCapabilityAttestation`. |
| `apps/leads/migrations/0024_ycloud_provider.py` (nuevo) | Ver §7. |
| `apps/leads/ycloud_preflight.py` (nuevo) | Preflight de solo lectura (servicio y migración). |
| `apps/leads/services/ycloud_connections.py` (nuevo) | Vinculación, rotación, revocación, restricciones, aprobación, atestación, contrato v3, secreto del webhook, eventos, bloque de Platform Admin. |
| `apps/leads/management/commands/ycloud_connection.py` (nuevo) | Operación administrativa (los secretos solo por variables de entorno o stdin, nunca impresos). |
| `apps/leads/services/whatsapp_authorizations.py` | Exclusión YCloud en `require_waba_isolation` (todas las vías de Meta), delegación de `channel_credential_problem`/`connection_ref`, v2 rechaza no-Meta, `agent_whatsapp_credential_v3`, clave aditiva `ycloud` en el detalle de Platform Admin. |
| `apps/leads/services/receptionist_config.py` | Revalidación de coexistencia YCloud al entregar la configuración al bot y al encender la atención. |
| `apps/leads/services/receiver.py` | `resolve_channel_by_phone` ya no filtra por proveedor (el pnid es único entre proveedores). |
| `apps/leads/services/human_messages.py` | `ycloud_connection_revoked` cierra la conexión (como la revocación de Meta). |
| `apps/leads/services/agent_instance_scope.py` | Un canal YCloud no se reasigna de instancia. |
| `apps/leads/services/privacy_requests.py` | `ycloud` en `NOT_COVERED` y en `outside_direct_control`. |
| `apps/leads/views.py`, `integration_urls.py` | 3 vistas HMAC nuevas (v3, secreto, eventos). La vista de configuración pasa la credencial que firmó. |
| `apps/leads/admin.py` | Proveedor `ycloud` no se elige al crear; canales YCloud de solo lectura; admins de solo lectura sin campos secretos para los modelos nuevos. |
| `apps/leads/management/commands/provision_agent.py` | `--provider` solo `whatsapp_cloud`. |
| `config/settings.py` | 4 banderas. |
| `apps/web/.../privacy-requests-panel.tsx` | Etiquetas `ycloud` (no cubierto / resultado). |
| `apps/leads/tests/test_privacy_requests_pr4_2.py` | Espera `ycloud` en `outside_direct_control`. |
| `apps/leads/tests/test_waba_isolation_pr3_2.py` | Helper de altas compatible con el esquema revertido a 0021 (ver §11). |
| `apps/leads/tests/test_ycloud_yc1.py` (nuevo) | Suite YC-1. |

Diff de archivos existentes: 15 archivos, +710 / −26 (`git diff --stat`). Nuevos: servicio 987 líneas, migración 537, preflight 101, comando 194, tests 1285, este documento.

## 5. Contrato para YC-2 (bot)

Todas las rutas bajo `/api/v1/integrations/agent/`, firma HMAC existente (`X-Agent-Key-Id`, `X-Agent-Timestamp`, `X-Agent-Request-Id`, `X-Agent-Signature`; método + ruta, nonce de un uso), autenticación y throttle **fail-closed**, `Cache-Control: no-store` y `Pragma: no-cache` también en errores. Con `AGENT_WHATSAPP_CREDENTIAL_V3_ENABLED=False` responden 503.

### 5.1 `GET channels/<phone_number_id>/whatsapp-credential/v3/`

Meta (`provider='meta'`): exactamente el cuerpo v2 + `contract_version: 3` + `provider`.

YCloud:
```json
{"ok": true, "contract_version": 3, "provider": "ycloud", "business_id": 33,
 "phone_number_id": "<pnid real de Meta>", "waba_id": "<waba>", "from_e164": "+549...",
 "api_key": "<API key YCloud>", "connection_ref": "<64 hex>", "connection_origin": "ycloud_coexistence",
 "endpoint_ref": "<64 hex>", "coexistence": true}
```
- Solo para la instancia autenticada dueña del canal; se revalida que el canal no cambió de instancia, comercio o número durante la lectura.
- Errores: `channel_disabled` (403, canal inactivo o revocado), `ycloud_connection_restricted` / `_revoked` / `_missing` / `_mismatch` (403), `ycloud_disabled` (403), resolución estándar para un número ajeno.
- `connection_ref` = sha256 de (conexión, generación): cambia con cada rotación. El bot debe atar cada envío y cada mensaje pendiente a él y **descartar** lo que pertenezca a otra generación.
- **v2 no se reemplaza**: el bot actual sigue con v2 y para un canal YCloud recibe 403 `credential_contract_unsupported` (nunca un token de Meta ni una API key). El bot migra a v3 explícitamente.

### 5.2 `GET ycloud/connections/<endpoint_ref>/webhook-secret/`

```json
{"ok": true, "contract_version": 1, "provider": "ycloud", "business_id": 33, "phone_number_id": "...",
 "waba_id": "...", "display_phone_e164": "+549...", "endpoint_ref": "<64 hex>",
 "webhook_endpoint_id": "<id YCloud>", "webhook_secret": "<secreto>", "connection_ref": "<64 hex>",
 "restricted": false}
```
- `endpoint_ref` **solo enruta** (es la parte de la URL del webhook entrante del bot). Autoriza: firma HMAC válida + que la conexión sea de **esa** instancia + canal activo y consistente + comercio habilitado + conexión no revocada.
- Desconocida, revocada, de otra instancia o de un comercio suspendido: **404 `ycloud_connection_unavailable` idéntico** (sin enumeración). Sin fallback a otra conexión ni al secreto anterior.
- Una conexión restringida sigue entregando el secreto (`restricted: true`) para poder verificar y registrar eventos; no autoriza envíos.

### 5.3 `POST whatsapp/ycloud-account-events/`

```json
{"contract_version": 1, "events": [
  {"event_id": "<id del evento YCloud>", "endpoint_ref": "<64 hex>", "kind": "waba_restricted",
   "waba_id": "...", "phone_number_id": "...?", "display_phone_e164": "+549...?",
   "occurred_at": "2026-12-22T10:00:00Z", "detail_code": "RESTRICTED_BIZ_INITIATED_MESSAGING?"}]}
```
Respuesta: `{"ok": true, "contract_version": 1, "results": {"applied": n, "recorded": n, "stale": n, "mismatch": n, "duplicate": n, "unknown_connection": n}}`. Entre 1 y 50 eventos; campos extra, tipos o fechas sin zona → 400. **Nunca payloads crudos de YCloud** (el bot normaliza y descarta el resto).

Mapeo sugerido para el bot (verificado contra la documentación oficial de YCloud, con fixtures ficticios en las pruebas; ver §10):

| YCloud | `kind` | Efecto en Mi Rubro |
|---|---|---|
| `whatsapp.business_account.updated` + `ACCOUNT_RESTRICTION` | `waba_restricted` (`detail_code` = `restrictionType`) | Restringe la conexión (alcance WABA), invalida la aprobación, pausa la atención |
| idem + `DISABLED_UPDATE` con `banState=DISABLE` | `waba_disabled` | idem |
| idem + `ACCOUNT_VIOLATION` | `waba_violation` | idem |
| idem + `DISABLED_UPDATE` con `banState=REINSTATE` | `waba_reinstated` | Solo se registra (`recovery_not_applied`) |
| `whatsapp.business_account.reviewed` `APPROVED` / `REJECTED` | `waba_review_approved` / `waba_review_rejected` | Solo se registra |
| (PENDING no está documentado) | `waba_review_pending` | Solo se registra |
| `whatsapp.business_account.deleted` | `waba_deleted` o `access_removed` (`detail_code` = `removedReason`, desconocidos se preservan) | Revoca la conexión, desactiva el canal, pausa la atención, cancela pendientes |
| `whatsapp.phone_number.deleted` | `phone_deleted` (+ `phone_number_id`) | Revoca **solo** si es el número de esta conexión |
| restricción de número (no documentada hoy) | `phone_restricted` | Restringe (alcance número) solo si es este número |
| `whatsapp.phone_number.quality_updated` | `phone_quality_changed` (`detail_code` = `qualityRating`) | Solo se registra |
| cualquier otro | `unknown` | Solo se registra |

Reglas: evento de otro número de la WABA → `mismatch` (nunca afecta a este canal); WABA distinta → `mismatch`; conexión revocada o anterior → `stale`; anterior a la creación de la conexión → `stale`; más de 10 min en el futuro → `stale`; restrictivo anterior a un levantamiento manual → `stale`; repetido → `duplicate`. Levantar una restricción es siempre manual (`--clear-restriction`) y **no restaura** la aprobación ni la atención.

### 5.4 Configuración del agente (existente)

En un canal YCloud, `GET .../receptionist-config/` agrega `channel.coexistence: true` y `config.automatic_attention_block` (motivo o `null`), y fuerza `automatic_attention_enabled: false` si hay bloqueo. Se revalida **en cada entrega** con la credencial HMAC que firmó. Canales de Meta: cuerpo sin cambios.

## 6. Decisiones de diseño

1. **v3 en ruta propia y detrás de bandera**: el bot productivo sigue con v2 sin cambio; no se sustituye ninguna respuesta v2.
2. **v2 rechaza YCloud** con un código explícito, en vez de devolver algo parecido a un token de Meta.
3. **Unicidad del pnid entre proveedores** (`agent_channel_active_pnid_any_provider_unique`) reemplaza `(provider, phone_number_id)`. Hoy solo existe `whatsapp_cloud`, así que es equivalente para los datos actuales.
4. **Número visible**: columna nueva, nulable. Unicidad activa sobre la clave de identidad `regexp_replace('^\+549([0-9]{10})$', '+54\1')` (móviles argentinos con o sin 9; fijos intactos; nunca se convierte 54→549).
5. **Canales no identificables** (activos sin número visible, hoy todos los de Meta): un índice único nulable no los protege. Estrategia conservadora: **cualquier** canal activo sin número visible bloquea toda alta YCloud (`channel_identity_unverifiable`) hasta completar su número (`--set-display-phone`, solo si estaba vacío y coincide con la evidencia de Meta si existe) o desactivarlo. Las vías de alta de Meta no completan el número automáticamente para no cambiar su comportamiento.
6. **Historia**: el pnid o el número visible con historia en **otro** comercio bloquean (no hay reasignación implícita). La historia propia no.
7. **WABA dedicada para YCloud**: ningún otro canal activo (de ningún comercio ni proveedor) ni alta de Embedded Signup en curso sobre su WABA o su número. La WABA de plataforma compartida de Meta (vía asistida) **no cambia**; no se impone una WABA por comercio en general.
8. **Capacidad de echoes**: no la declara el cliente ni el comercio. Es una **atestación de superadmin** atada a una `AgentCredential` ACTIVA concreta (key_id), a una versión de contrato que Mi Rubro admite (`WHATSAPP_YCLOUD_ECHO_CONTRACTS`, vacía) y a un `build_ref` (commit o digest de la imagen). En las solicitudes del bot se exige que la credencial que firma sea la atestiguada. Revocar la credencial o la atestación la anula.
9. **Aprobación por generación**: `autoreply_approved_generation` debe ser igual a `credential_generation`. Rotar, restringir, levantar una restricción o revocar la invalida (y la base lo exige).
10. **Respuestas automáticas** exigen, en orden: bandera piloto, YCloud habilitado, canal activo, conexión activa sin restricciones, aprobación vigente, capacidad atestiguada. Se revalida al encender la atención, al entregar la configuración al bot, y la vinculación exige la atención pausada. Rotación, revocación, restricción y retiro de aprobación **pausan** la atención; nada la reenciende.
11. **Revocación local, terminal e idempotente**: desactiva el canal, pausa la atención, cancela los mensajes del equipo pendientes (`whatsapp_disconnected`) y registra `provider_data_deleted: false`. No revoca nada en YCloud (paso manual documentado).
12. **Rotación sin ventana doble**: la generación nueva reemplaza a la anterior al instante; el endpoint nunca entrega el secreto viejo. Ver riesgo R4.
13. **`connection_ref` de YCloud** con dominio propio (`mirubro-ycloud-connection:v1:<conexión>:<generación>`), distinto del de Meta.
14. **Eventos de Meta (PROD-14)** siguen actuando solo sobre canales con `WhatsAppAuthorization`: nunca tocan canales YCloud.

## 7. Migración 0024 y rollback

Una sola transacción (`atomic = True`), en este orden:

1. `LOCK TABLE leads_agentchannel, leads_whatsappembeddedsignup IN SHARE ROW EXCLUSIVE MODE` con `lock_timeout = 5s` (sin altas concurrentes durante la validación).
2. **Preflight** (copia congelada de `ycloud_preflight.VALIDATE_SQL`): aborta sin modificar nada si hay dos canales activos con el mismo `phone_number_id` (de cualquier proveedor) o proveedores desconocidos.
3. Esquema: 3 modelos, `display_phone_e164`, reemplazo del índice único de pnid, índice funcional del número visible, CHECK de proveedor, formato y forma YCloud.
4. Funciones y triggers:
   - `leads_agentchannel_ycloud_guard` (BEFORE UPDATE): proveedor inmutable en **todas** las filas; identidad de un canal YCloud inmutable; un canal YCloud desactivado no se reactiva.
   - `leads_ycloudconnection_guard` (BEFORE INSERT/UPDATE): la conexión coincide con su canal; inmutables; revocada es terminal; la generación no baja; cambiar secretos exige generación nueva; aprobación solo de la generación actual y con estado activo.
   - `leads_agentchannel_ycloud_exclusivity`, `leads_ycloudconnection_coherence`, `leads_whatsappembeddedsignup_ycloud_exclusivity` (CONSTRAINT TRIGGER DEFERRABLE INITIALLY DEFERRED): reutilizan los locks y el nivel de aislamiento de 0022 (`leads_waba_isolation_lock`, `leads_waba_isolation_require_level`, solo READ COMMITTED). Cubren ORM, `bulk_create`, `update`, `bulk_update` y SQL directo.
5. `RunPython(noop, reverse=forbid_destructive_rollback)`.

**Compatibilidad con 0022.** No se modifica `waba_isolation_rule_v1` ni sus funciones (su hash sigue probado). Los triggers nuevos son adicionales: un alta de Embedded Signup sobre una WABA YCloud de otro comercio la rechaza 0022 (`waba_shared`) y la del mismo comercio la rechaza 0024 (`ycloud_connection_active`).

**Preflight manual** (solo lectura): `manage.py ycloud_connection --preflight` → `migration.compatible`, ids de los pares incompatibles y conteo de canales no identificables (informativo: no bloquea la migración, sí las altas).

**Rollback.**
- Sin datos YCloud (ninguna conexión, evento, atestación, canal YCloud ni número visible cargado): `manage.py migrate leads 0023_pr4_2_privacy_requests` revierte todo. Es no destructivo en ese caso.
- Con cualquiera de esos datos, la reversión **aborta** con `la reversión eliminaría datos YCloud (...)` y no toca nada. Revertir implica **eliminar** conexiones YCloud (y sus credenciales cifradas), eventos, atestaciones, canales YCloud y los números visibles cargados en canales de Meta: **no es una reversión no destructiva**. Procedimiento: (1) revocar las conexiones (`--revoke`); (2) exportar lo que se quiera conservar (auditoría ya queda en `AccessAuditLog`); (3) decisión humana explícita; (4) borrar a mano esas filas y vaciar `display_phone_e164`; (5) revertir. Alternativa preferida: dejar 0024 aplicada con las banderas apagadas (no tiene efectos sin datos YCloud).

**Fiscal B-01 en las pruebas.** Las migraciones fiscales 0002/0003 de la línea PROD-14 usan `condition=` (Django 5.1) y no aplican en Django 5.0 (B-01). **No se corrigió en este PR.** Para crear la base de pruebas se montan copias corregidas (`check=`) **fuera del repositorio**: `C:\Users\lucas\AppData\Local\Temp\claude\s\377455391449\scratchpad\yc1\fiscal-parche\` (las mismas de `infra/qa-prod14/patches`), en solo lectura sobre la imagen `mirubro-api:ef1cd6ab9032`, con el script `trun.sh` de la misma carpeta.

## 8. Privacidad

- `ycloud` agregado a `NOT_COVERED` del procedimiento de eliminación y a `outside_direct_control` del resultado; etiqueta en Platform Admin: «YCloud: copia de los mensajes del número en YCloud (desconectar no la elimina)». **No se declara** que desconectar o revocar elimine lo que YCloud almacenó (la auditoría registra `provider_data_deleted: false`).
- `history_import` fijo en `disabled` (CHECK y trigger): el bot no debe importar historial.
- **Corrección a YC-0**: conectar un número real a YCloud puede hacer que YCloud reciba conversaciones nuevas **aunque todavía no haya un webhook hacia nosotros**. Por eso la autorización expresa del comercio y la revisión del tratamiento de datos se exigen **antes de vincular** (en la operación de alta: `data_processing_reviewed=True` + referencia a la autorización escrita, sin datos personales), no solo antes de encender el bot. Esto no reemplaza la revisión legal (bloqueante B-L).
- Las credenciales no aparecen en serializers, admin, auditoría, logs, mensajes de error ni `__str__`/`repr` (probado).

## 9. Requisitos obligatorios para YC-2 (no implementados aquí)

1. Un 5xx de YCloud **no prueba** que el mensaje no salió.
2. Timeout, pérdida de conexión o respuesta ambigua = `outcome_unknown`: **sin reenvío automático**.
3. Reintentar solo resultados explícitamente seguros, con clave de idempotencia.
4. Conciliar estados contradictorios o fuera de orden (no solo por jerarquía creciente).
5. Deduplicación y persistencia del trabajo pendiente **atómicas o recuperables ante caídas**: un evento marcado como recibido no puede perderse sin llegar al procesamiento.
6. No ampliar unilateralmente la tolerancia de la firma a 6 h: validar antes los reintentos reales de YCloud y la protección contra replay.
7. Un echo de un mensaje propio que llega antes de persistir la respuesta de la API no debe crear una segunda conversación ni clasificarse mal.
8. Revalidar permisos y pausa **inmediatamente antes** de enviar.
9. Manejar el corte con inferencias o envíos en vuelo; no describirlo como instantáneo si queda una ventana residual.
10. Atar cada envío y pendiente a `connection_ref` y descartar los de otra generación; consumir v3 solo con `contract_version` explícito.
11. Normalizar eventos de cuenta/número al contrato v1 (§5.3) sin reenviar payloads crudos; preservar códigos desconocidos.
12. Obtener el secreto del webhook por `endpoint_ref` sin cachearlo más allá de la generación (`connection_ref`) y sin fallback.
13. Implementar el manejo de echoes de la versión de contrato que se agregue a `WHATSAPP_YCLOUD_ECHO_CONTRACTS` y entregar el `build_ref` para la atestación.

## 10. Verificación contra la documentación oficial de YCloud

Se leyó la página consolidada de ejemplos de webhooks de docs.ycloud.com (sobre `whatsapp.business_account.updated` y relacionados). Hechos usados: sobre `id/type/apiVersion/createTime`; `updateEvent` ∈ {`ACCOUNT_RESTRICTION` (con `restrictions[].restrictionType` y `expiration`), `ACCOUNT_VIOLATION`, `DISABLED_UPDATE` (`banState` DISABLE/REINSTATE), y otros informativos}; `business_account.reviewed` con `APPROVED`/`REJECTED`; `business_account.deleted` con `removedReason` (`ACCOUNT_DISCONNECTED`, `BUSINESS_DOWNGRADE`, `CHANGE_NUMBER`, `COMPANION_INACTIVITY`, `PRIMARY_INACTIVITY`, `USER_RE_REGISTERED`) y `removedInitiatedBy`; `phone_number.quality_updated` y `phone_number.deleted` (evento del número, no de la WABA).

**No confirmado** (queda para YC-3): que `whatsappPhoneNumber.id` sea el Phone Number ID de Meta; la lista completa de `updateEvent`; restricciones a nivel de número (hoy solo están documentadas a nivel WABA); estado PENDING de revisión. Las URLs por evento devolvieron la página de inicio y el catálogo exhaustivo no se leyó. Las pruebas usan **fixtures ficticios** del contrato normalizado, nunca payloads de YCloud.

## 11. Pruebas

Entorno: imagen `mirubro-api:ef1cd6ab9032` (Django 5.0.14, dependencias de PROD-14) con el `src` del worktree montado en solo lectura, PostgreSQL 16 descartable (tmpfs) y Redis en una red Docker interna, más las copias fiscales corregidas fuera del repositorio (§7). Salidas completas en `D:\traspasos\ycloud-yc1-2026-12-22\resultados\`.

| Corrida | Resultado |
|---|---|
| Base `apps.leads` en PROD-14 limpio (`863b084`, sin cambios) | **1534 tests, OK** (32 min 41 s) |
| `apps.leads` completo con YC-1 (1ª corrida) | 1627 tests, **2 errores**: `test_waba_isolation_pr3_2.MigrationTests` revierte hasta 0021 e inserta con el ORM, que ya incluye `display_phone_e164` |
| Corrección | Helper de ese test: con la columna ausente inserta con el mismo INSERT sin esa columna; una lectura pasa a `values_list` (sin cambiar lo que prueba) |
| `test_waba_isolation_pr3_2` + `test_ycloud_yc1` tras la corrección | **140 tests, OK** |
| `apps.leads` completo con YC-1 (corrida final, tras la corrección) | **1627 tests, OK** (32 min 22 s) = 1534 de la base + 93 nuevos |
| `test_ycloud_yc1` sola | **93 tests, OK** (la corrida de 94 tenía un test trivial que se quitó) |
| Otras apps que usan canales (`accounts` 02f2/02f3/02f5, `appointments.test_ai_usage_authorize_locks`, `billing.test_complimentary_extension_09d1`) | **74 tests, OK** |
| `manage.py check` | Sin problemas |
| `makemigrations --check --dry-run` | `No changes detected` |
| Frontend: `vitest` `privacy-requests-panel.test.tsx` | 8 tests, OK |
| Frontend: `eslint` del archivo tocado / `tsc --noEmit` | OK / OK |

Cobertura de `test_ycloud_yc1.py` frente a las 17 áreas obligatorias:

| Área | Clases / pruebas |
|---|---|
| 1. Compatibilidad con Meta | `CredentialContractTests.test_v2_and_v3_for_meta`, `CoexistenceTests.test_meta_agent_config_is_unchanged`, regresión completa |
| 2. Crear y revocar `YCloudConnection` | `LinkTests`, `CoexistenceTests.test_revocation_*`, `LinkTests.test_reconnection_after_revocation_creates_a_new_connection` |
| 3. Cifrado y no exposición | `SecretExposureTests` (filas, `str`/`repr`, logs capturados, auditoría, bloque de admin, Django admin de solo lectura), `assertCode` verifica que ningún error contiene secretos |
| 4. Contratos v2 y v3 | `CredentialContractTests`, `DefaultsTests.test_v3_routes_do_not_exist_with_flag_off` |
| 5. Autenticación/autorización del endpoint interno | `WebhookSecretEndpointTests` (sin firma, firma inválida, firma de otra ruta, otra instancia, desconocido, revocado, comercio suspendido, sin fallback, no-store) |
| 6. Aislamiento por comercio e instancia | `WebhookSecretEndpointTests.test_endpoint_ref_is_not_authentication`, `CredentialContractTests.test_other_instance_cannot_read_the_api_key`, `LinkTests.test_instance_dedicated_to_another_business`, `AccountEventsTests` (instancia ajena → `unknown_connection`) |
| 7. Exclusión mutua de proveedores | `MutualExclusionTests`, `EmbeddedSignupVsYCloudTests`, `DatabaseGuardTests` |
| 8. Altas y reactivaciones concurrentes | `ConcurrencyTests` (dos comercios el mismo número, doble envío, YCloud vs Meta en la misma WABA, dos reactivaciones del mismo pnid) |
| 9. Embedded Signup y vinculación asistida | `EmbeddedSignupVsYCloudTests`, `IdentityTests.test_embedded_signup_in_progress` / `test_terminal_embedded_signup_does_not_block`, `DatabaseGuardTests.test_reserving_signup_on_a_ycloud_waba` |
| 10. WABA de plataforma compartida | `IdentityTests.test_shared_platform_waba_for_meta_is_preserved`, `DatabaseGuardTests.test_meta_shared_platform_waba_still_works_at_db_level` |
| 11. Protección de coexistencia apagada por defecto | `DefaultsTests`, `CoexistenceTests.test_blocked_by_default_even_with_approval`, `test_yc1_has_no_compatible_bot` |
| 12. Sin activación sin aprobación válida | `CoexistenceTests.test_every_condition_is_required`, `test_attestation_requires_active_credential_and_valid_build`, `test_agent_config_revalidates_on_every_delivery` |
| 13. Invalidación al cambiar la conexión | `CoexistenceTests.test_enable_attention_when_everything_holds_then_rotation_pauses`, `test_approval_requires_active_connection_and_is_per_generation`, `AccountEventsTests.test_waba_restriction_applies_pauses_and_invalidates_approval`, `DatabaseGuardTests.test_connection_guards` |
| 14. Eventos de cuenta/número y alcance | `AccountEventsTests` (restricción, recuperación solo registrada, tardío, otro número, baja del número, baja de WABA, WABA distinta, anterior a la conexión, futuro, duplicado, inválidos, HTTP) |
| 15. Migraciones, preflight y rollback | `MigrationTests` (compatible, aplicar y revertir sin datos, rollback negado con conexiones o con números visibles, pnid duplicado y proveedor desconocido abortan sin tocar datos y aplican tras la corrección manual) |
| 16. Mensajes humanos y propuestas | `HumanMessagesAndReceiverTests` (generación, `connection_changed` tras rotar, cancelación al revocar, receiver acepta `lead.sync`), regresión de `apps.leads` (incluye propuestas de turno) |
| 17. Regresión `apps.leads` | Ver la tabla de arriba |

## 12. Limitaciones

- Sin interfaz en Platform Admin para YCloud (solo comando y la clave aditiva `ycloud` en el detalle del canal); el frontend solo agrega etiquetas de privacidad.
- La vinculación no verifica los ids contra YCloud ni Meta (los aporta el operador).
- Hoy **todos** los canales activos de producción son no identificables (no tienen número visible): antes de la primera alta YCloud hay que completar sus números (`--set-display-phone`) o la alta se rechaza.
- Una sola conexión YCloud vigente por comercio.
- Sin ventana de doble secreto en la rotación.
- Sin bot compatible: ningún canal YCloud puede tener respuestas automáticas en YC-1.

## 13. Riesgos pendientes

| # | Riesgo | Mitigación / dónde |
|---|---|---|
| R1 | `whatsappPhoneNumber.id` de YCloud podría no ser el pnid de Meta | Validar en YC-3; mientras tanto el bot puede enviar el número visible (`display_phone_e164`) y Mi Rubro lo compara por clave de identidad |
| R2 | Catálogo de eventos de YCloud incompleto | `unknown` se registra; revisar el catálogo exhaustivo en YC-2 |
| R3 | Carrera echo/bot | Requisitos 7–9 de §9; la atención queda bloqueada hasta atestiguar un bot que los cumpla |
| R4 | Rotación: webhooks firmados con el secreto anterior se rechazan hasta que YCloud firme con el nuevo | Rotar en YCloud y en Mi Rubro en el mismo paso operativo; validar reintentos en YC-3 |
| R5 | Eventos perdidos si el bot no los entrega | Sin reactivación automática; el operador puede restringir/revocar a mano |
| R6 | Datos en YCloud fuera del alcance de eliminación | Declarado en `NOT_COVERED`; revisión legal (B-L) |

## 14. Bloqueantes de producción

1. **B-01 fiscal** (migraciones 0002/0003 incompatibles con Django 5.0) — PR propio, no en YC-1.
2. **YC-2** (bot) implementado, revisado y probado; deploy del bot.
3. **YC-3**: prueba E2E aislada y prueba real con un número propio; validación de R1, R2, R4.
4. **B-L legal/datos**: autorización escrita del comercio, revisión del tratamiento de datos de salud, retención y transferencias de YCloud, acuerdo de tratamiento.
5. Completar el número visible de los canales activos de producción (o la alta se rechaza).
6. Backups y alertas (incluidas alertas sobre `YCLOUD_ACCOUNT_EVENT_APPLIED`).
7. Revisión y merge de PROD-14 + YC-1; deploy con 0024 y banderas apagadas; activar banderas solo para el piloto.

## 15. Estimación actualizada

| Etapa | YC-0 | Ahora |
|---|---|---|
| YC-1 | 3 a 4 días | Hecho en ~1 día de trabajo efectivo (más amplio que lo previsto: triggers, eventos, atestación); queda la revisión y sus correcciones: 0,5 a 1 día |
| YC-2 | 4 a 6 días | **5 a 7 días**: suma consumir v3/secreto/eventos, normalizar eventos y los requisitos 1–13 de §9 (outcome_unknown, conciliación, persistencia atómica, echoes antes de la respuesta) |
| YC-3 | 2 a 4 días | 2 a 4 días (sin cambios); depende de R1/R2/R4 y de tener una cuenta YCloud de prueba |
| Total técnico restante | — | **8 a 12 días hábiles**, más los bloqueantes de §14 que no dependen del desarrollo |
