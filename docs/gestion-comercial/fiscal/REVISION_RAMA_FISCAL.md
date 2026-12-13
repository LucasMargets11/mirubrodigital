# Rama fiscal (TusFacturasAPP API DEV): alcance total, migraciones y pendientes

Rama local `feat/fiscal-inc3-api`, base `origin/develop` = `11bbcfe` (sin divergencia al
2026-12-12). Todo lo que emite está limitado a **API DEV, simulado y sin validez fiscal**. ARCA no
está enlazado. Para producción el código bloquea la emisión en tres capas (§5).

## 1. Alcance total

| Fase | Qué agrega | Documento |
|---|---|---|
| Bloque 0 y F1 | Diseño; modelos base (`FiscalSettings`, `FiscalPointOfSale` con credenciales cifradas con Fernet y clave propia, `ElectronicVoucher`, `ElectronicVoucherAttempt`, `ProductFiscalData`); permisos `view_invoices` / `issue_invoices` / `manage_fiscal_settings`; preparación del borrador desde los importes guardados de la venta; API de preparación y configuración; cliente de numeración. Sin emisión. | `DISENO_TUSFACTURAS_ARCA.md` §1–12 |
| F2, incremento 1 | Envío persistente en tres fases (autorización de un solo uso, `sending` confirmado antes de la red), conciliación por `EXT_REF`, `FiscalWebhookEvent`, `DevEmissionAuthorization`. | §14 |
| F2, incremento 2 | Comprobación previa al envío, protección de ventas (`sale_guard`: no se edita ni anula una venta con comprobante en curso), envío DEV único por script. | §15 |
| Hito API DEV | Un envío real a API DEV rechazado y conservado; un segundo envío emitido (simulado). Ver §3. | `DIAGNOSTICO_ENVIO_DEV_2026-12-11.md`, `PRUEBA_EMISION_DEV.md` |
| Incremento 3 | API de la emisión DEV: revisión, autorización con 4 confirmaciones, solicitud con `Idempotency-Key`, `DevEmissionRequest`, proceso aparte (`fiscal_dev_worker` / tarea Celery), conciliación acotada (1/2/5/10/30 min, máximo 5, luego `review`), permiso `emit_dev_invoices`. | `INCREMENTO3_API_DEV.md` |
| Incremento 4 | Panel «Emisión simulada» en el detalle de la venta, detrás de `FISCAL_DEV_UI_ENABLED`; demo local con proveedor falso. | `INCREMENTO4_PANTALLA_DEV.md` |
| Cierre (esta revisión) | Correcciones de la revisión del diff (§5). | este documento |

Fuera del módulo `apps/fiscal` la rama toca solo: permisos (`accounts/rbac.py`,
`rbac_registry.py`, `member_permissions.py`), el guard de la venta en `sales/serializers.py` y
`orders/serializers.py`, `config/settings.py`, `config/urls.py`, la configuración del receptor de
webhook (`settings_webhook_dev.py`, `urls_webhook_dev.py`), los `.env.example`, la página del
detalle de venta y `features/fiscal` en la web.

## 2. Migraciones

Solo la app `fiscal` agrega migraciones; ninguna es de datos (sin `RunPython` ni `RunSQL`).

| Migración | Contenido | Depende de (otras apps) |
|---|---|---|
| `fiscal.0001_initial` | 5 modelos base, 4 restricciones, 3 índices | `business.0028`, `catalog.0004`, `sales.0010` |
| `fiscal.0002_f2_dispatch_reconcile` | `DevEmissionAuthorization`, `FiscalWebhookEvent`; campos de envío y conciliación; índices parciales (un pendiente por punto de venta, un activo por venta) | `business.0028`, `sales.0010` |
| `fiscal.0003_voucher_discard_link_pos_attestations` | Descarte y vínculo de borradores, constancias del punto de venta | `business.0028` |
| `fiscal.0004_pos_billing_scope` | Alcance de facturación del punto de venta | — |
| `fiscal.0005_authorization_billing_scope` | Alcance en la autorización | — |
| `fiscal.0006_inc3_dev_emission_requests` | `DevEmissionRequest` (clave única por negocio, una solicitud no bloqueada por comprobante y por autorización) y campos de conciliación | `accounts.0037`, `business.0029` |

**Instalación completa verificada en una base descartable vacía** (contenedor propio
`postgres:16-alpine`, puerto aparte; `fiscaldev-db` no se tocó): resultado en §4.

**`fiscaldev-db`** (base local de desarrollo) tiene migraciones parciales: `fiscal` hasta 0006 más
las dependencias forzadas `accounts` 0035–0037 y `business.0029`. Las demás migraciones de develop
(`billing`, `appointments`, `leads`) siguen sin aplicar allí. No es evidencia de instalación.

**`fiscal.0007`** (auditoría de la conciliación manual): en una base descartable con 0001–0006 y
datos cargados, aplicar → revertir → reaplicar conserva idénticas las 175 tablas existentes (huella
por filas) y el esquema fiscal previo. Detalle en `PR_BORRADOR_FISCAL.md`.

## 3. Qué se probó contra API DEV y qué con el proveedor falso

**Contra TusFacturasAPP API DEV (real, 2026-12-11).** Son las únicas llamadas reales de la rama:
- consulta de numeración (último número 1);
- envío 1 a `nuevo_encola`: rechazado por el proveedor (`TFC-8002`, `TFC-6001`); comprobante y
  trazabilidad conservados; una consulta `EXT_REF` sin resultados;
- envío 2: `queued`, webhooks `encolado` y `emitido`, conciliado `issued`, número 1,
  `fiscal_validity = simulated`, sin CAE.

Esa emisión se hizo con el script de los incrementos de F2, antes del incremento 3.

**Desde la pantalla (real, 2026-12-13)**, detalle en `PRUEBA_PANTALLA_API_DEV_2026-12-13.md`:
pantalla → autorización con las cuatro confirmaciones → solicitud durable → proceso aparte →
**un único envío** (`queued`) → webhook `encolado` → conciliación automática con un estado no
documentado («PROGRAMADO Y APROBADO. SE EMITE EL 13/12/2026») → `review` → webhook `emitido`
(sin efecto en `review`, por diseño) → **conciliación manual auditada** → `EMITIDO` → emitido
simulado **número 2**, `dispatch_count = 1`. La recuperación se ejecutó con un **proceso aislado de
una sola vez** (pedido manual + conciliación de ese comprobante), **no desde el botón de la
pantalla** ni con el proceso aparte en marcha. No se probaron contra API DEV: el botón «Conciliar»,
la conciliación automática agotada ni los casos de error del proveedor.

**Con el proveedor falso local** (`apps/fiscal/tests/fake_provider.py`, HTTPS en 127.0.0.1):
todas las pruebas automáticas y el recorrido de la demo en el navegador (éxito, rechazo, timeout,
doble clic, recarga durante el envío, pendiente > 1 min, permisos, aislamiento). Ninguna de esas
pruebas toca la red externa.

## 4. Resultados finales

| Verificación | Resultado |
|---|---|
| Backend `apps.fiscal` | **179 OK** (173 previas + 6 nuevas: plan/suscripción en el proceso aparte, demo con proveedor falso, demo sin proveedor falso en envío y en conciliación, transporte, interruptor apagado sin consultas) |
| Web: `vitest` en `features/fiscal` y `gestion/ventas` | **74 OK** (8 archivos) |
| `tsc --noEmit` | 0 errores |
| ESLint sobre los archivos nuevos | 0 errores, 0 advertencias |
| Base vacía (PostgreSQL 16, contenedor descartable) | `migrate` (exit 0): **293 migraciones aplicadas**; `showmigrations --plan`: 293 `[X]` y 0 `[ ]`. `fiscal` revertida a cero y reaplicada sin errores; `makemigrations --check`: sin cambios. Contenedor eliminado después. |
| `apps.accounts` + `apps.leads` (afectadas por el permiso nuevo) | 2391 pruebas, **43 fallas preexistentes**: las mismas 43, una por una, que en `origin/develop` (`11bbcfe`) sin cambios, corriendo los módulos afectados sobre develop puro. Motivos ajenos a fiscal: límite de 2 usuarios del plan, falta de suscripción activa, `FieldError 'membership'` y respuestas 403 en `test_employees`. Ninguna falla nueva. Corrida del incremento 3 (`c3ee8a0`); desde entonces la rama no cambió `accounts`, `leads`, `sales` ni `orders`. |
| Escaneo de secretos (diff y cada commit) | Sin hallazgos |
| Demo local | Reiniciada con el código final; credenciales de demo con prefijo; la protección corta sin el proveedor falso y deja pasar con él. |

**Recuento de migraciones.** Un informe previo decía «292 aplicadas»: contaba las líneas
`Applying … OK` del log, pero `business.0012_migrate_legacy_plans` imprime un mensaje propio en
medio de su línea y su `OK` quedó en la línea siguiente. Las líneas `Applying` son 293, igual que
las 293 `[X]` de `showmigrations`. El recuento verificable es **293 aplicadas, 0 pendientes**
(`python manage.py showmigrations --plan` sobre una base vacía recién migrada).

Nota: una prueba de conciliación acotada dependía de un margen de 1 s de reloj real y falló una vez
con la máquina cargada; ahora avanza hasta la hora programada y no depende de la carga.

## 5. Revisión del diff contra `origin/develop`

| Área | Resultado | Cambios |
|---|---|---|
| Permisos y aislamiento | Todas las vistas filtran por `request.business`; los IDs del cuerpo se validan contra el negocio y el comprobante; las rutas DEV dan 404 sin DEBUG; `emit_dev_invoices` por defecto solo para dueño y administrador; el encargado y los roles menores no lo reciben por defecto. | El proceso aparte ahora **revisa también el plan y la suscripción** al ejecutar (antes solo permisos). |
| Envío único y recuperación | **Garantías implementadas:** la fase 1, con el comprobante bloqueado, exige estado borrador y autorización sin consumir, y confirma en la misma transacción autorización consumida + `sending` + `dispatch_count` **antes** de cualquier red; la autorización es de un solo uso y está atada al hash del pedido; restricciones únicas (una solicitud no bloqueada por comprobante y por autorización, clave de idempotencia por negocio, un pendiente por punto de venta); la recuperación solo reencola si nada se consumió (`dispatch_count == 0`, autorización libre). **Escenarios probados:** doble clic, misma clave repetida, dos procesos en paralelo, muerte del proceso antes y después del envío, timeout, recarga durante el envío, rechazo HTTP 200, conciliación agotada, conciliación manual y webhooks duplicados; en todos hubo a lo sumo un envío. La revisión no encontró un camino de doble envío; no es una prueba formal. | **Orden de bloqueo** venta → comprobante → punto de venta en el envío (antes inverso a la preparación: posible deadlock). **Horas reales** en la toma de solicitudes y de conciliaciones (antes la hora de inicio de la pasada podía hacer vencer una toma ajena) y liberación solo de la toma propia. |
| Secretos | El escaneo del diff y de cada commit no encontró credenciales, claves, rutas personales ni hosts de túnel. Las respuestas no devuelven credenciales ni cuerpos crudos; los logs llevan solo IDs y códigos. | — |
| Configuración DEV | Todo `FISCAL_DEV_*` vacío o falso por defecto y forzado a apagado sin DEBUG; `FISCAL_DEV_UI_ENABLED=false`; producción: tres barreras en código (`ENABLED_ENVIRONMENTS = {DEV}`, puerta `emission_not_implemented`, sender DEV con interruptor + ambiente DEV), cubiertas por pruebas. | **Con el interruptor apagado no sale ninguna consulta de conciliación** (antes la conciliación corría igual). El receptor de webhook ya no hereda URL ni CA del proveedor falso. |
| Demo sin proveedor falso | **Era un bloqueo:** sin `FISCAL_DEV_PROVIDER_BASE_URL`, la conciliación (y el envío si estaba encendido) usaba la URL real con las credenciales ficticias de la demo. | `apps/fiscal/demo_guard.py`: las credenciales de demo llevan un prefijo; con ellas, si el proveedor no es el falso local, el envío falla con `demo_requires_fake_provider` **antes** de consumir la autorización, la conciliación se rechaza **sin cambiar estado**, y el transporte HTTPS se niega como segunda barrera (cubre también los scripts). Depende de los datos, no del entorno. |

## 6. Pendientes productivos (antes de cualquier uso real)

1. **Emisión real:** no está implementada; habilitarla es otra fase con decisión explícita
   (homologación, ARCA enlazado, `ENABLED_ENVIRONMENTS`, puerta `emission_not_implemented`).
2. **Reglas fiscales fuera de DEV:** período facturado y vencimiento (hoy reglas de prueba DEV).
3. **Causa del primer rechazo** (`TFC-8002`/`TFC-6001`) sin aislar; preguntas abiertas al
   proveedor en `PREGUNTAS_PROVEEDOR_TUSFACTURAS.md`.
4. **Webhook en un ambiente compartido:** hoy solo túnel local con proceso propio.
5. **Proceso aparte en otro ambiente:** `fiscal_dev_worker` o Celery beat con el interruptor,
   monitoreo y alertas de solicitudes en `review`.
6. **Permiso `emit_dev_invoices`:** decidir si se otorga por persona y revisar su texto.
7. **Textos y accesibilidad del panel** con negocio y con lector de pantalla.
8. **Limitación conocida:** una conciliación manual que devuelve «en cola» no reanuda el
   seguimiento automático del backend (no programa `next_reconcile_at`). El comprobante queda «en
   cola» hasta otra conciliación manual o un webhook. No provoca reenvíos; falta decidir si debe
   reprogramar una automática.
9. **Servicio evaluado por el proceso aparte:** usa el servicio del negocio, no el activo en la
   sesión; en sucursales con servicio distinto puede bloquear donde la API permitió (no habilita
   de más).
