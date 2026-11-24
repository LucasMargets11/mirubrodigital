# PUB-1B — Cobertura, Consumidor Final en Caja y rama publicable

| | |
|---|---|
| **Fecha** | 2026-11-23 |
| **Rama publicable** | `pub/chascomus-gestion`, creada desde `origin/develop` (`b8c23e8`). Worktree `mirubrodigital-pub` |
| **Rama de trabajo** | `feat/stock-availability-a`: `ce398e7` al empezar, `43b8110` al terminar. Sin reescritura: solo commits nuevos |
| **Sin hacer** | Push, PR publicado, merge remoto, despliegue y acceso al servidor |
| **Reemplaza** | PUB-1A §3.3 (procedimiento del servidor), que no se publica |

**Resultado.** La rama publicable tiene el mismo código que la rama de trabajo, en 4 commits y sin
datos del comercio. Sobre su código exacto:

- backend: 175 pruebas OK en una corrida;
- web: 411 pruebas OK;
- `tsc` sin errores;
- `makemigrations --check` sin cambios.

---

## 1. Cobertura reparada

Solo cambian pruebas. Ninguna expectativa se relajó para obtener verde.

| Grupo | Causa (PUB-1A §2.2) | Corrección | Qué se sigue comprobando |
|---|---|---|---|
| **G1** `inventory.test_stock_location_migration` | Mezclaba las hojas de otras apps con `inventory 0009`. `imports 0003` depende de `inventory 0012`, así que el plan quedaba mixto (`InvalidMigrationPlan`) | Vuelve solo `inventory` a 0009: Django desaplica lo que depende de 0010 o posteriores. Los estados se arman con las hojas del conjunto aplicado en cada punto | El rechazo de un saldo de otro negocio («Corregí manualmente») sin escrituras, y el backfill completo: principal por negocio, colisión de nombre, saldos cero y asignados. El `tearDown` restaura el grafo completo y **afirma** que no quedó nada sin aplicar |
| **G4** `sales.test_pos_sales` | Productos sin stock; C8 importaba `StockRecord`, que ya no existe | Saldo real (`ProductStock` en la principal) en el fixture. C8 usa ese saldo | C8: además de stock y venta, afirma que no hay movimientos ni pagos |
| G4 · A5 (empleado suspendido) | Esperaba 403. El contrato de autenticación es 401: `EmployeeTokenAuthentication` solo autentica empleados `ACTIVE`, igual que `/pos/me` y `/pos/health` en `accounts.test_pos_routes` | Espera 401 | Rechazo **sin escrituras**: sin venta, movimiento, pago ni auditoría `SALE_CREATED_POS`, y el stock queda igual |
| **G3** `catalog.test_rbac` | `create_user()` sin `username` | Fixture con `username` | Aislamiento entre negocios (404) y costo oculto sin permiso, sin cambios |
| **G2** `inventory.test_stock_writer_lock_order` | `sales.OrderItem` no tiene `ordering`. El orden B, A del fixture dependía del orden físico, que cambia con los `UPDATE` y con el espacio libre que dejan otras pruebas | La prueba fija el orden de entrega por `created_at`, que el fixture ya escalona. Es una sustitución con alcance de prueba de `_meta.ordering`; no cambia código de producción | El escritor recibe siempre B, A y debe bloquear A antes que B. La prueba sigue exigiendo solapamiento real (`pg_blocking_pids`) y ausencia de ciclo |
| G2 (hallazgo nuevo) | Con `CONN_MAX_AGE=600`, `close_old_connections()` dejaba abiertas las conexiones de los hilos. El runner no podía borrar la base de prueba (exit 1 con todas las pruebas OK) | Cada hilo cierra su conexión al terminar | — |
| Web `pos.test.tsx` | Buscaba «ID de negocio» (la pantalla dice «Código de negocio»). Respuestas de `fetch` sin consumir pasaban a los bloques siguientes | Etiqueta actual. `vi.restoreAllMocks()` antes y después de cada prueba del login y de `posGetCurrentCashSession`. Un único `vi.mock('next/navigation')` en el nivel superior (vitest ya lo elevaba) | Las mismas 44 pruebas |

**En lote** (las cuatro suites backend juntas, en la rama de trabajo): 47 OK, exit 0. Repetido en
la rama publicable dentro de la corrida de §5.

---

## 2. Consumidor Final en Caja

### 2.1 Contrato

`GET /api/v1/commercial/sale-rules/`

- **Permiso:** `create_sales`. Lo tiene Caja; no hace falta `manage_commercial_settings`, que Caja
  sigue sin tener.
- **Solo lectura:** `PATCH`, `PUT` y `POST` responden 405.
- **Respuesta:** solo las cuatro reglas que aplica `SaleCreateSerializer`:
  - `require_customer_for_sales`;
  - `block_sales_if_no_open_cash_session`;
  - `allow_sell_without_stock`;
  - `allow_negative_price_or_discount`.
- **Contrato reutilizado:** mismos nombres y tipos que `CommercialSettingsSerializer` (es una
  subclase con esos campos, solo lectura) y que el bloque `commercial_settings` del snapshot POS
  offline. Este último ya exponía tres de las cuatro reglas al POS.
- **Negocio:** el de la sesión (`HasBusinessMembership`). Un `bid` sin membresía vuelve al negocio
  propio (contrato existente de `resolve_request_membership`). Sin ninguna membresía, 403.

**Pantalla «Nueva venta»**

- Toma las reglas de ese endpoint.
- Las preferencias de pantalla (notas y aviso de stock bajo) se piden a `/commercial/settings/`
  **solo** si la sesión tiene `manage_commercial_settings`. Si no, usa los valores por defecto.
- Mientras las reglas no llegan, exige cliente (falla cerrada). Si fallan, muestra un aviso.
- El servidor sigue validando (`CUSTOMER_REQUIRED`).

### 2.2 Pruebas automatizadas

| Suite | Resultado |
|---|---|
| `business.tests.test_sale_rules_api` (nueva, 10) + `test_commercial_settings_api` (3) | 13 OK |
| Pantalla: `new-sale-consumer-final` (7, 3 nuevas) + `new-sale-product-search` (15) + `sale-customer-picker` (4) | 26 OK |

Las pruebas nuevas cubren:

- **Lectura:** Caja lee exactamente las cuatro reglas. Sigue con 403 en `/commercial/settings/`. Un
  rol sin `create_sales` recibe 403 y un anónimo se rechaza. Un cambio del dueño se ve en las reglas.
- **Escritura:** 405 en `/sale-rules/` y 403 en `/commercial/settings/`. La configuración completa
  queda idéntica.
- **Aislamiento:** cada negocio ve sus reglas. Un `bid` ajeno no devuelve las del ajeno. Un usuario
  sin membresía recibe 403.
- **Autoridad del servidor:** con la regla apagada, la venta sin cliente da 201. Encendida, 400
  `CUSTOMER_REQUIRED` sin venta nueva.
- **Pantalla:**
  - Caja nunca pide la configuración administrativa.
  - Las reglas mandan también para el administrador.
  - Si las reglas no cargan, aparece el aviso y se exige cliente.

### 2.3 HTTP y pantalla (entorno del ensayo, base descartable)

**Entorno**

- Base descartable del ensayo integrado y negocio ficticio.
- Usuario de caja de prueba nuevo (`cashier`), con credenciales generadas en esta sesión y fuera del
  repositorio.
- API y web montadas sobre la rama de trabajo, con el mismo código que la publicable.

| Comprobación | Resultado |
|---|---|
| Caja `GET /sale-rules/` | 200, cuatro campos |
| Caja `PATCH` / `PUT /sale-rules/` | 405 / 405 |
| Caja `GET` / `PATCH /commercial/settings/` | 403 / 403 |
| `X-Business-Id` de otro negocio, con la regla encendida **allí** y apagada en el propio | 200 con las reglas **propias** (apagada) |
| Regla encendida: `GET /sale-rules/` y venta sin cliente | `true`; 400 `CUSTOMER_REQUIRED`; ventas del negocio sin cambios |
| Pantalla, regla encendida | Consumidor Final muestra «Con cliente obligatorio no se admite Consumidor Final» y no se puede confirmar. La red muestra solo `/sale-rules/` (200), ningún `/commercial/settings/` |
| Pantalla, regla apagada | Consumidor Final sin aviso, producto agregado, «Confirmar venta» → `POST /sales/` **201**, venta sin cliente |

**Datos que dejó la prueba** en la base descartable:

- el usuario de caja de prueba;
- una venta a Consumidor Final por $50.000 (venta #8).

Para confirmar sin abrir una caja nueva, se apagó «caja abierta obligatoria» durante la prueba. Esa
regla y «Requerir cliente» quedaron como estaban.

**Trampa del entorno:** después de `next typegen`, el dev server devolvió 404 en las subrutas de
`ventas/` hasta un segundo reinicio. Además, `.next/dev/types/validator.ts` estaba truncado por una
escritura parcial y rompía `tsc`. Se apartó (artefacto ignorado) y el dev server lo regeneró.

---

## 3. Rama publicable

### 3.1 Referencias

| Ref | SHA |
|---|---|
| Origen: `origin/develop` | `b8c23e8` |
| Rama de trabajo al empezar (PUB-1A) | `ce398e7` |
| Rama de trabajo al terminar | `43b8110` (+4 commits: `74593ea`, `25b2e58`, `e194530`, `43b8110`) |
| Rama publicable | `pub/chascomus-gestion`: `1ab88bb`, `56f3a9b`, `eaca3df` y el commit de documentos que agrega este informe |

### 3.2 Commits de la rama publicable

| # | Commit | Contenido |
|---|---|---|
| 1 | `1ab88bb` feat(gestion) | `apps/` y `services/` de `ce398e7`, con los seis archivos de prueba ya saneados (§3.4). No contiene documentos |
| 2 | `56f3a9b` test(pub-1b) | Cherry-pick de `74593ea` (§1) |
| 3 | `eaca3df` fix(gestion) | Cherry-pick de `25b2e58` (§2) |
| 4 | docs | Extractos saneados del contrato y del estado, y este informe |

La historia granular (86 commits) queda solo en la rama de trabajo. Esos commits contienen los
documentos con datos del comercio y las versiones anteriores de los fixtures.

### 3.3 Inventario del cambio

`git diff --name-status origin/develop feat/stock-availability-a`: 253 archivos, solo en tres
áreas.

| Área | Archivos | En la publicable |
|---|---|---|
| `apps/web` | 130 (incluye `package.json` y `pnpm-lock.yaml`) | Todos, idénticos |
| `services/api` | 116 (14 migraciones nuevas, ninguna modificada) | Todos, idénticos |
| `docs/gestion-comercial` | 7 | 2 extractos saneados + este informe (§3.5) |

No hay cambios en la raíz, `infra/`, `generated/` ni otros directorios. Tampoco entran `media/`,
`.env`, archivos de ensayo (CSV, SQLite, dumps), `next-env.d.ts` ni `pnpm-workspace.yaml`, que
son cambios ajenos sin commitear en los checkouts.

### 3.4 Saneamiento del código (también aplicado en la rama de trabajo)

La revisión de los 35.000 renglones del diff encontró datos del comercio en **pruebas**:

- cuatro SKU del catálogo SH y una marca en los fixtures de importación;
- dos nombres de pila del personal en títulos y comentarios de pruebas.

Se reemplazaron por valores ficticios que conservan cada caso de prueba:

- espacios internos;
- dos SKU con el mismo nombre;
- duplicado sin distinguir mayúsculas;
- colorante retenido.

Las aserciones no cambiaron. Los commits son `e194530` y `43b8110`, verificados con
`imports.test_sh_catalog_import` + `test_sh_prices` (27 OK) y las pruebas web afectadas (16 OK).

**Búsquedas sobre el diff final** (categorías, sin reproducir valores):

| Búsqueda | Resultado |
|---|---|
| Patrón de CUIT | Solo números ficticios de prueba |
| Emails | Solo dominios `example.*`, `.test` o `.invalid` |
| Rutas locales (`D:\`, `C:\Users`, `Desktop`) | Ninguna |
| Teléfonos y DNI | Solo valores ficticios |
| Identificadores, SKU, organismos y nombres listados como reales en los documentos del comercio | Ninguno |
| Nombres de pila del personal | Ninguno (fuera del diff quedan nombres preexistentes de `develop`, en semillas de demo) |
| Claves, tokens y contraseñas con valor | Solo valores de prueba (`pass1234` y similares) |

### 3.5 Documentos

| Documento | En la publicable | Motivo |
|---|---|---|
| `CONTRATO_IMPORTACION_CHASCOMUS.md` | **Extracto saneado**: §7, §14, §15, §17, §18 y §19, con su numeración | Lo citan `imports/sh_*.py`. Sin CUIT, organismos, clientes, teléfonos, SKU ni identificadores reales, conteos del paquete, nombres de archivos de origen ni rutas. Las subsecciones de evidencia real (§15.2 y §15.4) quedan resumidas sin cifras |
| `ESTADO_ACTUAL_CHASCOMUS.md` | **Extracto**: §9 y §18 | Lo citan `sales/tests/test_pos_other_payment.py` y `treasury/sale_postings.py`. Esas dos secciones ya usaban datos ficticios |
| `PUB-1B_PUBLICACION_2026-11-23.md` | Nuevo | Este informe, escrito sin datos del comercio |
| `AUDITORIA_FUNCIONAL_CHASCOMUS.md`, `PLAN_PUESTA_EN_MARCHA_CHASCOMUS.md`, `ENSAYO_INTEGRADO_CHASCOMUS_2026-11-23.md`, `PUB-1A_PREPARACION_PUBLICACION_2026-11-23.md` | No | Operación del comercio y personal. Ningún código los cita. El procedimiento de PUB-1A queda reemplazado por §6 |
| `DISENO_FUNCIONAL_STOCK_UBICACIONES.md` | No | Ningún código lo cita, y sanearlo (2.300 renglones) queda fuera de este bloque. Se puede publicar después, saneado |

### 3.6 Comparación entre ramas

| Comparación | Resultado | Justificación |
|---|---|---|
| `git diff feat/stock-availability-a pub/chascomus-gestion -- apps services` | **Vacío** | Código idéntico. Las correcciones nuevas están en ambas ramas |
| Mismo diff, `docs/` | 2 modificados (extractos), 5 ausentes, 1 nuevo | Saneamiento documental (§3.5) |
| Código desde `ce398e7` (estado de PUB-1A) | 22 archivos | **8 de producción**, todos de §2: `business/{serializers,urls,views}.py`, `features/gestion/{api,hooks,types}.ts`, `new-sale-client.tsx` y `nueva/page.tsx`. **14 de prueba**: §1 (5), §2 (3 web + 1 backend) y §3.4 (6) |

---

## 4. Migraciones

- **Sin cambios respecto de PUB-1A §3.1.** PUB-1B no agrega migraciones; el endpoint de reglas es
  solo lectura.
- **Nuevas frente a `origin/develop` (14):**
  - `cash` 0009–0010;
  - `catalog` 0003–0004;
  - `customers` 0015;
  - `imports` 0001–0005;
  - `sales` 0010;
  - `treasury` 0010–0012.
- **Pendientes sobre el estado supuesto de producción (`master`, `4c7ebfe`): 71.** Incluyen las de
  Turnos, Leads, Mercado Pago y Ubicaciones de `b8c23e8`. La lista está en el runbook
  `docs/deploy/RELEASE_2026-11-13_TURNOS_PILOT.md` más las 14 nuevas.
- **Con datos:**
  - `inventory/0010`: aborta ante saldos de otro negocio;
  - `treasury/0012`;
  - `merchant_payments/0002`: cifra tokens y exige la clave;
  - `billing/0023`: requiere ventana;
  - `billing/0027`;
  - `appointments` 0012–0014.
- **Comprobado sobre la rama publicable:**
  - `makemigrations --check --dry-run`: *No changes detected*;
  - ninguna migración existente modificada;
  - sin números duplicados por app.

---

## 5. Verificaciones sobre el código exacto de la rama publicable

Worktree `mirubrodigital-pub` montado en contenedores descartables. Base de prueba de PostgreSQL de
compose y claves Fernet de prueba generadas para la corrida.

| Verificación | Resultado |
|---|---|
| Backend, **una sola corrida**: G1, G2, G3, G4, reglas de venta, configuración comercial, importación de catálogo y precios, movimientos por ubicación, CAJA-1 (`cash.test_caja1_protections`, `cash.test_cash_services`, `treasury.test_gestion_collections`, `treasury.test_sale_payment_postings`, `sales.test_pos_other_payment`, `reports.test_payments_report_pos` y `orders.test_order_checkout`) | **175 OK**, exit 0, en 7,5 min. La base de prueba se borró sin sesiones colgadas |
| Web (vitest): `features/pos`, `features/cash`, `features/reports`, `gestion/ventas`, productos IMP-1 y stock E | **411 OK** (42 archivos) |
| `next typegen` + `tsc --noEmit` | Sin errores |
| `makemigrations --check` | Sin cambios |

Siguen las fallas aceptadas en PUB-1A §2.2 (G5–G9: backfill histórico, plan `starter` en el
historial de clientes, borradores de restaurante, formato de metadatos y OCR/QR de gastos). No se
corrieron de nuevo porque este bloque no toca esos módulos.

---

## 6. Procedimiento del servidor (reemplaza PUB-1A §3.3)

Lo ejecuta quien tiene acceso. Se apoya en el runbook `docs/deploy/RELEASE_2026-11-13_TURNOS_PILOT.md`
y en los modos `precheck`, `migrate` y `postcheck` del entrypoint. `C` es
`docker compose -f infra/docker-compose.yml`.

### 6.1 Qué está corriendo de verdad

Un 404 en una ruta **no** prueba una versión: puede ser nginx, una ruta renombrada o un permiso.
Antes de decidir nada, registrar:

```bash
git -C <checkout> rev-parse HEAD; git -C <checkout> status --short | head    # código del checkout
$C ps --format '{{.Service}} {{.Image}} {{.Status}}'                           # servicios y su imagen
for s in api web celery-worker celery-beat; do
  docker inspect "$($C ps -q $s)" --format "$s {{.Image}} {{.Created}}"         # digest de la imagen EN EJECUCIÓN
done
docker image inspect infra-api:latest --format '{{.Id}} {{.Created}}'          # ¿coincide con la que corre?
$C exec -T api python manage.py showmigrations --plan > ~/pub1b-pre.migrations # migraciones APLICADAS
grep -c '\[X\]' ~/pub1b-pre.migrations; grep '\[ \]' ~/pub1b-pre.migrations | head
```

- **Versión real** = imagen en ejecución + migraciones aplicadas. El `HEAD` del checkout puede no
  coincidir con lo que se construyó.
- Si el checkout está sucio, o la imagen en ejecución es más vieja que `infra-api:latest`,
  registrarlo y decidir con ese dato.
- **Marcadores de versión por migración:**
  - `merchant_payments 0002` aplicada → los tokens ya están cifrados;
  - `inventory 0011` → stock por ubicación;
  - `appointments` → Turnos.
- El plan de 71 migraciones solo vale si el estado aplicado es el de `master`. Si no, recalcularlo
  con `showmigrations --plan` y la imagen nueva **sobre la copia** (6.3).

### 6.2 Clave de cifrado de Mercado Pago, sin imprimirla

```bash
# 1. Presencia y formato (no imprime la clave): E001 = falta, E002 = no es Fernet válida
$C run --rm --no-deps api precheck

# 2. Huella para comparar con la copia guardada fuera del servidor (8 hex del SHA-256, no la clave)
$C run --rm --no-deps api python -c "import hashlib,os; print(hashlib.sha256(os.environ['MP_TOKEN_ENCRYPTION_KEY'].encode()).hexdigest()[:8])"

# 3. Descifrado de prueba sobre la base (solo conteos; nunca valores)
$C run --rm --no-deps api python manage.py shell -c "
from django.db import connection
from apps.merchant_payments.crypto import MPTokenEncryptionError
from apps.merchant_payments.models import MercadoPagoConnection as M
with connection.cursor() as c:
    c.execute(\"select count(*), count(*) filter (where access_token like 'gAAAA%') from menu_mercadopagoconnection\")
    total, cifrados = c.fetchone()
ok = err = 0
for pk in M.objects.values_list('pk', flat=True):
    try:
        M.objects.only('access_token', 'refresh_token').get(pk=pk); ok += 1
    except MPTokenEncryptionError:
        err += 1
print('conexiones', total, 'cifradas', cifrados, 'descifran', ok, 'fallan', err)
"
```

**Interpretación**

| Situación | Qué hacer |
|---|---|
| `merchant_payments 0002` **sin aplicar** (tokens en claro) | El paso 3 no aplica todavía: dará `cifradas 0`. La clave debe existir, ser válida y estar guardada fuera del host **antes** de migrar. Se genera una sola vez (runbook) |
| `0002` **aplicada** y `fallan 0` | La clave del `.env` es la correcta. No se toca |
| `0002` aplicada y `fallan > 0` | **No reemplazar la clave.** Una clave nueva no descifra los tokens existentes y los deja inutilizables. Buscar la clave original (copia fuera del servidor, huella del paso 2) antes de seguir. No desplegar hasta resolverlo |
| Huella distinta de la registrada fuera del host | Mismo criterio: identificar cuál es la correcta con el paso 3 sobre la copia, nunca por descarte |

Una rotación de clave es un procedimiento aparte: descifrar con la vieja y cifrar con la nueva. Hoy
no hay comando para eso, y no entra en este despliegue.

### 6.3 Copia de producción aislada

La copia tiene datos reales: clientes con email y teléfono, conexiones de Mercado Pago, webhooks y
suscripciones. Nada que corra contra ella puede enviar, cobrar ni llamar afuera.

**Respaldo y restauración en una base nueva y vacía**, en el mismo PostgreSQL, sin tocar la operativa
(si la base es RDS, el mismo flujo con `-h` del RDS y además un snapshot):

```bash
$C exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > ~/pub1b-pre.dump
docker run --rm -i postgres:16-alpine pg_restore --list < ~/pub1b-pre.dump | grep -c 'TABLE DATA'   # > 0
DB=mirubro_copia_pub1b
$C exec -T postgres sh -c "createdb -U \"\$POSTGRES_USER\" $DB"   # falla si ya existe: nunca se reutiliza
$C exec -T postgres sh -c "pg_restore -U \"\$POSTGRES_USER\" --no-owner --no-privileges --exit-on-error -d $DB" < ~/pub1b-pre.dump
```

Los conteos «antes» se toman sobre la copia, con las consultas de §6.6.

**Entorno de la copia.** Un archivo `~/copia.env` propio. Los comandos sobre la copia usan
`docker run` con la imagen nueva y los dos archivos de entorno: el segundo gana sobre el `.env` real.
No se usa `compose run`, que toma el `env_file` del servicio:

```
POSTGRES_DB=mirubro_copia_pub1b
CELERY_BROKER_URL=redis://127.0.0.1:1/15      # broker inexistente: .delay() falla y no encola
CELERY_RESULT_BACKEND=redis://127.0.0.1:1/15
REDIS_URL=redis://127.0.0.1:1/15
CACHE_REDIS_URL=redis://127.0.0.1:1/15
EMAIL_BACKEND=django.core.mail.backends.locmem.EmailBackend
EMAIL_TRANSACTIONAL_ENABLED=false
EMAIL_MARKETING_ENABLED=false
CUSTOMER_DELIVERY_PROVIDER_EMAIL=fake
AWS_SES_FROM_EMAIL=
AGENT_INTEGRATION_ENABLED=false
AGENT_TAKEOVER_ENABLED=false
AI_USAGE_METERING_ENABLED=false
AI_USAGE_BILLING_PROVIDER=disabled
MP_ACCESS_TOKEN=
MP_CLIENT_SECRET=
MP_WEBHOOK_SECRET=
BASE_PUBLIC_URL=
```

`MP_TOKEN_ENCRYPTION_KEY` **no** se cambia en la copia: es la misma clave, para poder probar el
descifrado (6.2).

```bash
COPIA="docker run --rm --network <red_del_compose> --env-file services/api/.env --env-file $HOME/copia.env infra-api:<imagen_nueva>"
$COPIA printenv POSTGRES_DB CELERY_BROKER_URL    # confirmar que apunta a la copia ANTES de migrar
$COPIA precheck
$COPIA migrate                                   # medir la duración
$COPIA python manage.py showmigrations --plan | grep -c '\[ \]'   # 0
$COPIA postcheck
# conteos «después», backfills y 6.2 paso 3 con $COPIA python manage.py shell -c "..."
```

- **Sin tareas programadas:** nunca `up` de `celery-worker` ni `celery-beat` con la copia. Comprobar
  que ningún worker apunte a ella: `docker ps` muestra solo los servicios de producción, y su
  `POSTGRES_DB` es el operativo.
- **Sin mensajes ni cobros:** con el broker inexistente, una tarea encolada falla en el proceso que
  la encola y no sale nada. El correo queda en memoria, los envíos a clientes usan el proveedor
  falso, y Mercado Pago no tiene credenciales de plataforma ni URL pública para webhooks.
- **Sin llamadas externas:** si hace falta levantar la API contra la copia (humo de pantalla),
  hacerlo en otro puerto solo local, sin nginx, y en una red de Docker sin salida a internet
  (`docker network create --internal copia-net` con PostgreSQL conectado), o bloqueando la salida.
  No probar en la copia el checkout de Turnos ni la conexión OAuth de Mercado Pago: usan los tokens
  reales de los negocios.
- **Al terminar:** `dropdb` de la copia y borrar `copia.env`. El dump queda fuera del servidor.

**Si falla** la migración de la copia:

1. leer el error;
2. si es la clave, corregir y repetir (vía adelante);
3. si no, **borrar la copia y restaurar otra vez en una base vacía nueva**.

Producción no se toca hasta que la copia migre limpia y con conteos idénticos.

### 6.4 Producción

Ventana acordada (F5). Mismo orden que el runbook:

- registrar la versión (6.1);
- respaldo final verificado con `pg_restore --list`;
- drenar escritores:
  - `celery-beat` y `celery-worker`;
  - `api` y `web`;
  - sin comandos ni cron que escriban stock (corte de `inventory 0010/0011`);
- `run --rm api migrate` una sola vez;
- comprobaciones de 6.2 y de backfill;
- levantar servicios en orden;
- humos:
  - `/api/v1/inventory/transfers/` → 401 sin sesión;
  - Caja abre y cierra;
  - venta de prueba con su ingreso en Tesorería;
  - Caja vende a Consumidor Final con la regla apagada.

### 6.5 Recuperación

**Preferida: restaurar en una base vacía separada y verificarla antes de cambiar la conexión.**

1. `createdb mirubro_restore_<fecha>` (nueva, vacía) y `pg_restore --no-owner --exit-on-error` del
   respaldo final.
2. Verificar sobre la base restaurada:
   - conteos de §6.6 iguales al «antes»;
   - `showmigrations` igual a `~/pub1b-pre.migrations`;
   - 6.2 paso 3 con la clave **anterior** al despliegue, si `0002` ya estaba aplicada.
3. Con servicios detenidos, cambiar `POSTGRES_DB` del `.env` a la base restaurada y volver a
   imágenes y código anteriores (runbook, reversión).
4. Conservar la base fallida, renombrada, para diagnóstico. Borrarla después.

**Por qué no `pg_restore --clean --if-exists` sobre la base migrada.** `--clean` solo elimina los
objetos **que están en el dump**. Las tablas, secuencias, índices y tipos que crearon las migraciones
nuevas no están en el respaldo previo, así que sobreviven. Además, los `DROP` pueden fallar por
dependencias de esos objetos nuevos. El resultado sería una base mezclada, con el registro de
`django_migrations` del dump y tablas de una versión posterior. Si no hay otra opción que la base
original, primero hay que borrarla y recrearla vacía (`dropdb` + `createdb`), no limpiarla en el
lugar.

Revertir migraciones una por una tampoco es la vía:

- `inventory` no vuelve atrás con stock en dos ubicaciones;
- `merchant_payments` < 0002 deja los tokens en claro.


### 6.6 Consultas de control (antes y después, en la copia y en producción)

```sql
-- conteos: negocios, usuarios, productos, clientes, saldos, movimientos, ventas, pagos,
-- sesiones de caja, Tesorería y facturas; mismas cifras antes y después
select 'ventas', count(*), sum(total) from sales_sale;
select 'pagos', count(*), sum(amount) from cash_payment;
select 'tesoreria', count(*), sum(case when lower(direction)='in' then amount else -amount end) from treasury_transaction;
select 'saldos', count(*), sum(quantity) from inventory_productstock;
-- backfills
select count(*) from inventory_productstock where location_id is null;                       -- 0
select count(distinct business_id) from inventory_productstock ps where not exists
  (select 1 from inventory_stocklocation l where l.business_id = ps.business_id and l.is_primary); -- 0
select treasury_circuit, count(*) from sales_sale group by 1;                                -- histórico = legacy_total
select count(*) from menu_mercadopagoconnection where access_token not like 'gAAAA%';        -- 0 después de 0002
```

---

## 7. Borrador del PR (no publicado)

**Rama:** `pub/chascomus-gestion` → `develop`.

**Título:** `feat(gestion): stock por ubicación, importación SH, Caja y Tesorería por cobro`

```markdown
## Qué incluye
- Stock por ubicación: ubicaciones (alta, renombrado, desactivación y reactivación), traslados,
  entradas y compras con destino, stock e inventario por ubicación, valorización y POS con la
  ubicación principal.
- Importación SH por comandos (sin pantalla): catálogo inactivo con traza (IMP-1), clientes
  (IMP-2), aperturas por ubicación (IMP-3) y precios y costos aprobados. El importador `.xlsx`
  anterior queda bloqueado para esos negocios (P13).
- Caja: venta fraccionada, medio «Otro», cajas físicas con regla única de apertura, autor del
  cierre, filtros por caja y operador, y reporte de pagos por línea. CAJA-1: cerrar no cobra
  pendientes sin confirmación y «Cuenta corriente» no se acepta en cobros nuevos.
- Tesorería: ingreso por línea de pago, «Ventas por registrar» con recuperación, e ingreso al
  cobrar en ventas de Gestión.
- Nueva venta en Caja: `GET /api/v1/commercial/sale-rules/` (`create_sales`, solo lectura) expone
  las cuatro reglas que aplica la venta. El rol Caja puede vender a Consumidor Final cuando la
  regla está apagada, sin recibir `manage_commercial_settings`.

## Migraciones
cash 0009–0010, catalog 0003–0004, customers 0015, imports 0001–0005, sales 0010 y treasury
0010–0012. Con datos: treasury 0012. Sobre producción entran además las de `b8c23e8`: seguir el
runbook de Turnos y `docs/gestion-comercial/PUB-1B_PUBLICACION_2026-11-23.md` §6. Antes de
migrar: versión real, clave de Mercado Pago y migración sobre una copia aislada.

## Pruebas
Sobre esta rama: backend 175 OK (G1–G4, reglas de venta, importación, CAJA-1 y Tesorería, en una
sola corrida); web 411 OK; `tsc` y `makemigrations --check` limpios. Fallas preexistentes
aceptadas: PUB-1B §5.

## Notas para revisar
- La historia granular quedó fuera: contiene datos del comercio. Los documentos de
  `docs/gestion-comercial` son extractos saneados.
- Fuera de alcance: ARCA, cuenta corriente, cobro de pedidos de venta (P14) y activación masiva
  de productos.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
```

---

## 8. Pendiente

| # | Qué | Quién |
|---|---|---|
| 1 | Autorizar el push de `pub/chascomus-gestion` y abrir el PR con §7 | Mi Rubro |
| 2 | §6.1 y §6.2 en el servidor: versión real y clave | Quien tiene el servidor |
| 3 | §6.3: migración sobre la copia aislada, con conteos y duración | Quien tiene el servidor |
| 4 | Decisiones del comercio y carga real (contrato §18.10 y §19.9) | Comercio |
| 5 | Opcional: publicar el diseño de ubicaciones saneado | Mi Rubro |
