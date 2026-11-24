# PUB-1B — Cobertura, Consumidor Final en Caja y rama publicable

| | |
|---|---|
| **Fecha** | 2026-11-23 |
| **Rama publicable** | `pub/chascomus-gestion`, creada desde `origin/develop` (`b8c23e8`). Worktree `mirubrodigital-pub` |
| **Rama de trabajo** | `feat/stock-availability-a`: `ce398e7` al empezar. Último commit de código: `43b8110`. Después, solo commits de documentación (§3.1). Sin reescritura |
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
| Rama de trabajo, último commit **de código** | `43b8110`. Desde `ce398e7` suma 4 commits de código: `74593ea`, `25b2e58`, `e194530` y `43b8110` |
| Rama de trabajo, commits **solo de documentación** | `db66fd4` copia este informe (versión inicial) a la rama de trabajo. Le sigue el commit que copia esta revisión del procedimiento. Ninguno toca `apps/` ni `services/`: `git diff 43b8110 db66fd4` es solo este archivo |
| Rama publicable | `pub/chascomus-gestion`: `1ab88bb`, `56f3a9b`, `eaca3df`, `857e056` (documentos e informe inicial) y el commit que agrega esta revisión del §6 |

### 3.2 Commits de la rama publicable

| # | Commit | Contenido |
|---|---|---|
| 1 | `1ab88bb` feat(gestion) | `apps/` y `services/` de `ce398e7`, con los seis archivos de prueba ya saneados (§3.4). No contiene documentos |
| 2 | `56f3a9b` test(pub-1b) | Cherry-pick de `74593ea` (§1) |
| 3 | `eaca3df` fix(gestion) | Cherry-pick de `25b2e58` (§2) |
| 4 | `857e056` docs | Extractos saneados del contrato y del estado, y este informe (versión inicial) |
| 5 | docs | Revisión del §6: orden del corte, comandos que no migran, copia aislada desde el inicio, guarda de la base efectiva y evidencia del ensayo |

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

Lo ejecuta quien tiene acceso al servidor. Se apoya en el runbook
`docs/deploy/RELEASE_2026-11-13_TURNOS_PILOT.md`.

**Convenciones**

- `C` es `docker compose -f infra/docker-compose.yml`.
- `NET` es la red del compose. Se obtiene con
  `docker inspect mirubro-api --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}{{end}}'`.
- `IMG` es la imagen nueva con etiqueta propia (6.0).

La sección 6.7 separa lo que se ensayó en local de lo que solo se puede comprobar en el servidor.

### 6.0 Comandos que pueden migrar y comandos que no

La imagen `runtime` arranca siempre por `docker-entrypoint.sh` (`ENTRYPOINT`).

- **Modos que no migran:** `precheck` y `postcheck`.
- **Modo que migra:** `migrate`.
- **Cualquier otro comando** pasa por el bloque `RUN_MIGRATIONS=true` antes de ejecutarse.
- **Servicio `api` de compose:** su `command` llama siempre a `docker-entrypoint.sh migrate` antes de
  gunicorn.

**Ensayo local**

- Imagen `runtime` construida desde esta rama.
- Copia en estado `master` con 71 migraciones pendientes.
- `RUN_MIGRATIONS=true` forzado en todas las pruebas «seguras».

| Forma | ¿Migra? | Evidencia del ensayo |
|---|---|---|
| `docker run --rm --entrypoint python $IMG manage.py showmigrations --plan` | **No** | 200 aplicadas y 71 pendientes, antes y después |
| `docker run --rm --entrypoint python $IMG manage.py check --deploy --tag security` | **No** | Igual |
| `docker run --rm $IMG precheck` · `… $IMG postcheck` | **No** | Igual |
| `docker run --rm $IMG python manage.py showmigrations` (pasa por el entrypoint) | **Sí**, si `RUN_MIGRATIONS=true` | Aplicó las 71 |
| `$C run --rm api python manage.py …` | **Sí**, si `RUN_MIGRATIONS=true` en el `.env` | Mismo mecanismo que la fila anterior |
| `$C up -d api` o recrear el servicio `api` | **Siempre**, aunque `RUN_MIGRATIONS=false` | El `command` del servicio aplicó las 71 con `RUN_MIGRATIONS=false` |
| `docker exec <contenedor> python manage.py …` | No ejecuta el entrypoint | Comportamiento de `docker exec`; no se ensayó aparte |
| `$C run --rm api migrate` · `docker run $IMG migrate` | **Sí** (es su función) | Copia migrada en 1 min 57 s |

**Reglas que se derivan**

1. **Diagnósticos:**
   - sobre el contenedor en ejecución: solo `docker exec`;
   - con la imagen nueva: solo `docker run --rm --entrypoint python … manage.py <comando de lectura>`
     o los modos `precheck`/`postcheck`;
   - nunca `$C run api python …`.
2. **Nada de `$C up` ni de recrear `api` antes de la ventana.** `docker restart` y el
   `restart: unless-stopped` reusan la imagen vieja del contenedor; no migran con la nueva.
3. **La imagen nueva se construye con etiqueta propia**, sin pisar `infra-api:latest` hasta la
   ventana:

   ```bash
   docker build --target runtime -t infra-api:pub1b services/api
   IMG=infra-api:pub1b
   ```
4. **Toda corrida de la imagen monta `generated/`**, como el compose
   (`-v "$PWD/generated:/app/generated:ro"`). Sin eso, `manage.py` falla al cargar
   `pricing.json`, antes de tocar la base.

### 6.1 Qué está corriendo de verdad (producción, solo lectura)

Un 404 en una ruta **no** prueba una versión: puede ser nginx, una ruta renombrada o un permiso.

```bash
git -C <checkout> rev-parse HEAD; git -C <checkout> status --short | head
$C ps --format '{{.Service}} {{.Image}} {{.Status}}'
for s in api web celery-worker celery-beat; do
  docker inspect "$($C ps -q $s)" --format "$s imagen={{.Image}} creado={{.Created}}"
done
docker image inspect infra-api:latest --format 'latest={{.Id}} {{.Created}}'
docker exec mirubro-api python manage.py showmigrations --plan > ~/pub1b-pre.migrations
grep -c '\[X\]' ~/pub1b-pre.migrations; grep '\[ \]' ~/pub1b-pre.migrations | head
docker exec mirubro-api sh -c 'echo "RUN_MIGRATIONS=${RUN_MIGRATIONS:-sin definir}"'
```

- **Versión real** = imagen en ejecución + migraciones aplicadas. El `HEAD` del checkout puede no
  ser lo que se construyó.
- **Marcadores de versión:**
  - `merchant_payments 0002` → tokens cifrados;
  - `inventory 0011` → stock por ubicación;
  - `appointments` → Turnos.
- El plan de 71 migraciones vale solo si el estado aplicado es el de `master`. Si no, se recalcula
  con `showmigrations --plan` y la imagen nueva **sobre la copia** (6.3).

### 6.2 Clave de cifrado de Mercado Pago, sin imprimirla ni tocar la base

Se valida sin red (`--network none`): no puede alcanzar ninguna base ni servicio.

```bash
docker run --rm --network none --env-file services/api/.env --entrypoint python $IMG -c "
import os
from cryptography.fernet import Fernet
k = os.environ.get('MP_TOKEN_ENCRYPTION_KEY', '')
if not k: raise SystemExit('FALTA la clave')
Fernet(k.encode()); print('clave Fernet válida')"
# Huella para comparar con la registrada fuera del servidor (8 hex del SHA-256; no es la clave)
docker run --rm --network none --env-file services/api/.env --entrypoint python $IMG -c \
  "import hashlib,os; print(hashlib.sha256(os.environ['MP_TOKEN_ENCRYPTION_KEY'].encode()).hexdigest()[:8])"
```

**El descifrado de prueba se hace en la copia** (6.3, `mpcheck.py`), que tiene los mismos datos y
la misma clave. Imprime solo conteos.

| Situación | Qué hacer |
|---|---|
| `0002` **sin aplicar** (tokens en claro) | La clave debe existir, ser válida y estar guardada fuera del host **antes** de migrar. Después de migrar la copia: `descifran` = `conexiones` |
| `0002` **aplicada** y `fallan 0` | La clave es la correcta. No se toca |
| `fallan > 0` | **No reemplazar la clave.** En el ensayo, otra clave Fernet válida dio `descifran 0 fallan 1`: dejaría los tokens inutilizables. Buscar la original (copia fuera del host, huella) y no desplegar hasta resolverlo |

Una rotación de clave (descifrar con la vieja y cifrar con la nueva) es otro procedimiento. Hoy no
hay comando para eso.

### 6.3 Respaldo preliminar y copia aislada

**Respaldo preliminar.**

- Se toma con producción funcionando.
- `pg_dump` solo lee.
- Sirve **únicamente** para la copia. **No es el respaldo de recuperación** (6.4, paso 3).

```bash
$C exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > ~/pub1b-preliminar.dump
docker run --rm -i postgres:16-alpine pg_restore --list < ~/pub1b-preliminar.dump | grep -c 'TABLE DATA'   # > 0
```

Si la base es RDS, el mismo `pg_dump` se corre con `-h` del RDS desde un contenedor
`postgres:16-alpine`.

**Aislamiento desde la primera ejecución.** La copia vive en una red `--internal` propia, con su
**propio** PostgreSQL y su propio Redis. Ningún contenedor de la copia se conecta a la red del
compose.

```bash
docker network create --internal pub1b-copia-net
docker run -d --name pub1b-copia-pg --network pub1b-copia-net --network-alias postgres \
  -e POSTGRES_USER=copia_admin -e POSTGRES_PASSWORD="$(openssl rand -hex 16)" postgres:16-alpine
docker run -d --name pub1b-copia-redis --network pub1b-copia-net --network-alias redis redis:7-alpine
```

**Base de la copia**, con un rol propio que no existe en producción, y la tabla marcadora:

```bash
COPIA_DB_PASSWORD="$(openssl rand -hex 16)"
docker exec -i pub1b-copia-pg psql -v ON_ERROR_STOP=1 -U copia_admin -d postgres <<SQL
create role copia_app login password '$COPIA_DB_PASSWORD';
create database mirubro_copia_pub1b owner copia_app;
SQL
docker exec -i pub1b-copia-pg pg_restore -U copia_admin --no-owner --no-privileges --role=copia_app \
  --exit-on-error -d mirubro_copia_pub1b < ~/pub1b-preliminar.dump
docker exec pub1b-copia-pg psql -U copia_app -d mirubro_copia_pub1b -v ON_ERROR_STOP=1 -c \
  "create table pub1b_copia_marker(created_at timestamptz default now(), origen text);
   insert into pub1b_copia_marker(origen) values ('respaldo preliminar');"
```

**`~/copia.env` por lista blanca.** No se combina con el `.env` real. Solo toma de él las claves de
cifrado, sin mostrarlas. No lleva comentarios ni espacios después de los valores: `--env-file`
toma todo lo que sigue al `=` (en el ensayo, `URL   # comentario` quedó como valor completo).

```bash
# make-copia-env.sh <.env real> <salida> <clave de copia_app>
set -eu; REAL="$1"; OUT="$2"; umask 077
pick() { grep -E "^$1=" "$REAL" | tail -n 1 || true; }
{
  echo "DJANGO_DEBUG=False"
  echo "DJANGO_ALLOWED_HOSTS=localhost"
  echo "DJANGO_SECRET_KEY=copia-$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')"
  pick MP_TOKEN_ENCRYPTION_KEY; pick MFA_ENCRYPTION_KEY; pick AGENT_SECRET_ENCRYPTION_KEY
  echo "POSTGRES_HOST=postgres"; echo "POSTGRES_PORT=5432"; echo "POSTGRES_DB=mirubro_copia_pub1b"
  echo "POSTGRES_USER=copia_app"; echo "POSTGRES_PASSWORD=$3"; echo "CONN_MAX_AGE=0"
  echo "RUN_MIGRATIONS=false"; echo "RUN_COLLECTSTATIC=false"
  echo "REDIS_URL=redis://redis:6379/0"; echo "CACHE_REDIS_URL=redis://redis:6379/1"
  echo "CELERY_BROKER_URL=redis://redis:6379/0"; echo "CELERY_RESULT_BACKEND=redis://redis:6379/0"
  echo "EMAIL_BACKEND=django.core.mail.backends.locmem.EmailBackend"
  echo "EMAIL_TRANSACTIONAL_ENABLED=false"; echo "EMAIL_MARKETING_ENABLED=false"
  echo "CUSTOMER_DELIVERY_PROVIDER_EMAIL=fake"
  echo "AGENT_INTEGRATION_ENABLED=false"; echo "AGENT_TAKEOVER_ENABLED=false"
  echo "AI_USAGE_METERING_ENABLED=false"; echo "AI_USAGE_BILLING_PROVIDER=disabled"
} > "$OUT"
! grep -n -E '^[A-Z_]+=.*[[:space:]]#' "$OUT"
```

```bash
sh make-copia-env.sh services/api/.env ~/copia.env "$COPIA_DB_PASSWORD"
```

**Cómo se resuelve la conexión y por qué no puede apuntar a producción**

- `config/settings.py` arma la conexión solo con `POSTGRES_DB`, `POSTGRES_USER`,
  `POSTGRES_PASSWORD`, `POSTGRES_HOST` y `POSTGRES_PORT`. Los valores por defecto son `mirubro`,
  `postgres` y `5432`.
- `load_dotenv('/app/.env')` completaría variables ausentes, pero no aplica:
  - en la imagen `runtime` no hay `.env` (`.dockerignore`);
  - `PYTHON_DOTENV_DISABLED=1` lo desactiva (comprobado: `python-dotenv` 1.2.4 lo respeta).
- `copia.env` define las cinco variables explícitamente, y `docker run --env-file` no hereda el
  entorno del shell.
- Aunque algo se colara, en `pub1b-copia-net` el nombre `postgres` es el PostgreSQL de la copia. Un
  host de producción (contenedor del compose o RDS) no resuelve ni se alcanza.
- El rol `copia_app` no existe en producción. En el ensayo, `copia.env` usado por error en la red
  del compose terminó en «password authentication failed», sin escribir nada.

**Guarda antes de cada escritura.** Se ejecuta en el **mismo** contenedor que escribe y aborta
(exit 3) si la base efectiva no es la copia marcada:

```python
# guard.py
import os, sys, django
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings'); django.setup()
from django.db import connection
expected = os.environ.get('PUB1B_EXPECTED_DB', 'mirubro_copia_pub1b')
cfg = connection.settings_dict
with connection.cursor() as c:
    c.execute("select current_database(), current_user, coalesce(inet_server_addr()::text, 'socket'), "
              "to_regclass('public.pub1b_copia_marker') is not null")
    db, user, server, marker = c.fetchone()
print(f"base={db} usuario={user} host={cfg['HOST']} servidor={server} marcador={'si' if marker else 'NO'}")
if db != expected or not marker:
    print('ABORTADO: la conexion efectiva no es la copia marcada', file=sys.stderr); sys.exit(3)
print('OK: copia confirmada')
```

**Ejecución sobre la copia**

```bash
COPIA="docker run --rm --network pub1b-copia-net --env-file $HOME/copia.env \
  -v $PWD/generated:/app/generated:ro -v $HOME/pub1b-guard:/guard:ro"
$COPIA --entrypoint python $IMG /guard/guard.py                                  # 1. ¿es la copia?
$COPIA --entrypoint python $IMG manage.py showmigrations --plan | grep -c '\[ \]' # 2. pendientes (no migra)
$COPIA $IMG precheck                                                             # 3. no migra
# conteos «antes» (§6.6) con: docker exec pub1b-copia-pg psql -U copia_app -d mirubro_copia_pub1b
time $COPIA --entrypoint sh $IMG -c 'python /guard/guard.py && sh docker-entrypoint.sh migrate'   # 4. guarda + migración
$COPIA --entrypoint python $IMG manage.py showmigrations --plan | grep -c '\[ \]' # 5. 0
$COPIA $IMG postcheck
$COPIA --entrypoint python $IMG /guard/mpcheck.py                                # 6. descifrado (solo conteos)
# conteos «después» y backfills (§6.6)
```

`guard.py` y `mpcheck.py` van en `~/pub1b-guard/` (fuera del repositorio). `mpcheck.py` cuenta
conexiones, cifradas, `descifran` y `fallan`, sin imprimir valores:

```python
# mpcheck.py
import os, django
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings'); django.setup()
from django.db import connection
from apps.merchant_payments.crypto import MPTokenEncryptionError
from apps.merchant_payments.models import MercadoPagoConnection as M
with connection.cursor() as c:
    c.execute("select count(*), count(*) filter (where access_token like 'gAAAA%') from menu_mercadopagoconnection")
    total, cifrados = c.fetchone()
ok = err = 0
for pk in M.objects.values_list('pk', flat=True):
    try:
        M.objects.only('access_token', 'refresh_token').get(pk=pk); ok += 1
    except MPTokenEncryptionError:
        err += 1
print('conexiones', total, 'cifradas', cifrados, 'descifran', ok, 'fallan', err)
```

**Qué garantiza el aislamiento** (ensayado desde el contenedor de la aplicación)

| Destino | Resultado |
|---|---|
| `postgres:5432` y `redis:6379` (los de la copia) | Alcanzables |
| Mercado Pago, SES, una IP pública | Bloqueados (sin DNS ni ruta) |
| PostgreSQL del compose | Bloqueado (no resuelve) |

- **Sin tareas programadas:** no hay worker ni beat de la copia. Lo que se encole queda en el
  Redis aislado.
- **Sin mensajes ni cobros:**
  - el correo queda en memoria;
  - los envíos a clientes usan el proveedor falso;
  - no hay credenciales de plataforma de Mercado Pago;
  - aunque las hubiera, no hay salida.
- **Humo de pantalla sobre la copia:** levantar la API **en la misma red interna**, sin publicar
  puertos al exterior. No se prueban el checkout de Turnos ni el OAuth de Mercado Pago.

**Si falla la migración de la copia:**

1. leer el error;
2. si es la clave, corregir `copia.env` y repetir;
3. si no, **borrar la base de la copia y restaurar otra vez en una base vacía nueva** (nunca en el
   lugar, ver 6.5).

Producción no se toca hasta que la copia migre limpia y con conteos idénticos.

**Al terminar**

```bash
docker rm -f pub1b-copia-pg pub1b-copia-redis
docker network rm pub1b-copia-net
rm -f ~/copia.env
```

El respaldo preliminar se borra del servidor o se guarda con la política de respaldos. Nunca en el
repositorio.

### 6.4 Corte en producción

Ventana acordada (F5). **El orden importa:** primero se detiene y se drena todo escritor, después se
toma el respaldo final, se verifica y recién entonces se migra.

1. **Antes de la ventana**
   - la copia migró limpia (6.3);
   - la clave está validada (6.2);
   - la imagen `infra-api:pub1b` está construida;
   - el estado previo quedó registrado (runbook, paso 0, que retaguea las imágenes actuales como
     `:pre-<fecha>`).
2. **Detener y drenar escritores**, en este orden:

   ```bash
   $C stop celery-beat          # no se programan tareas nuevas
   $C stop celery-worker        # termina las tareas en curso y se detiene
   $C stop web api              # sin requests: POS, ventas, stock, webhooks (MP reintenta después)
   ```

   - Sin cron ni comandos manuales que escriban (stock, importaciones).
   - **Comprobar** que no quedan conexiones de la aplicación:

     ```bash
     $C exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "select usename,
       application_name, state, count(*) from pg_stat_activity where datname = current_database()
       and pid <> pg_backend_pid() group by 1,2,3"'
     ```

     Debe salir vacío, o solo conexiones identificadas que no son de la aplicación.
   - Conteos de §6.6 **después** del drenaje: son la referencia del «antes».
3. **Respaldo final = respaldo de recuperación.** Se toma con los escritores detenidos y se verifica
   antes de seguir:

   ```bash
   $C exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > ~/pub1b-final.dump
   ls -l ~/pub1b-final.dump; sha256sum ~/pub1b-final.dump | tee ~/pub1b-final.sha256
   docker run --rm -i postgres:16-alpine pg_restore --list < ~/pub1b-final.dump | grep -c 'TABLE DATA'
   ```

   - **Verificación de contenido**, si la ventana lo permite y se recomienda: restaurarlo en una
     base **vacía** del PostgreSQL aislado de 6.3 y comparar los conteos de §6.6 con los del paso 2.
   - Copiarlo fuera del servidor y comprobar el `sha256` en destino.
   - Sin respaldo verificado no se migra.
4. **Confirmar la base efectiva y migrar** (una sola vez, con la imagen nueva):

   ```bash
   docker tag infra-api:pub1b infra-api:latest
   $C run --rm --no-deps --entrypoint python api -c "import django,os;os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings');django.setup();from django.db import connection as c;cur=c.cursor();cur.execute('select current_database(), inet_server_addr()');print(cur.fetchone())"
   $C run --rm --no-deps api migrate
   ```

   La primera línea solo lee e imprime la base y el servidor efectivos; deben ser los de
   producción. `migrate` corre los checks de base al final.
5. **Después de migrar**
   - `showmigrations` sin `[ ]`;
   - conteos y backfills de §6.6 iguales al paso 2;
   - descifrado (`fallan 0`), con la imagen ya migrada y solo lectura:

     ```bash
     docker run --rm --network $NET --env-file services/api/.env -v "$PWD/generated:/app/generated:ro" \
       -v "$HOME/pub1b-guard:/guard:ro" --entrypoint python infra-api:latest /guard/mpcheck.py
     ```
6. **Levantar en orden:** `api` (su `command` vuelve a migrar: ya no hay pendientes), `web`,
   `celery-worker` y `celery-beat`.
7. **Humos**
   - `/api/v1/inventory/transfers/` → 401 sin sesión;
   - Caja abre y cierra;
   - venta de prueba con su ingreso en Tesorería;
   - Caja vende a Consumidor Final con la regla apagada;
   - una sola `celery-beat`.

### 6.5 Recuperación

Se usa el **respaldo final** de 6.4, paso 3. Nunca el preliminar, que no tiene lo escrito hasta el
corte.

**Preferida: restaurar en una base vacía separada y verificarla antes de cambiar la conexión.**

1. Con los servicios detenidos, crear una base **nueva y vacía** (`createdb mirubro_restore_<fecha>`)
   y `pg_restore --no-owner --exit-on-error` del respaldo final.
2. Verificar sobre ella:
   - conteos de §6.6 iguales a los del paso 2 de 6.4;
   - `django_migrations` igual a `~/pub1b-pre.migrations`;
   - si `0002` ya estaba aplicada antes del corte, `mpcheck.py` con la clave anterior.
3. Cambiar `POSTGRES_DB` del `.env` a la base restaurada y volver a imágenes y código anteriores
   (runbook, reversión).
4. Conservar la base fallida, renombrada, para diagnóstico. Borrarla después.

**Ensayado:** el respaldo restaurado en una base vacía separada dio conteos idénticos y 200
migraciones (estado `master`).

**No usar `pg_restore --clean --if-exists` sobre la base migrada.** Ensayado sobre una copia ya
migrada con el respaldo en estado `master`:

- terminó con **exit 1 y 44 errores**;
- `django_migrations` volvió a 200 (estado `master`);
- **sobrevivieron 32 tablas creadas por las migraciones nuevas**, además de la tabla marcadora.

Pasa porque `--clean` solo borra los objetos que están en el respaldo: queda una base mezclada que
el código anterior no espera. Si hay que reutilizar el nombre de la base original, primero
`dropdb` y `createdb` vacía, y recién entonces restaurar.

Revertir migraciones una por una tampoco es la vía:

- `inventory` no vuelve atrás con stock en dos ubicaciones;
- `merchant_payments` < 0002 deja los tokens en claro.

### 6.6 Consultas de control (antes y después, en la copia y en producción)

```sql
-- conteos: mismas cifras antes y después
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

### 6.7 Qué quedó probado y qué requiere el servidor

**Ensayo local**

- Imagen `runtime` construida desde `pub/chascomus-gestion`.
- Copia en red `--internal` propia, con PostgreSQL y Redis propios.
- Respaldo en estado `master` con datos de demostración, ninguno real.
- Un `.env` simulado del servidor con valores falsos y peligrosos: `RUN_MIGRATIONS=true`, SES,
  `MP_ACCESS_TOKEN` y el host del compose.
- Una conexión de Mercado Pago ficticia con token en claro.

| Comprobación | Resultado local |
|---|---|
| Diagnósticos seguros de 6.0 con `RUN_MIGRATIONS=true` | No migran (200/71 sin cambios) |
| `python manage.py …` por el entrypoint; `command` del servicio `api` | Migran (71 aplicadas en cada caso) |
| `copia.env` por lista blanca | 25 variables, ninguna heredada peligrosa; claves de cifrado iguales a las del `.env` (comparadas sin mostrarlas); sin comentarios en valores |
| Guarda | Copia: OK. `.env` simulado contra la base «producción»: exit 3 y sin cambios en sus migraciones. `copia.env` en la red equivocada: falla la autenticación |
| Aislamiento desde el contenedor de la aplicación | Solo `postgres` y `redis` de la copia |
| Migración guardada de la copia | 71 migraciones en 1 min 57 s; 0 pendientes; checks OK; conteos idénticos; backfills en 0; histórico `legacy_total` |
| Clave | Válida y huella sin mostrarla; `descifran 1 fallan 0`; con otra clave válida, `descifran 0 fallan 1` |
| Recuperación | Base vacía separada: conteos idénticos. `--clean` en el lugar: 44 errores y 32 tablas nuevas sobrevivientes |

**Requiere el servidor (no ensayable acá)**

- Versión real: imagen en ejecución, `HEAD` y `showmigrations` (6.1).
- La clave real, su huella registrada fuera del host y el estado real de las conexiones de Mercado
  Pago (6.2).
- Si la base es el contenedor del compose o RDS. Con RDS, el respaldo sale con `-h` y además se
  toma un snapshot.
- Volumen real:
  - duración del respaldo, la restauración y la migración;
  - espacio en disco para el respaldo y la copia;
  - memoria del contenedor de PostgreSQL de la copia.
- Que no haya cron ni procesos fuera del compose que escriban (6.4, paso 2).
- El drenaje real: tareas largas del worker y reintentos de webhooks de Mercado Pago.
- La ventana con el comercio y los humos sobre producción.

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
| 3b | Lo que §6.7 marca como «requiere el servidor» | Quien tiene el servidor |
| 4 | Decisiones del comercio y carga real (contrato §18.10 y §19.9) | Comercio |
| 5 | Opcional: publicar el diseño de ubicaciones saneado | Mi Rubro |
