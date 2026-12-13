# Rama fiscal (TusFacturasAPP API DEV): alcance total, migraciones y pendientes

Rama local `feat/fiscal-inc3-api`, base `origin/develop` = `11bbcfe` (sin divergencia al
2026-12-12). Todo lo que emite está limitado a **API DEV, simulado y sin validez fiscal**. ARCA no
está enlazado y producción no tiene ningún camino de emisión.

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

## 3. Qué se probó contra API DEV y qué con el proveedor falso

**Contra TusFacturasAPP API DEV (real, 2026-12-11).** Son las únicas llamadas reales de la rama:
- consulta de numeración (último número 1);
- envío 1 a `nuevo_encola`: rechazado por el proveedor (`TFC-8002`, `TFC-6001`); comprobante y
  trazabilidad conservados; una consulta `EXT_REF` sin resultados;
- envío 2: `queued`, webhooks `encolado` y `emitido`, conciliado `issued`, número 1,
  `fiscal_validity = simulated`, sin CAE.

**Esa es la única emisión simulada verificada contra API DEV.** Se hizo con el script de los
incrementos de F2, antes del incremento 3. **El proceso aparte, la API del incremento 3, la
pantalla, la conciliación acotada y el seguimiento nunca se ejecutaron contra API DEV.**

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
| Base vacía (PostgreSQL 16, contenedor descartable) | `migrate`: **292 migraciones aplicadas sin errores** (293 en total con `showmigrations`, 0 pendientes); `fiscal` revertida a cero y reaplicada sin errores; `makemigrations --check`: sin cambios. Contenedor eliminado después. |
| Escaneo de secretos del diff | Limpio |
| Demo local | Reiniciada con el código final; credenciales de demo con prefijo; la protección corta sin el proveedor falso y deja pasar con él. |

Nota: una prueba de conciliación acotada dependía de un margen de 1 s de reloj real y falló una vez
con la máquina cargada; ahora avanza hasta la hora programada y no depende de la carga.

## 5. Revisión del diff contra `origin/develop`

| Área | Resultado | Cambios |
|---|---|---|
| Permisos y aislamiento | Todas las vistas filtran por `request.business`; los IDs del cuerpo se validan contra el negocio y el comprobante; las rutas DEV dan 404 sin DEBUG; `emit_dev_invoices` solo para dueño y administrador, nunca por defecto a encargado o roles menores. | El proceso aparte ahora **revisa también el plan y la suscripción** al ejecutar (antes solo permisos). |
| Envío único y recuperación | Ningún camino envía dos veces: la fase 1 confirma autorización consumida + `sending` + `dispatch_count` antes de la red; la recuperación solo reencola si nada se consumió. | **Orden de bloqueo** venta → comprobante → punto de venta en el envío (antes inverso a la preparación: posible deadlock). **Horas reales** en la toma de solicitudes y de conciliaciones (antes la hora de inicio de la pasada podía hacer vencer una toma ajena) y liberación solo de la toma propia. |
| Secretos | Sin credenciales, claves, rutas personales ni hosts de túnel en ningún commit. Las respuestas no devuelven credenciales ni cuerpos crudos; los logs llevan solo IDs y códigos. | — |
| Configuración DEV | Todo `FISCAL_DEV_*` vacío o falso por defecto y forzado a apagado sin DEBUG; `FISCAL_DEV_UI_ENABLED=false`; producción sin camino de emisión (tres barreras). | **Con el interruptor apagado no sale ninguna consulta de conciliación** (antes la conciliación corría igual). El receptor de webhook ya no hereda URL ni CA del proveedor falso. |
| Demo sin proveedor falso | **Era un bloqueo:** sin `FISCAL_DEV_PROVIDER_BASE_URL`, la conciliación (y el envío si estaba encendido) usaba la URL real con las credenciales ficticias de la demo. | `apps/fiscal/demo_guard.py`: las credenciales de demo llevan un prefijo; con ellas, si el proveedor no es el falso local, el envío falla con `demo_requires_fake_provider` **antes** de consumir la autorización, la conciliación se rechaza **sin cambiar estado**, y el transporte HTTPS se niega como segunda barrera (cubre también los scripts). Depende de los datos, no del entorno. |

## 6. Pendientes productivos (antes de cualquier uso real)

1. **Emisión real:** no existe camino; habilitarla es otra fase con decisión explícita
   (homologación, ARCA enlazado, `ENABLED_ENVIRONMENTS`, puerta `emission_not_implemented`).
2. **Reglas fiscales fuera de DEV:** período facturado y vencimiento (hoy reglas de prueba DEV).
3. **Causa del primer rechazo** (`TFC-8002`/`TFC-6001`) sin aislar; preguntas abiertas al
   proveedor en `PREGUNTAS_PROVEEDOR_TUSFACTURAS.md`.
4. **Webhook en un ambiente compartido:** hoy solo túnel local con proceso propio.
5. **Proceso aparte en otro ambiente:** `fiscal_dev_worker` o Celery beat con el interruptor,
   monitoreo y alertas de solicitudes en `review`.
6. **Permiso `emit_dev_invoices`:** decidir si se otorga por persona y revisar su texto.
7. **Textos y accesibilidad del panel** con negocio y con lector de pantalla.
8. **Decisión sobre la conciliación tras una manual:** una conciliación manual que resuelve a
   «en cola» no programa una automática; se vuelve a pedir a mano.
9. **Servicio evaluado por el proceso aparte:** usa el servicio del negocio, no el activo en la
   sesión; en sucursales con servicio distinto puede bloquear donde la API permitió (no habilita
   de más).
