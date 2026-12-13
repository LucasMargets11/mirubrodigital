**Título:** feat(fiscal): TusFacturasAPP API DEV — emisión simulada, proceso aparte y pantalla (borrador)

**Base:** `develop` (`11bbcfe`) ← `feat/fiscal-inc3-api` · **Borrador:** sí

## Qué incluye

Integración por etapas con TusFacturasAPP, limitada a **API DEV: simulado, sin validez fiscal**.
ARCA no está enlazado. La emisión real no está implementada.

- **Base fiscal (F1):** configuración fiscal por negocio, puntos de venta con credenciales cifradas
  (Fernet, clave propia), comprobantes e intentos, datos fiscales de producto, permisos
  `view_invoices` / `issue_invoices` / `manage_fiscal_settings`, preparación del borrador desde los
  importes guardados de la venta.
- **Envío y conciliación (F2):** envío en tres fases con autorización de un solo uso y `sending`
  confirmado antes de la red; conciliación por referencia externa; webhooks; comprobación previa;
  bloqueo de edición o anulación de ventas con comprobante en curso.
- **API DEV (incremento 3):** revisión, autorización con 4 confirmaciones, solicitud con
  `Idempotency-Key`, proceso aparte (`fiscal_dev_worker` / Celery), conciliación acotada
  (1/2/5/10/30 min, máximo 5, luego revisión manual), permiso `emit_dev_invoices`.
- **Pantalla (incremento 4):** panel «Emisión simulada» en el detalle de la venta, detrás de
  `FISCAL_DEV_UI_ENABLED`; estado del comprobante separado del de la solicitud; historial;
  sondeo de 5 s con pausa a los 2 min; demo local con proveedor falso.
- **Cierre:** correcciones de la revisión del diff (ver abajo).

Detalle: `docs/gestion-comercial/fiscal/REVISION_RAMA_FISCAL.md`.

## Garantías implementadas (y cómo se probaron)

- **Envío a lo sumo una vez por autorización.** La fase 1, con el comprobante bloqueado, exige
  borrador y autorización sin consumir, y confirma autorización consumida + `sending` +
  `dispatch_count` en la misma transacción, antes de la red. La autorización es de un solo uso y
  está atada al hash del pedido. Hay restricciones únicas: una solicitud no bloqueada por
  comprobante y por autorización, clave de idempotencia por negocio y un pendiente por punto de
  venta. La recuperación de procesos solo reencola si nada se consumió.
  *Probado:* doble clic, misma clave repetida, dos procesos en paralelo, muerte del proceso antes y
  después del envío, timeout, recarga durante el envío, rechazo HTTP 200, conciliación agotada,
  conciliación manual y webhooks duplicados: a lo sumo un envío en cada caso. La revisión del diff
  no encontró un camino de doble envío; no es una verificación formal.
- **Valores DEV apagados por defecto.** Todo `FISCAL_DEV_*` está vacío o falso y forzado a
  apagado con `DEBUG=False`; `FISCAL_DEV_UI_ENABLED=false`; las rutas DEV dan 404 sin DEBUG.
- **Producción bloqueada en tres capas de código:** `ENABLED_ENVIRONMENTS = {DEV}`, la puerta
  `emission_not_implemented` (solo la levanta una autorización DEV válida) y el sender DEV, que
  exige interruptor + ambiente DEV. Cubierto por pruebas.
- **Permisos y aislamiento.** Las vistas filtran por negocio y validan los IDs del cuerpo contra
  el negocio y el comprobante. `emit_dev_invoices` va por defecto solo a dueño y administrador. El
  proceso aparte vuelve a evaluar permisos, plan y suscripción al ejecutar.
  *Probado:* 403/404 por rol y entre negocios (API y navegador).
- **Secretos.** El escaneo del diff y de cada commit no encontró credenciales. Las respuestas y
  los logs no incluyen credenciales ni cuerpos crudos.
- **Demo.** Las credenciales llevan el prefijo `demo-local-`. Sin el proveedor falso local, el
  envío falla con `demo_requires_fake_provider` antes de consumir la autorización, la conciliación
  se rechaza sin cambiar estado y el transporte se niega a enviarlas a un host no local.
  *Probado* con pruebas automáticas, sin red externa.

## Correcciones de la revisión final

- Orden de bloqueo venta → comprobante → punto de venta en el envío (evita deadlock con la
  preparación y el guard de la venta).
- Toma de solicitudes y de conciliaciones con la hora real; se libera solo la toma propia.
- El proceso aparte revisa plan y suscripción además de permisos al ejecutar.
- Con el interruptor apagado no sale ninguna consulta de conciliación.
- Protección de la demo (`apps/fiscal/demo_guard.py`) en envío, conciliación y transporte.
- Hook de seguimiento y panel sin `setState` dentro de efectos (0 advertencias de ESLint).

## Correcciones tras la prueba contra API DEV (2026-12-13)

- **Motivo de revisión en el comprobante:** al pasar a `review` (por el envío o por una
  conciliación) se guarda `review_reason` (p. ej. `unknown_status`, `reference_not_echoed`); antes
  quedaba vacío y el motivo solo estaba en el intento. Al salir de revisión se limpia.
- **Auditoría de la conciliación manual** (`DevReconcileRequest`, migración `fiscal.0007`): cada
  pedido registra quién lo hizo, cuándo y el estado previo. Cuando el proceso aparte lo ejecuta, el
  pedido queda vinculado con su intento (uno a uno), el intento lleva como autor a quien lo pidió y
  se anota el estado posterior. Si no se llegó a consultar, queda `not_run` con sus códigos y sin
  intento. Visible en el historial (`reconcile_requests`, `requested_by` y `reconcile_request` por
  intento) y en la línea de tiempo de la pantalla.
- **B1 (revisión final), resuelto:** el cierre del pedido manual se confirmaba en una transacción
  aparte, después de liberar el comprobante. Una caída entre ambas dejaba el pedido `pending` para
  siempre y el siguiente pedido fallaba con `IntegrityError` (HTTP 500) por
  `fiscal_dev_reconcile_one_pending`. Ahora el cierre del pedido va dentro de la misma transacción
  que actualiza y libera el comprobante (fila bloqueada); la consulta al proveedor sigue fuera. Una
  caída antes del commit revierte las dos escrituras y el pedido se retoma en el próximo paso. Un
  pedido pendiente (p. ej. de datos previos) responde 429 `reconcile_too_soon`, como el contrato, en
  vez de 500. Pruebas permanentes: caída antes del commit, contrato tras una conciliación, pedido
  pendiente sin marca y dos procesos concurrentes (una consulta, un cierre, un intento vinculado);
  en todas, ningún envío nuevo. Las de caída y pedido pendiente fallan con el código anterior.
  Caso residual aceptado: si el proceso cae después de registrar el intento y antes de ese commit,
  el pedido sigue pendiente y el próximo paso hace otra consulta (no un envío) y se vincula con ella.
- **Sin cambios en el evaluador:** el estado «PROGRAMADO Y APROBADO. SE EMITE EL dd/mm/aaaa» que
  devolvió API DEV no figura en la documentación oficial; sigue yendo a revisión como cualquier
  estado desconocido hasta que el proveedor lo confirme.

## Migraciones

Solo `fiscal` 0001–0007, sin migraciones de datos. Dependencias externas: `business.0028/0029`,
`catalog.0004`, `sales.0010`, `accounts.0037`.

Verificado en una base PostgreSQL 16 vacía y descartable:
- `migrate` aplica **293 migraciones** (exit 0); `showmigrations --plan` da 293 `[X]` y 0 `[ ]`;
- `fiscal` se revierte a cero y se vuelve a aplicar sin errores;
- `makemigrations --check` no detecta cambios.

`fiscal.0007` verificada aparte (2026-12-13, código `017bbe6`) en otra base PostgreSQL 16
descartable (tmpfs, eliminada al terminar):
- `migrate` completo: **294 migraciones**; luego `fiscal` revertida a 0006 (293 `[X]`, 1 `[ ]`);
- con 0006 se cargaron datos fiscales en todas las tablas que toca el flujo (comprobantes,
  autorización, solicitud, intentos, webhooks, configuración y punto de venta con credenciales
  ficticias), sin red;
- **aplicar 0007 → revertir a 0006 → reaplicar 0007**: la huella (`count` + `md5` de cada fila) de
  las 175 tablas existentes y el esquema de las tablas `fiscal_*` previas son idénticos en cada paso;
  la tabla nueva aparece, se elimina al revertir y vuelve vacía al reaplicar; un pedido manual creado
  en ella no altera ninguna otra tabla;
- `makemigrations --check`: sin cambios.

Un conteo previo de «292» contaba líneas `Applying … OK` del log: `business.0012` imprime un
mensaje en medio de su línea y su `OK` quedó en la línea siguiente.

## Pruebas

- Backend `apps.fiscal`: **187 OK** (incluye 4 pruebas de motivo de revisión y auditoría de
  conciliación manual, una con el estado real no documentado, y 4 de regresión de B1).
- `apps.accounts` + `apps.leads`: 2391 pruebas, **43 fallas preexistentes**. Son las mismas 43,
  comparadas una por una, que en `origin/develop` (`11bbcfe`) sin cambios. Motivos ajenos a fiscal:
  límite de 2 usuarios del plan, falta de suscripción activa, `FieldError 'membership'`, 403 en
  `test_employees`. Ninguna falla nueva. Esta corrida es del incremento 3; desde entonces la rama
  no cambió `accounts`, `leads`, `sales` ni `orders`.
- Web (`vitest` en `features/fiscal` y `gestion/ventas`): 77 OK. `tsc --noEmit`: 0 errores.
  ESLint en los archivos nuevos: 0.
- Recorrido en navegador con el proveedor falso: éxito, rechazo, timeout, doble clic, recarga
  durante el envío, pendiente > 1 min, permisos, aislamiento entre negocios.
- **Contra API DEV real** (2026-12-11, script de F2): un envío rechazado (conservado) y una
  emisión simulada verificada (número 1, sin CAE).
- **Contra API DEV real desde la pantalla** (2026-12-13, detalle en
  `docs/gestion-comercial/fiscal/PRUEBA_PANTALLA_API_DEV_2026-12-13.md`): pantalla → envío único →
  webhook `encolado` → conciliación automática con estado no documentado → revisión
  (`unknown_status`) → webhook `emitido` → conciliación manual auditada → **emitido simulado número
  2**, sin validez fiscal, `dispatch_count = 1`, todos los intentos conservados. La recuperación se
  ejecutó con un **proceso aislado de una sola vez** (`request_manual_reconcile` + `_reconcile_one`
  para ese comprobante), **no desde el botón de la pantalla** ni con el proceso aparte en marcha.
  No se probaron contra API DEV el botón «Conciliar», la conciliación agotada ni errores del
  proveedor.

## Limitaciones conocidas

- Una conciliación manual que devuelve «en cola» no reanuda el seguimiento automático del backend
  (no programa `next_reconcile_at`). El comprobante queda «en cola» hasta otra conciliación manual o
  un webhook. No provoca reenvíos.
- El proceso aparte evalúa permisos con el servicio del negocio, no con el activo en la sesión. En
  sucursales con un servicio distinto puede bloquear donde la API permitió; no habilita de más.

## Fuera de alcance / pendientes antes de uso real

Emisión real y homologación; ARCA; reglas de período y vencimiento fuera de DEV; causa del primer
rechazo DEV; webhook en ambiente compartido; operación del proceso aparte (monitoreo de
`review`); decisión sobre otorgar `emit_dev_invoices` por persona; textos y accesibilidad;
confirmación del proveedor sobre «PROGRAMADO Y APROBADO. SE EMITE EL dd/mm/aaaa» (consulta
preparada, no enviada: `docs/gestion-comercial/fiscal/CONSULTA_SOPORTE_ESTADO_PROGRAMADO.md`).

🤖 Generated with [Claude Code](https://claude.com/claude-code)
