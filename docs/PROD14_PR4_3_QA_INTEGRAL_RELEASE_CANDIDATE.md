# PROD-14 · PR 4.3 — QA integral y release candidata

Fecha: 2026-12-22. Estado: **release candidata con bloqueantes** (ver §10 y §11). PR sin commits hasta revisión; sin push, merge ni deploy.

Este PR no agrega funcionalidades. Valida de punta a punta lo implementado en PROD-14 (PR 1 a PR 4.2) en un entorno descartable y deja el procedimiento reproducible. Todo lo que figura acá se ejecutó contra datos ficticios, con Meta y OpenAI simulados, sin conexión con producción y sin correos reales.

> **Advertencia de alcance.** Una simulación de Meta **no valida** el comportamiento real de Meta (Embedded Signup, webhooks, códigos de error, App Review). Donde un resultado depende del comportamiento real, se marca **[SIM]**.

---

## 1. Arquitectura del entorno

Todo vive en `infra/qa-prod14/` (proyecto Compose `prod14-qa`, ver `README.md` de esa carpeta).

```
                     red qa-internal (internal: true, SIN salida a Internet)
 ┌──────────┐   HTTPS (CA de prueba)   ┌──────────────────────────────┐
 │  driver  │ ───────────────────────▶ │ edge (nginx)                 │
 │ (pruebas)│                          │ alias DNS: graph.facebook.com│
 └────┬─────┘                          │  api.openai.com              │
      │                                │  recepcionista.qa.test       │
      │ HTTP                           │  api.qa.test                 │
      ▼                                └──┬──────────┬───────────┬────┘
 ┌──────────┐  HMAC qa-takeover-k1  ┌─────▼───┐  ┌───▼────┐  ┌───▼─────────┐
 │ mr-api   │ ────────────────────▶ │  bot    │  │ mock   │  │ mr-api      │
 │ gunicorn │ ◀──────────────────── │ NestJS  │  │ Meta + │  │ (callbacks) │
 │ mr-worker│  HMAC qa-agent-k1     │ Prisma  │  │ OpenAI │  └─────────────┘
 │ mr-beat  │                       └────┬────┘  └────────┘
 └──┬───┬───┘                            │
    │   │                           ┌────▼──────┐
 ┌──▼┐ ┌▼──────┐  ┌─────────┐       │bot-postgres│
 │PG │ │ Redis │  │ mailpit │       └───────────┘
 │MR │ └───────┘  │ (SMTP)  │
 └───┘            └─────────┘
 Frontend real: next dev en localhost:13000 contra la API en localhost:18000.
```

- **Mi Rubro**: imagen real del commit candidato (API, worker y beat con la misma imagen), PostgreSQL 16 propio, Redis 7, Celery worker y beat.
- **Recepcionista (agenterecep)**: imagen real del commit candidato, PostgreSQL 16 propio, migraciones con su imagen `-migrate`.
- **HMAC real** entre ambos sistemas con secretos de prueba generados por `gen-runtime.sh` (nunca los de producción). Webhook de Meta firmado con `X-Hub-Signature-256` y un app secret de prueba.
- **Meta y OpenAI simulados** por `mock/mock_meta_openai.py`, detrás de un nginx que termina TLS con una CA de prueba. Los contenedores no tienen salida: `net_check.py` verificó que resolver un host real falla (`EAI_AGAIN`) y que los alias apuntan al borde.
- **Correo**: mailpit como único receptor (`OPERATIONS_EMAIL=ops-qa@qa.test`).
- **Datos**: tres comercios ficticios (`qa-consultorio-a/b/c`), dueños `qa-owner-*`, admins `qa-superadmin` y `qa-operations` con MFA TOTP de prueba, teléfonos `549115555…`, WABAs `810…00N`.

| Comercio | Tipo de conexión | WABA |
|---|---|---|
| A | Embedded Signup [SIM] | propia |
| B | Embedded Signup [SIM] | propia |
| C | Plataforma (WABA compartida de Mi Rubro, asistida) | compartida |

## 2. Versiones

| Componente | Versión candidata | Imagen | Base de upgrade |
|---|---|---|---|
| Mi Rubro API/worker/beat | `ef1cd6a` (rama PR 4.2) | `mirubro-api:ef1cd6ab9032` (`2849ee2eff69`) | prod `11bbcfe1dd63` |
| Mi Rubro API (solo QA) | `ef1cd6a` + **parche de entorno** | `mirubro-api:ef1cd6ab9032-qa-parche-fiscal` (`f732db1f2238`) | — |
| Recepcionista | `501b0aa` | `agenterecep:501b0aa43198` (`adcc90a44925`), `-migrate` (`42388222cf6a`) | `562c03808456` |
| Frontend web | `ef1cd6a` | `next dev` (Next 16.1.6, webpack); build de producción en §6 | — |
| PostgreSQL / Redis | 16.15 / 7.4.11 | oficiales | — |
| Django | 5.0.14 | — | — |
| Graph API | `v23.0` (`WHATSAPP_GRAPH_VERSION`) | — | — |

**Código original vs parche de entorno.** La imagen original `ef1cd6ab9032` **no migra** en una instalación nueva (§5, B-01). Para poder probar el resto se construyó una capa QA (`patches/Dockerfile.qa-fiscal`) que reemplaza solo las migraciones fiscales 0002 y 0003 cambiando `condition=` por `check=` en `CheckConstraint`. El resto del código es el original. La corrección propuesta queda en `patches/fiscal-migrations-django50.patch` para un PR independiente; **no se aplicó en este PR**.

Mi Rubro `ef1cd6a` incluye el merge de develop `04bcb47` (fiscal, PR #14): el salto desde producción agrega 13 migraciones (accounts 0038, fiscal 0001–0007, leads 0019–0023). El bot agrega 2 (`20261221120000_human_message_connection_ref`, `20261222120000_privacy_erasure`).

## 3. Escenarios

| # | Área | Script | Etapa de banderas |
|---|---|---|---|
| E0 | Red aislada, salud | `net_check.py`, `e2e_smoke.py` | off / whatsapp |
| E1 | Migraciones: instalación nueva y upgrade | `qa.sh fresh`, `upgrade-check.sh` | off |
| E2 | WhatsApp de punta a punta (s01–s11) | `e2e_whatsapp.py` | whatsapp |
| E3 | Revocación, reconexión, mensajes de la conexión vieja | `e2e_reconnect.py`, `e2e_reconnect2.py` | whatsapp |
| E4 | Multi-tenant A/B/C, permisos admin, triggers | dentro de E2/E3 + `monitoring.py violacion` | whatsapp |
| E5 | Payload a OpenAI y logs | `openai_payload.py` | whatsapp |
| E6 | Privacidad etapa 1 (consulta) | `privacy.py prep/consulta/meta_b` | consulta |
| E7 | Privacidad etapa 2 (ejecución) | `privacy.py ejecucion/ejecucion_d/parcial_*`, `privacy_replay.py` | ejecucion |
| E8 | Monitoreo y alertas | `monitoring.py` (base, credencial, violacion, recuperacion, parcial), `escalate*.py`, `webhook_down.py` | whatsapp + alertas |
| E9 | Roles de PostgreSQL | `roles-rehearsal.sh` | — (servidor propio) |
| E10 | Backup, eliminación y restauración | `backup-rehearsal.sh` | ejecucion |
| E11 | Frontend real | navegador contra `localhost:13000` | whatsapp |

## 4. Resultados y evidencia

Evidencia en `infra/qa-prod14/.runtime/evidence/` (logs `*.log` y JSON por etapa; no se versiona, se regenera con los scripts). Cada `FALLA` se analizó: se separa **defecto del producto**, **expectativa errónea de la prueba** y **comportamiento por diseño**.

### 4.1 Red, migraciones y arranque

| Prueba | Resultado |
|---|---|
| Sin salida a Internet desde driver y bot; alias al borde; salud bot y MR 200 | OK |
| Upgrade MR `11bbcfe1dd63` → candidato: 288 → 301 migraciones | OK (con parche fiscal, B-01) |
| Triggers `leads_agentchannel_waba_isolation` y `leads_whatsappembeddedsignup_waba_isolation` presentes; 8 constraints `privacy_req_*` | OK |
| Revertir leads → 0018 y accounts → 0037, reaplicar | OK |
| `makemigrations --check` | Sin cambios |
| Upgrade bot `562c038` → `501b0aa` (31 migraciones) | OK |
| Instalación nueva de ambos y arranque con **todas las banderas apagadas** | OK. El migrate de MR tarda 10–12 min en esta máquina (cargada); sin errores |
| Imagen **original** en instalación nueva | **FALLA** — B-01 |

### 4.2 WhatsApp de punta a punta (E2: 39/40, E3: 12/14)

Funciona como se diseñó [SIM]:

- Readiness del Embedded Signup; cancelación; un alta cancelada no se puede reanudar.
- Vinculación de A y B: suscripción del webhook por WABA con el token de **esa** WABA. El alta exige la atención automática **pausada** (`automatic_attention_must_be_paused`) y solo Platform Admin puede cambiarla.
- B no puede vincular la WABA de A (`waba_shared_with_other_client`); los códigos de ES son de un solo uso.
- Recepción y respuesta por comercio con su propia credencial; un lead por comercio; A no ve el lead de B (404).
- Derivación a humano con motivo; toma de control (el agente calla), mensaje humano desde el CRM, propuesta de turno creada y enviada, liberación y reanudación del agente.
- Pausa de la atención automática: sin respuesta automática.
- `account_update` `PARTNER_REMOVED`: B queda inválida e inactiva.
- Desconexión por el dueño: `subscribed_apps` DELETE; ninguna respuesta posterior; B no puede desconectar a A (404).
- Revocación (error 190): la primera vez se **registra** el rechazo; al confirmarse, la autorización pasa a `invalid`. Un mensaje humano con credencial inválida devuelve 409 `whatsapp_disconnected`.
- Desconectar y volver a vincular crea una autorización nueva. Un mensaje pendiente de la conexión vieja **no** sale por la nueva, y un contacto nuevo se atiende.
- Admin: el dueño recibe 403; superadmin con MFA entra; el listado no expone tokens; el chequeo de aislamiento da 0 violaciones.

Análisis de las fallas:

| Falla | Clasificación |
|---|---|
| E2 s08 (revocación dentro de la misma corrida): el paciente ya estaba derivado y el bot pausado, así que no hubo envío | Prueba: se repitió en `e2e_reconnect*.py` con un paciente nuevo, OK |
| E3: volver a vincular por ES con la credencial inválida todavía asociada → `channel_credential_conflict` | **Por diseño** (`whatsapp_link._check_existing`). Hallazgo de **documentación**: el runbook PR 4.1 §7.2 dice «pedir al comercio que vuelva a vincular» sin aclarar que antes debe **desconectar**. Ver §5, D-01 |
| E3: «autorización nueva distinta» | Consecuencia de la anterior; tras desconectar y volver a vincular, OK (`e2e_reconnect2` 6/6) |

### 4.3 Payload de OpenAI y logs (E5: 7/7)

- `store:false` en todas las llamadas.
- Claves de primer nivel: `input, instructions, max_output_tokens, model, store, temperature, text` (salida `json_schema`).
- Sin teléfono, sin ids internos ni UUID en el payload; compatible con turnos, leads y derivación.
- Logs de bot, mr-api, worker y beat: 0 textos de pacientes, 0 teléfonos, 0 respuestas del modelo (`logs_content.txt`). Siguen en los logs de entrega el `wamid` y el texto de error de Meta (ya documentado en PR 4.2, fila 10).

### 4.4 Privacidad en dos etapas (E6, E7)

**Etapa 1, consulta** (ejecución apagada): `consulta` 8/10 y `meta_b` 6/6.

- Identificación insuficiente: bloquea la simulación (409 `invalid_state`) y se cierra como `rejected`; un método no admitido da 400.
- C verificada: la simulación inventaría ambos sistemas.
  - MR: leads 1, agent_messages 2.
  - Bot: leads 1, messages 2, conversations 1, integration_outbox 1.
  - Declara no cubiertos: meta_whatsapp, ai_provider, database_backups, operational_logs.
- Ejecutar con la bandera apagada → 403 `execution_disabled`, nada borrado.
- Callback de Meta con firma válida → `{url, confirmation_code}`; firma inválida → 400.
- El callback **no** crea solo la solicitud: el equipo registra la B con el código del callback. La B no tiene simulación propia (`meta_request_has_no_scope`); se trabaja con hijas.
- Las 2 fallas de `consulta` se debieron a que la etapa de banderas había apagado `META_DATA_CALLBACKS` (error del entorno); repetidas en `meta_b`, OK.

**Etapa 2, ejecución** sobre datos ficticios: `ejecucion` 15/16, `ejecucion_d` 7/7, parciales 4/4, `privacy_replay` 2/3.

| Prueba | Resultado |
|---|---|
| C coordinada: MR sin lead; bot sin conversación ni mensajes; tombstone en el bot sin teléfono en claro | OK |
| Otros contactos, otros comercios, **Turnos y Clientes** intactos | OK |
| Reejecutar una completa → 409 | OK |
| Cambio de alcance después de aprobar → aprobación anulada (`data_changed`), nada borrado; con simulación nueva se completa | OK |
| Concurrencia: dos ejecuciones simultáneas → una efectiva, la otra 409 `execution_in_progress` | OK |
| D (Recepcionista IA de B entera): exige atención pausada **y** canal desconectado (impedimentos `automatic_attention_enabled`, `channel_still_active`); con ambos resueltos, B en 0 en ambos sistemas, A y C intactos | OK |
| Meta B con hija ejecutada → queda `scope_resolved`, **nunca** «completada» | OK |
| Bot caído durante la ejecución → `partially_completed` (`http_502`), marcada para intervención y detectada por monitoreo; al reintentar con el bot arriba se completa y verifica ambas bases | OK |
| Conversación nueva posterior al borrado → se atiende como contacto nuevo | OK |
| **Mensaje tardío con fecha de Meta anterior al corte** → se guarda de nuevo en bot y MR | **FALLA — B-03** |
| **Reintento de Meta con el mismo `wamid` después del borrado** → el contenido eliminado vuelve a aparecer | **FALLA — B-03** |

### 4.5 Monitoreo y alertas (E8)

Bandera de alertas encendida **solo** en el entorno descartable, tiempo simulado con el parámetro `now`, correo a mailpit.

| Señal | Detección | Dedup | Escalada | Notificación | Recuperación |
|---|---|---|---|---|---|
| Credencial inválida o revocada | `whatsapp.credential_review.b3` | — | — | panel | — |
| Webhook caído | borde responde 502; Meta reintenta y el reintento se procesa una vez | — | — | **no ejercitada** (ver abajo) | OK |
| Alta interrumpida | `whatsapp.signup_stalled` | OK (1 abierta tras 2 corridas) | — | panel + mail | OK |
| Desconexión escalada | tras 8 reintentos (`meta_unavailable`) → `whatsapp.disconnection_escalated` | — | OK | panel | — |
| Tarea vencida | `task.retry_whatsapp_disconnections.overdue` (+40 min, beat detenido), `task.purge_whatsapp_signup_secrets.overdue` | — | — | panel | — |
| Latido faltante | `task.check_whatsapp_waba_isolation.missing` a +27 h (advertencia) | — | a +75 h crítica | mail | `condition_cleared` |
| Violación de aislamiento (controlada) | `whatsapp.isolation_violation` crítica | — | — | panel + mail crítico | se resuelve al quitarla |
| Privacidad parcial | `whatsapp.privacy_partial_execution` | — | — | panel | al completar |

- Correo: solo a `ops-qa@qa.test`, sin teléfonos, WABA, tokens ni URLs de Meta; el filtro de `receptionist_ops_alert` descarta líneas con datos sensibles.
- La violación se insertó como superusuario del servidor descartable (`session_replication_role=replica`): es la única forma de saltear los triggers. El rol de aplicación no puede hacerlo (§4.6).
- `monitoreo/base` 11/12: la falla esperaba un `channel.*` de PROD-13F cuando ya no había canales activos con credencial inválida (B estaba desconectado). Es una expectativa errónea de la prueba; la etapa `credencial` lo cubrió.
- **No ejercitado**: la detección de webhook caído de PROD-13F (`monitor.sh`) tiene los nombres de contenedor de producción fijos y lee el log de nginx del host. Se documenta como pendiente de ensayo en el host real (§10, T-06).

### 4.6 Roles de PostgreSQL (E9: 30/30)

Servidor `roles-pg` propio y descartable, con una copia de la base QA (ficticia). Se aplicó el SQL de PR 4.1 §6.3 más `mirubro_backup`. **No se tocó ningún rol de producción.**

- **Propiedad**: tablas, secuencias y funciones de 0022 pasan a `mirubro_owner`.
- **`mirubro_app`** puede hacer DML, y no puede:
  - `DISABLE TRIGGER` ni `DROP TRIGGER`;
  - `CREATE OR REPLACE` de la función del trigger ni `ALTER FUNCTION`;
  - `SET session_replication_role`;
  - `TRUNCATE`, `CREATE TABLE`, `DROP TABLE`;
  - leer otra base del servidor.
  - `migrate` con el rol de aplicación falla con `InsufficientPrivilege`, como corresponde.
- **Django y Celery** con `mirubro_app`: `check`, el chequeo de aislamiento y las tareas programadas (aislamiento, reintentos, purga) funcionan.
- **`mirubro_migrator`** (rol `mirubro_owner`): revierte leads → 0022 y reaplica. La tabla recreada queda de `mirubro_owner` y la app tiene DML por `DEFAULT PRIVILEGES`. El migrador no puede crear roles.
- **`mirubro_backup`**: no puede escribir; `pg_dump --no-owner --no-privileges`. La restauración como `mirubro_owner` deja los 2 triggers habilitados, y Django y el chequeo funcionan con `mirubro_app`.
- **Reversión** (PR 4.1 §6.4): `REASSIGN OWNED BY mirubro_owner TO mirubro`; el usuario histórico vuelve a operar.
- El bot sigue con su usuario sobre su propia base: no comparte servidor ni roles con MR.

### 4.7 Backup, eliminación y restauración (E10: 14/15)

| Paso | Resultado |
|---|---|
| 1–2. Datos ficticios y backup T0 de ambas bases | OK |
| 3. Eliminación de P7 **después** del backup | OK |
| 4. Registro independiente exportado fuera de la base respaldada, firmado con HMAC, sin teléfono en claro | OK, con la salvedad de B-02b |
| 5. Restauración aislada de T0 con los servicios detenidos: P7 vuelve (riesgo esperado) y la solicitud ya no existe en la base | OK, demuestra por qué hace falta el registro |
| 5b. Registro adulterado | Rechazado (`REJECTED_bad_hmac`) |
| 6–7. Reaplicación con alcance y **corte originales**, reinstalando tombstones en MR y bot | OK, con **herramienta solo QA** (B-02) |
| 8. Verificación: MR y bot sin P7; tombstones con el corte original (no ampliado); otros contactos intactos; conversación nueva aceptada | OK |
| 8. «Evento tardío anterior al corte no resucita a P7» | **FALLA — B-03** (mismo defecto que §4.4) |

### 4.8 Frontend real (E11)

`next dev` del commit candidato contra la API QA, con el dueño ficticio de A. La sección «Mi agente» muestra:

- la desconexión escalada con su explicación;
- la atención automática «Pausada» y la indicación de que solo la cambia el equipo de Mi Rubro;
- el botón «Conectar WhatsApp Business».

Captura en `evidence/frontend/mi-agente-desconexion-escalada.jpg`. El botón **no se pulsó**: abre el SDK de Facebook, que en este entorno no existe y que no se debe simular como integración real.

## 5. Bugs, hallazgos y correcciones acotadas

En este PR **no se corrigió código de producto**. Todo lo que sigue queda como hallazgo con su corrección propuesta.

| Id | Tipo | Descripción | Corrección propuesta | Bloquea |
|---|---|---|---|---|
| **B-01** | Bug preexistente (develop/fiscal) | Las migraciones `fiscal` 0002 y 0003 usan `CheckConstraint(condition=…)` (Django ≥ 5.1); con Django 5.0.14 falla: `TypeError: … unexpected keyword argument 'condition'`. Afecta a toda instalación o upgrade desde el commit candidato | PR independiente: `check=` (`patches/fiscal-migrations-django50.patch`) o subir Django, con su propio ensayo | **Deploy** de `ef1cd6a` |
| **B-02** | Brecha de procedimiento | PR 4.2 §11.5 pide reaplicar las eliminaciones tras una restauración «con una simulación y aprobación nuevas», pero la simulación siempre usa corte = ahora. Eso **amplía** la autorización original, lo que la consigna prohíbe. No hay comando soportado para reaplicar con el corte original | PR independiente: comando de gestión `reapply_privacy_erasures --register …` (verificar HMAC; reinstalar tombstones; inventario y ejecución con corte y alcance originales; nunca ampliar). Base: `driver/restore_reapply.py` | Activar **ejecución** en producción |
| **B-02b** | Brecha de diseño | Al completar, MR descarta `subject_phone_encrypted`. Un registro exportado después no permite reaplicar una C. El ensayo lo capturó **antes** de ejecutar (diseño propuesto, no comportamiento actual) | Escribir el registro independiente en la misma operación de ejecución, con el identificador cifrado y la clave fuera de la base | Ídem B-02 |
| **B-03** | **Bug** (privacidad) | Tras un borrado completo, un evento de Meta del contacto anterior al corte vuelve a crear datos: un reintento con el mismo `wamid` o un mensaje con `timestamp` viejo. Causas: (1) el bot deduplica por `wamid` contra mensajes guardados, que ya no existen; (2) el bot sella los mensajes con la hora de recepción, no con el `timestamp` de Meta, así que el filtro de MR (`receiver._apply_erasure_tombstones`, `sent_at > cutoff` y `opened_at <= cutoff`) no los descarta. Contradice PR 4.2 §11.5 («mensajes enviados antes del corte… se descartan») | En el bot, al recibir: si existe `PrivacyErasure` para (comercio, `phoneRef`), descartar sin guardar los mensajes con `timestamp` de Meta ≤ `cutoffAt`, y propagar ese `timestamp` como `sentAt`. Test pg de reintento con el mismo `wamid` | Activar **ejecución** en producción |
| D-01 | Documentación | El runbook PR 4.1 §7.2 omite que, con una credencial inválida aún asociada, el comercio debe **desconectar** antes de volver a vincular (`channel_credential_conflict`) | **Corregido** en PR 4.1 §7.2 (cierre de PR 4.3) | No |
| D-02 | Configuración | `OPERATIONS_EMAIL` tiene por defecto una dirección real en `settings`. En QA se fijó una de prueba | Sin valor por defecto real, o exigirlo cuando las alertas están encendidas | No (revisar al activar alertas) |
| D-03 | Operación | El migrate nuevo de MR tarda 10–12 min en una máquina cargada | Medir en el ensayo sobre copia de producción y dimensionar la ventana | No |
| D-04 | Versión | MR usa Graph `v23.0`. Embedded Signup v2 y v3 quedaron obsoletas el 2026-10-15 y la documentación indica v4. La versión del SDK del frontend viene de readiness | Verificar la configuración de ES (v4) en la App antes del piloto real | App Review |

Correcciones hechas **solo en el entorno QA** (no son producto): la capa del parche fiscal, el resolver de nginx, el entrypoint de openssl, la medición de uso, el período de suscripción en la semilla, los timeouts del driver, el header Origin para el chequeo CSRF de admin y la espera de la ventana TOTP.

## 6. Tests y builds

| Qué | Resultado |
|---|---|
| Harness QA (scripts de §3, incluidos roles y backup) | 171 verificaciones registradas: 162 OK y 9 FALLA, varias repetidas luego con éxito; todas analizadas en §4 |
| `upgrade-check.sh` (MR y bot, con revert) | OK |
| `roles-rehearsal.sh` | 30 OK, 0 fallas |
| `backup-rehearsal.sh` | 14/15 (B-03) |
| `makemigrations --check` | Sin cambios |
| Suites unitarias de MR y bot | No se volvieron a correr en este PR: no hubo cambios de código. Referencia: resultados del cierre de PR 4.2 (`ef1cd6a`, `501b0aa`), con sus fallas preexistentes conocidas ya listadas allí |
| Imagen API `ef1cd6ab9032` | Construye; no migra en instalación nueva (B-01) |
| Build web de producción (`build-images.sh ef1cd6a web --ensayo`) | OK (§6.1) |

### 6.1 Build web

`bash infra/build-images.sh ef1cd6a web --ensayo` (Next 16.2.3, Turbopack): compila en 2,3 min, pasa TypeScript y genera 158 páginas estáticas. Exit 0; imagen `mirubro-web:ef1cd6ab9032-ensayo-no-desplegar`, no desplegable porque lleva URLs ficticias. Log: `evidence/web-build-ensayo.log`.

Los errores de build de Next registrados en PRs anteriores **no se reproducen** en `ef1cd6a`. La imagen desplegable debe construirse con el archivo real de `NEXT_PUBLIC_*` del entorno, ese build no está ensayado acá. Avisos no bloqueantes: `middleware` → `proxy` (deprecación) y `caniuse-lite` desactualizado.

## 7. Plan de deploy (no ejecutado)

**Prerrequisitos (Go/No-Go §11):**

- B-01 resuelto en un PR propio y reconstruida la imagen API;
- imágenes construidas fuera del host (`infra/build-images.sh`), cargadas con `docker load`, nunca `pull` ni `latest`;
- todas las banderas PROD-14 **apagadas** en ambos `.env`.

| Paso | Acción | Validación / criterio de parada |
|---|---|---|
| P0 | Registrar commits e imágenes (sha12 y digest) de MR y bot; `compose config` de ambos | Coinciden con lo ensayado |
| P1 | Backups verificables de **ambas** bases (`backup.sh data pre-deploy-<sha12>`, PROD-13E) y copia del registro de eliminaciones fuera del host | Si falla, no se sigue |
| P2 | En MR actual: `check_whatsapp_waba_isolation` | Con 0 violaciones se sigue; con alguna, **parar**: la 0022 crea triggers que la rechazarían |
| P3 | **Bot primero**: `infra/recepcionista/deploy.sh deploy 501b0aa43198` (stop-first, backup pre-deploy, migraciones Prisma una vez, salud, 1 contenedor, sin publicación externa) | Si falla la migración, el bot queda detenido (no hay atención automática). Ver rollback R-B |
| P4 | Verificar el bot con MR viejo: salud, `takeover` y `agent-event` HMAC, bandera de privacidad apagada | Errores HMAC o 5xx → R-B |
| P5 | **Mi Rubro**: mantenimiento, detener API, worker y beat (todos los escritores), job `migrate` único con la imagen nueva | Falla → R-M (schema) |
| P6 | Post-migrate: 301 migraciones; 2 triggers habilitados; 8 constraints `privacy_req_*`; `makemigrations --check` | Faltante → R-M |
| P7 | Arrancar API, worker y beat con la imagen nueva; `check --deploy`; salud | Falla → R-M |
| P8 | Roles de PostgreSQL (PR 4.1 §6.3): **cambio separado**, en otra ventana, ensayado en `roles-rehearsal.sh` | Reversión §6.4 |
| P9 | Pruebas post-deploy sin banderas: login, Turnos, Clientes, admin con MFA, chequeo de aislamiento, tareas del beat con latido | Cualquier regresión → R-M |

**Orden de activación de banderas** (cada paso con un día de observación y su criterio de parada):

1. `WHATSAPP_OPS_ALERTS_ENABLED` (antes, fijar `OPERATIONS_EMAIL`, D-02).
2. `META_DATA_CALLBACKS_ENABLED`, con las URLs ya cargadas en la App de Meta.
3. `WHATSAPP_EMBEDDED_SIGNUP_ENABLED` + `NEXT_PUBLIC_…`, solo para el piloto y después de App Review (§9).
4. Privacidad, etapa de consulta: `WHATSAPP_PRIVACY_REMOTE_ENABLED` (MR) + `MIRUBRO_PRIVACY_ENABLED` (bot).
5. Privacidad, ejecución: `WHATSAPP_PRIVACY_DELETION_EXECUTION_ENABLED` + ejecución en el bot. **Solo** con B-02, B-02b y B-03 resueltos.

**Criterios de parada generales:**

- cualquier violación de aislamiento;
- errores HMAC sostenidos;
- una alerta crítica sin explicación;
- una solicitud de privacidad parcial que no se completa al reintentar;
- datos de pacientes en logs.

## 8. Plan de rollback

Se distinguen tres niveles. **Ninguna vuelta atrás puede resucitar datos eliminados ni perder evidencia de eliminación.**

| Nivel | Cómo | Restricciones |
|---|---|---|
| **Código** (R-M / R-B) | Volver a la imagen anterior (`11bbcfe1dd63` / `562c03808456`) **sin** revertir el esquema, si el esquema nuevo es compatible hacia atrás. Banderas apagadas | El código viejo ignora tablas nuevas. Ensayo pendiente: arrancar la imagen vieja sobre el esquema nuevo en QA (T-05) |
| **Schema** | MR: `migrate leads 0018` y `accounts 0037` (ensayado), `fiscal zero` si corresponde. Bot: Prisma no revierte; restaurar el backup pre-deploy del bot | Revertir 0023 **borra** `PrivacyRequest` y tombstones. Antes: exportar el registro independiente (B-02b) y conservar los tombstones fuera de la base. No revertir 0023 si hubo eliminaciones ejecutadas |
| **Datos** | Restaurar el backup pre-deploy (PROD-13E) | Si hubo eliminaciones entre el backup y la restauración: **reaplicar** desde el registro con el corte original (B-02) **antes** de reconectar el bot y Meta, como en el ensayo §4.7. El bot restaurado arranca en cuarentena (PROD-13E.1) hasta la reaplicación |

**Coordinación:**

- Si hay que volver atrás con MR, el bot nuevo es compatible con MR viejo (P4), así que el bot se mantiene.
- Si vuelve el bot, MR nuevo debe quedar con las banderas de privacidad apagadas: el bot viejo no tiene `PrivacyErasure`.

**Ensayo sin producción:** `upgrade-check.sh` (upgrade y revert de MR y bot) más `backup-rehearsal.sh` (restauración y reaplicación). Pendiente: T-05.

## 9. Meta App Review

Fuente: documentación oficial de Meta for Developers, consultada el 2026-12-22. Aplica a App ID `2388667031614146` y Config ID `1511215147599636`. **No se envió nada a Meta ni se modificó la App.** Nada de la evidencia de este PR puede presentarse como integración real: todo es [SIM].

**Se puede preparar sin verificación del negocio:**

- [ ] Configuración de Facebook Login for Business:
  - Client OAuth, Web OAuth, Enforce HTTPS, Embedded Browser OAuth, Strict Mode y Login with JS SDK;
  - dominios permitidos y redirect URIs, solo HTTPS.
- [ ] Configuración de Embedded Signup **v4**: plantilla «WhatsApp Embedded Signup», listener `WA_EMBEDDED_SIGNUP` (D-04).
- [ ] Intercambio del code del lado del servidor (vence en 5 min), `subscribed_apps` y `register` con PIN (implementado [SIM]).
- [ ] Webhook `account_update` suscripto (implementado [SIM]).
- [ ] Datos básicos de la App: display name, email de contacto, ícono, categoría y propósito.
- [ ] URLs públicas de términos, **política de privacidad** y **eliminación de datos**. Los textos legales siguen pendientes y no se publican en este PR.
- [ ] Callback de eliminación de datos: `signed_request` HMAC-SHA256 que responde `{url, confirmation_code}`, con una página de estado legible (implementado [SIM]).
- [ ] Guion y entorno para los videos: uno por permiso. `whatsapp_business_messaging`: un mensaje enviado desde la App que llega a WhatsApp. `whatsapp_business_management`: crear una plantilla. Sin capturas.

**Requiere verificación del negocio (bloqueante de negocio):**

- [ ] Business Verification del portfolio de Mi Rubro.
- [ ] App Review con Advanced Access para `whatsapp_business_messaging` y `whatsapp_business_management` (Use cases → Customize → WhatsApp → Tech Provider onboarding; respuesta en unas 24 h).
- [ ] Access verification como Tech Provider.
- [ ] Pasar la App a Live.
- [ ] Límite de onboarding: 10 cuentas nuevas por 7 días móviles hasta completar los tres pasos; luego 200.

**No confirmado en la documentación** (consultar a Meta): el callback de desautorización, el detalle de la access verification, las credenciales de prueba para revisores y la exigencia literal de «sin mocks» en los videos.

## 10. Bloqueantes

| Id | Tipo | Bloqueante |
|---|---|---|
| T-01 | Técnico | B-01: migraciones fiscales vs Django 5.0 (deploy) |
| T-02 | Técnico | B-03: datos recreados por eventos tardíos o reintentos de Meta (ejecución de privacidad) |
| T-03 | Técnico | B-02 y B-02b: reaplicación con el corte original y registro independiente (ejecución de privacidad) |
| T-04 | Técnico | Build web con los valores reales de `NEXT_PUBLIC_*` (el de ensayo pasa, §6.1) |
| T-05 | Técnico | Ensayar el rollback de código (imagen vieja sobre esquema nuevo) |
| T-06 | Técnico | Ensayar `monitor.sh` (webhook caído) en el host real; PROD-13F tiene los nombres de producción fijos |
| T-07 | Técnico | Ensayar el migrate sobre una copia de producción y medir la ventana (D-03) |
| N-01 | Negocio | Business Verification, App Review, access verification y App Live (§9) |
| N-02 | Negocio | Prueba con un número y WABA reales del piloto, que solo puede hacerse después de N-01. Única validación real de Meta |
| L-01 | Legal | Política de privacidad, términos y página de eliminación publicados; razón social y CUIT de Mi Rubro (no se inventan) |
| L-02 | Legal | Períodos de retención definitivos (no se fijan en este PR) y procedimiento para logs y backups (fuera de cobertura en la simulación) |

## 11. Checklist Go/No-Go

**Deploy con todas las banderas apagadas** (habilita P0–P9):

- [x] Upgrade y revert ensayados (MR y bot)
- [x] Instalación nueva con banderas apagadas
- [x] Aislamiento multi-tenant, triggers y permisos admin
- [x] Roles de PostgreSQL ensayados en un servidor descartable
- [ ] **T-01** migraciones fiscales → **No-Go hasta resolver**
- [x] Build web de producción (ensayo); falta el build con los valores reales (T-04)
- [ ] T-05 rollback de código ensayado
- [ ] Backups pre-deploy verificados (en la ventana real)

**Activar WhatsApp (Embedded Signup) para el piloto:**

- [x] E2E simulado de vinculación, mensajería, derivación, desconexión y revocación
- [x] Payload de OpenAI con `store:false`, sin teléfonos ni ids, y logs limpios
- [x] Monitoreo y alertas (salvo `monitor.sh`, T-06)
- [ ] N-01 y N-02 → **No-Go hasta resolver**
- [x] D-01 runbook corregido
- [ ] D-02 `OPERATIONS_EMAIL`

**Activar la etapa de consulta de privacidad:**

- [x] Identificación, simulación, rechazo y Meta B, sin borrar nada
- [ ] L-01 página pública de eliminación

**Activar la ejecución de privacidad:**

- [x] Ejecución coordinada, parciales, reintentos, concurrencia, cambios tras aprobar, D, Meta B como `scope_resolved`, Turnos y Clientes preservados
- [ ] **T-02 (B-03)** → **No-Go hasta resolver**
- [ ] **T-03 (B-02, B-02b)** → **No-Go hasta resolver**
- [ ] L-02

**Conclusión:** la release candidata es reproducible y su comportamiento simulado es correcto en casi todo lo planificado. **No-Go** para deploy mientras no se resuelva B-01. **No-Go** para la ejecución de privacidad mientras no se resuelvan B-02, B-02b y B-03. El resto queda condicionado a los bloqueantes de negocio y legales, que no dependen del código.
