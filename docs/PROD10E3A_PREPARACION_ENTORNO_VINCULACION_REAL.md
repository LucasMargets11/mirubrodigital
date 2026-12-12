# PROD-10E3A — Preparación del entorno local para la vinculación real

Fecha: 2026-11-30. Mi Rubro `feat/recepcionista` (base `a3bdeb0`). Bot `feat/recepcionista` en `de7e932`.
Solo auditoría y documentación. Quedó todo como estaba:
- No se vinculó ningún número.
- No hubo escrituras en Meta ni en ninguna base de datos (lecturas en transacción `READ ONLY`).
- No se modificaron credenciales ni `.env`, no se activó la atención y no hubo despliegue.
- Los contenedores `postgres`, `redis` (Mi Rubro) y `dental-bot-postgres` se iniciaron solo para leer y se detuvieron al terminar.

## 1. Método

Se reutilizó la infraestructura existente:
- `infra/docker-compose.yml`.
- La imagen `mirubro-api-dev` con el código de la rama montado en solo lectura.
- `docker-compose.yml` del bot.
- Las rutinas de lectura del `.env` y del transporte de Graph de 10E2A/10E2C.

Hubo tres auditorías, todas en scripts temporales del scratchpad, sin versionar:
- **`.env`:** solo nombres de claves, vacíos, comparaciones de igualdad booleanas y la clase de cada URL. Ningún valor.
- **Base de Mi Rubro:** plan de migraciones pendientes, instancia del agente, verificación HMAC contra el `.env` del bot (resultado booleano), superadmin/MFA, comercios con Recepcionista e historia del número.
- **Meta, solo GET:** `/{APP_ID}/subscriptions`, para conocer la clase del callback y los campos suscritos.

## 2. Resultados

### 2.1 Mi Rubro: variables de entorno (`services/api/.env` del checkout principal)

| Variable | Estado | Impacto en la vinculación |
|---|---|---|
| `WHATSAPP_APP_ID`, `WHATSAPP_APP_SECRET`, `WHATSAPP_GRAPH_VERSION=v23.0` | Presentes | OK. El App Secret es **igual** al del bot |
| **`WHATSAPP_LINK_AGENT_INSTANCE_ID`** | **Falta** | **Bloqueante**: la vinculación responde `agent_instance_not_configured` |
| `AGENT_INTEGRATION_ENABLED` | `true` | OK |
| `AGENT_SECRET_ENCRYPTION_KEY` | Presente | OK: descifra la credencial HMAC actual |
| `AGENT_TAKEOVER_ENABLED`, `AGENT_TAKEOVER_KEY_ID`, `AGENT_TAKEOVER_SECRET` | Presentes; key y secret **iguales** a `MIRUBRO_INBOUND_*` del bot | OK |
| `AGENT_TAKEOVER_BASE_URL` | `http://<host.docker.internal>` | OK para el bot en el host |
| **`MFA_ENCRYPTION_KEY`** | **Falta** | **Bloqueante**: sin ella no se puede enrolar el MFA del superadmin |
| `MFA_BOOTSTRAP_ENABLED` | Falta; default `true` | Permite el primer enrolamiento |
| `AI_USAGE_METERING_ENABLED` | Falta; default `false` | No afecta la vinculación. Requerida para la operación con IA |
| `BASE_PUBLIC_URL` | Vacía | No afecta la vinculación |
| `FRONTEND_URL` | `http://<localhost>` | OK en local |
| `ADMIN_FRONTEND_URL`, `CSRF_TRUSTED_ORIGINS`, `REDIS_URL`, `CACHE_REDIS_URL`, `CELERY_BROKER_URL` | Faltan; los defaults de `settings.py` apuntan a `localhost:3000` y `redis://redis:6379` | OK con el compose |
| `DJANGO_DEBUG` | `true` | Aceptable en local; 10E1 recomienda `false` para pruebas reales |
| `WABA_ID`, `PHONE_NUMBER_ID`, `ACCESS_TOKEN` | Presentes, agregadas para los diagnósticos | No las usa Mi Rubro. El token del comercio se ingresa en el modal de vinculación, no por `.env` |

**El checkout de la rama (`mirubrodigital-release`) no tiene `services/api/.env`.** El compose usa `../services/api/.env`: si se levanta desde la rama, falta el archivo; si se levanta desde el checkout principal, compila `develop`, que **no tiene** PROD-03..10.

### 2.2 Mi Rubro: base local (`infra_postgres_data`)

| Verificación | Resultado |
|---|---|
| **Migraciones pendientes respecto de `feat/recepcionista`** | **38**, entre ellas: `accounts` 0033–0036, `business` 0027–0029, `billing` 0024–0030, `appointments` 0009–0017, `inventory` 0009–0012 y `leads` 0007–0017. Faltan `ReceptionistConfig`, `WhatsAppAuthorization`, `meta_verification` y los servicios de Recepcionista |
| Instancia del agente | 1, habilitada. **Coincide** con `MIRUBRO_AGENT_INSTANCE_ID` del bot |
| Credenciales HMAC | 2 activas. **La `key_id` y el secreto del bot coinciden** con una activa (verificado por descifrado; resultado booleano) |
| **Superadmin** | **0**: no hay ningún usuario `is_platform_staff` |
| MFA | Sin superadmin y sin `MFA_ENCRYPTION_KEY` |
| Comercios HQ | 4 |
| **Comercios con Recepcionista vigente** | **0**: solo hay 2 suscripciones `appointments` activas y ninguna `reception` |
| Historia del número de prueba | Sin canales con ese Phone Number ID. No hay vinculaciones incompatibles |

### 2.3 Bot

| Verificación | Resultado |
|---|---|
| **Checkout con `.env`** | Solo `agenterecep` (`develop`, `e8b70fb`), **40 commits detrás** de `de7e932`. El worktree `de7e932` **no tiene `.env`** |
| Variables requeridas por `de7e932` | Todas presentes salvo `AI_USAGE_METERING_ENABLED` (opcional) |
| Variables heredadas, eliminadas por 06C | Presentes: `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_WABA_ID`, `MIRUBRO_BUSINESS_ID`, `META_APP_SECRET`, `RECEPTION_WHATSAPP_NUMBER` (vacía) y `HANDOFF_NOTIFY_ENABLED`. `de7e932` las ignora, pero `WHATSAPP_ACCESS_TOKEN` es un secreto obsoleto |
| `NODE_ENV` | `development`. Con el bot expuesto por túnel, 10E1 exige `production` (`DevOnlyGuard`) |
| `BOT_ENABLED` / `WHATSAPP_REPLY_MODE` | `true` / `openai` |
| `MIRUBRO_SYNC_ENABLED`, `MIRUBRO_TAKEOVER_ENABLED`, `MIRUBRO_HUMAN_MESSAGES_ENABLED` | `true` |
| `MIRUBRO_BASE_URL` | `http://<localhost>`. Coherente con el bot en el host y la API publicada en `127.0.0.1:8000` |
| Base del bot (`agenterecep_postgres_data`) | 23 migraciones aplicadas. **Faltan 5** de `de7e932`, incluidas `conversation_tenant_identity` (05A) y `channel_state_per_business` (06C) |
| Proceso del bot y túnel | Sin procesos `node` ni `ngrok` en ejecución |

### 2.4 Callback de Meta (GET `/{APP_ID}/subscriptions`)

| Campo | Valor |
|---|---|
| Objeto | `whatsapp_business_account`, activo |
| Callback | `https`, host **ngrok**, ruta **`/webhooks/whatsapp`** (la del bot) |
| Campos suscritos | Incluye **`messages`**, además de alertas, calidad, plantillas, `calls` y `security` |

**Exposición HTTPS:**
- El callback apunta a un dominio ngrok que hoy **no está activo**: no hay túnel en ejecución.
- El servicio `ngrok` del compose de Mi Rubro (perfil `tunnel`) expone **la API (`api:8000`)**, no el bot. Para los webhooks hace falta un túnel al **puerto del bot** con el mismo dominio configurado en Meta. Si el dominio es efímero, hay que actualizar el callback en el App Dashboard.
- El callback **no se necesita para vincular**. Sí para la suscripción de 10C2 con eventos útiles y para cualquier prueba de mensajería.

## 3. Diagnóstico

**NO-GO** para vincular hoy desde Platform Admin.

Lo que ya está listo:
- recursos de Meta (10E2C);
- App Secret compartido entre Mi Rubro y el bot;
- instancia del agente y credencial HMAC coherentes con el bot;
- credenciales de takeover;
- número sin historia en Mi Rubro;
- callback HTTPS apuntando a la ruta correcta.

### Bloqueantes concretos

| # | Bloqueante | Componente |
|---|---|---|
| E1 | El entorno ejecutable no corresponde a la rama: la API del compose principal compila `develop`, y la rama no tiene `.env` | Mi Rubro |
| E2 | 38 migraciones sin aplicar en la base local | Mi Rubro |
| E3 | Falta `WHATSAPP_LINK_AGENT_INSTANCE_ID`; debe ser igual a `MIRUBRO_AGENT_INSTANCE_ID` del bot | Mi Rubro |
| E4 | No hay superadmin y falta `MFA_ENCRYPTION_KEY` | Mi Rubro |
| E5 | No hay comercio de prueba con Recepcionista vigente ni `ReceptionistConfig` | Mi Rubro |

**No bloquean la vinculación, pero sí los pasos siguientes (suscripción y mensajería):**
- **B-1:** el bot corre desde `develop` y su base tiene 5 migraciones pendientes respecto de `de7e932`.
- **B-2:** no hay túnel del bot activo.
- **B-3:** `NODE_ENV=development` con exposición pública.
- **B-4:** `BOT_ENABLED=true`. La atención queda pausada por Mi Rubro, pero conviene dejarlo en `false` hasta el slice operativo.
- **B-5:** variables heredadas del bot, entre ellas un token global obsoleto.
- **B-6:** la WABA sigue en `BLOCKED` por el método de pago (10E2C), para la mensajería iniciada por el negocio.

## 4. Procedimiento mínimo (no ejecutado; lo autoriza el administrador)

Todo con la infraestructura existente, sin herramientas nuevas.

1. **Entorno de la rama (E1).**
   - El administrador copia `services/api/.env` y `apps/web/.env` del checkout principal a `mirubrodigital-release`. Los `.env` están ignorados por git.
   - Levanta desde `mirubrodigital-release/infra`. Así comparte la base `infra_postgres_data`, porque el proyecto también se llama `infra`.
2. **Respaldo y migraciones (E2).**
   - Respaldar primero: `docker compose up -d postgres` y `pg_dump` dentro del contenedor.
   - Migrar con el entrypoint existente: `docker compose run --rm --no-deps api migrate`. Hace el migrate seguro y los post-checks.
   - Alternativa sin tocar la base de desarrollo: un proyecto de compose aparte (`-p`), con una base propia.
3. **Variables de Mi Rubro (E3, E4),** en `services/api/.env` de la rama:
   - `WHATSAPP_LINK_AGENT_INSTANCE_ID`: el mismo valor que `MIRUBRO_AGENT_INSTANCE_ID` del bot.
   - `MFA_ENCRYPTION_KEY`: una clave Fernet nueva, como indica el comentario de `settings.py`.
   - Opcional: `AI_USAGE_METERING_ENABLED=true` y `DJANGO_DEBUG=false`.
4. **Servicios:** `docker compose up -d --build postgres redis api web celery-worker celery-beat`.
5. **Superadmin (E4).**
   - Un usuario existente, o uno creado con el registro normal, con `AccountProfile.is_platform_staff=True` e `internal_role='superadmin'`. No hay un comando dedicado: se hace con `manage.py shell` y queda auditado en el reporte.
   - Login en `/admin` con bootstrap y enrolamiento TOTP.
   - `python manage.py check_mfa_bootstrap` para confirmar.
6. **Comercio de prueba (E5).**
   - `python manage.py seed_reception_catalog`, si el catálogo no está.
   - Desde Platform Admin, «Agregar Recepcionista» a un cliente de prueba existente (09E) o hacer el alta de uno nuevo.
   - Completar «Configuración del agente» (03B/08C).
   - La atención automática queda **pausada** por defecto (09C1); no tocarla.
7. **Comprobaciones previas en Platform Admin:**
   - la tarjeta de Recepcionista muestra la configuración y el consumo;
   - «Conexiones WhatsApp» está vacía.
8. **Vinculación (fuera de este slice, PROD-10E3B):** desde «Vincular número», con WABA ID, Phone Number ID y token del usuario del sistema.
   - El token se pega solo en el modal y no se guarda en otro lugar.
   - Resultado esperado: canal activo con evidencia `verified` (`platform_type=CLOUD_API`).
9. **Después de vincular (slices posteriores, autorizados):**
   - bot desde `de7e932` con su `.env` (B-1, B-3, B-4, B-5) y `npx prisma migrate deploy`;
   - asignación de conversaciones heredadas si las hay (05A);
   - túnel al bot (B-2);
   - suscripción de la app central (10C2);
   - prueba de mensajería, con la condición del pago (B-6).

**Criterio de GO para PROD-10E3B (vincular):**
- E1–E5 resueltos;
- `showmigrations` sin pendientes en la rama;
- superadmin con MFA;
- cliente con Recepcionista vigente, configuración lista y atención pausada;
- `WHATSAPP_LINK_AGENT_INSTANCE_ID` igual a la instancia del bot.

## 5. HEAD

HEAD final: el commit de este reporte en `origin/feat/recepcionista`.
