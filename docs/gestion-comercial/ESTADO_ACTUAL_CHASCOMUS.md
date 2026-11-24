# Estado de Gestión Comercial — Chascomús (extracto técnico publicado)

> **Versión publicada y saneada.** Conserva solo las secciones que cita el código
> (`sales/tests/test_pos_other_payment.py` §9 y `treasury/sale_postings.py` §18), con su
> numeración original. Son decisiones técnicas con datos ficticios de ensayo. El resto del documento
> (estado del comercio, decisiones pendientes y recorridos con su personal) queda en la versión
> local, que no se publica; las referencias a otras secciones o a `DISENO_FUNCIONAL_STOCK_UBICACIONES.md`
> remiten a ella.

## 9. Actualización — medio de pago «Otro» (2026-11-17)

**Commit local** en `feat/stock-availability-a`, posterior a `cc22c65` (sin push). El
detalle está en `DISENO_FUNCIONAL_STOCK_UBICACIONES.md` §0OT.

**Contrato**

- «Otro» se envía y se guarda como **`other`**, con la etiqueta visible **«Otro»**.
- Es el valor que ya usaban la venta (`Sale.PaymentMethod.OTHER`), la cola offline y la cuenta «otro» de tesorería. Se agregó a `cash.Payment.Method`.
- **Migración** `cash.0009_payment_method_other`: solo cambia los choices de `Payment.method` y `CashMovement.method`. No toca el esquema ni migra datos.
- **No es cuenta corriente**: no registra deuda ni saldo.

**Efecto**

- **Caja**: «Otro» aparece aparte en «Cobros por medio». El efectivo esperado sigue sumando solo `cash`, y el vuelto se calcula solo sobre las líneas de efectivo.
- **Pagos divididos**: cada línea conserva su medio e importe. La venta resumida usa el medio de mayor importe (regla existente).
- **Reportes**: el resumen y los cierres agrupan por medio con su etiqueta; los filtros «Operación» suman «Otro».
- **Tesorería**: sin cambios (`default_other_account`).

**Ventas anteriores**

- Los pagos `account` existentes quedan como están, con la etiqueta «Cuenta corriente».
- Un payload antiguo con `account` se sigue guardando como `account`: no se reinterpreta.
- Las ventas offline con «Otro» que habían fallado (el servidor rechazaba `other`) quedaron `failed` sin reintento automático. Se pueden reintentar a mano desde la cola.

**Evidencia ejecutada hoy**

- **Vitest**: 30 pruebas del bloque OK.
  - SP6 actualizada: «Otro» → `other`.
  - Vuelto con efectivo + «Otro».
  - Payload online con el panel real.
  - Venta offline guardada, enviada y reintentada.
  - Resumen de caja.
- **Regresión frontend**: `pos`, `cash` y `reports`, 301 OK. Las 6 fallas de `pos.test.tsx` son las de siempre. `tsc` sin errores.
- **Backend**: `sales.test_pos_other_payment`, 6 OK, por HTTP POS real más el detalle y el resumen de reportes de Gestión. Regresiones `test_pos_fractional_sales` y `test_pos_offline_bootstrap` OK.
- **`reports.test_reports_api`**: 4 fallas de cierres de caja, **idénticas con el código de `cc22c65`** (preexistentes; 3 corregidas en §10).
- **Navegador** (base descartable, caja abierta con $1.000):
  - Venta #3 con «Otro» $1.000.
  - Venta #4 con Efectivo $1.200 + «Otro» $800.
  - Caja POS: efectivo esperado $2.200.
  - Gestión → Caja: «Efectivo $1.200 · Otro $1.800».
  - Ventas: #3 «Otro», #4 «Efectivo».
  - Base: pagos `other`/`cash` y ningún `account`.

**Pendientes reales** (defectos previos encontrados; no se corrigieron aquí):

1. ~~`GET /api/v1/reports/payments/` devuelve el ranking de productos~~ **Resuelto** (§10): hay una segunda clase `PaymentsReportView` que pisa a la primera en `reports/views.py`. Afecta al reporte de pagos de todos los medios.
2. ~~La venta offline con «Tarjeta» (`card`) falla al sincronizar: `Payment.Method` no tiene `card`.~~ **Resuelto** (§12): la venta offline elige Débito o Crédito.
3. El detalle de venta de Gestión no lista las líneas de pago, solo el medio resumido. La API sí las devuelve.
4. ~~Los movimientos manuales de caja suman al efectivo esperado sin mirar su medio.~~ **Resuelto** (§10).
5. Cuenta corriente real: sigue sin implementar. Requiere decisión del cliente (§4.7).

---

## 18. Actualización — Tesorería por línea de pago (T2, 2026-11-21)

### 18.1 Problema reproducido (antes del cambio)

Base descartable, dentro de una transacción revertida al final, de modo que no quedó nada escrito.

**Datos**

- Venta de $1.000 cobrada con $400 en efectivo y $600 en débito.
- Cuenta «Caja» mapeada a efectivo y cuenta «Tarjetas» mapeada a tarjeta.

| Dónde | Resultado |
|---|---|
| `cash.Payment` | Correcto: efectivo 400 y débito 600 |
| Caja (efectivo esperado) | Correcto: 400 |
| Tesorería | **Una transacción de $1.000 en «Caja»** |
| Venta de $1.000 **solo con débito** | También **$1.000 en «Caja»** |

**Causa.** La señal `post_save` de `Sale` (`treasury/signals.py`) creaba la transacción al guardar
el total.

- En ese momento las líneas de pago todavía no existían.
- El medio resumido seguía en su valor por defecto (`cash`); el POS no lo manda.
- Después la señal no volvía a actuar, por idempotencia.

Por eso **toda** venta del POS con líneas de pago se registraba como efectivo, aun con un solo
medio. El plan suponía «el medio de mayor importe». Era peor.

### 18.2 Caminos trazados

| Camino | Crea líneas `Payment` | Tesorería ahora |
|---|---|---|
| Caja POS en línea (`POST /pos/sales/`, `PosSaleCreateSerializer`) | Sí | **Una transacción por línea** |
| Sincronización offline (mismo endpoint, `client_order_id`) | Sí | Ídem. El reintento devuelve `duplicate` antes de crear nada |
| Gestión `POST /sales/` con `payments` | Sí | Ídem |
| Gestión, formulario «Nueva venta» (`payment_method`, sin `payments`) | No. La venta queda «pendiente de cobro» en Caja | **Sin cambios**: una transacción por el total, con el medio declarado (señal) |
| Módulo de pedidos (`orders/serializers.py`, crea la venta sin líneas) | No | **Sin cambios** (señal) |
| Pago registrado después en Caja / cobro masivo al cierre (`cash/serializers.py`, `collect_pending_session_sales`) | Sí, sobre una venta ya creada | **Sin cambios**: no se registra, porque la venta ya tiene la transacción por el total |
| Cobro de pedidos de venta (`add_payment`, P14) | No: crea un `CashMovement` y un `OrderPayment` | **No comparte el servicio**; fuera de este bloque (además responde 403, P14) |
| Anulación de venta (`SaleCancelSerializer`) | — | No toca pagos ni Tesorería (§18.5) |

**Consumidores de `reference_type='sale'`**

- `treasury/serializers.py` lo muestra como tipo «Venta».
- La lista de Movimientos lo muestra igual.
- Los saldos de cuenta suman las transacciones `posted`.

Ninguno suponía una sola transacción por venta, así que no hubo que cambiarlos.

### 18.3 Política final

- **Una transacción IN por línea de pago**, por el importe de la línea, en la cuenta de su medio:

  | Medio | Cuenta (mapeo de `TreasurySettings`) |
  |---|---|
  | `cash` | efectivo |
  | `debit`, `credit` | tarjeta |
  | `transfer` | banco |
  | `wallet` | Mercado Pago |
  | `other` | otros |

- **Sin mapeo**, se usa la cuenta activa del tipo esperado **solo si es la única**. Ya no se cae «a la
  primera cuenta de efectivo».
- **Vínculo.** Cada transacción conserva `reference_type='sale'` y `reference_id=<venta>` y suma
  `sale_payment=<línea>`. La relación es uno a uno: una línea nunca genera dos movimientos.
- **Misma cuenta para dos medios** (débito y crédito a «Tarjetas»): dos transacciones. Se conserva
  el desglose y la suma es el total cobrado.
- **Vuelto.** Nunca llega al servidor: la pantalla lo calcula y manda lo aplicado. La suma de las
  líneas debe ser igual al total; pagar de más se rechaza.
- **Cuenta corriente** (`account`): no es dinero ingresado y no se registra. El estado lo informa en
  `not_money_in`. No se implementó ningún ledger.
- **Caja**: el efectivo esperado sigue contando solo `cash` (`compute_session_totals`, sin cambios).
- **Todo o nada con configuración incompleta.**
  - Si un medio no tiene cuenta válida (sin mapeo ni cuenta única del tipo, cuenta **inactiva** o de
    **otro negocio**), no se registra **ninguna** línea de la venta. Tampoco el efectivo.
  - La venta se crea igual, como hoy, y el servidor registra un aviso.
  - La venta expone `treasury_status: incomplete` con `treasury_detail` («Sin cuenta válida para:
    debit.»). No se presenta como conciliada.
- **Negocio sin ninguna cuenta activa**: no usa Tesorería. No se registra nada y el estado es
  `not_used`, como antes.
- **Estado visible** en el detalle de la venta (`GET /sales/{id}/` y la respuesta del POS):
  `treasury_status` y `treasury_detail`. Los valores son `posted`, `posted_cancelled_sale`,
  `legacy_total`, `incomplete`, `not_used` y `nothing_to_post`.
- **Atomicidad.** El registro corre en la misma transacción que la venta, sus líneas y el stock. Una
  falla en cualquier movimiento revierte todo: no queda una distribución parcial.
- **Reintentos y concurrencia.**
  - El reenvío del POS u offline con el mismo `client_order_id` responde `duplicate` sin crear nada.
  - `post_sale_payments` bloquea la venta y saltea las líneas ya registradas. La restricción única
    lo garantiza también en la base.

### 18.4 Migración

`treasury/0010_transaction_sale_payment` agrega `Transaction.sale_payment`: `OneToOneField` a
`cash.Payment`, nullable, `PROTECT`.

- Es una columna nueva más un índice único parcial.
- No toca datos existentes.
- Las transacciones anteriores quedan con `NULL`.

### 18.5 Anular no es devolver

**Política vigente, sin cambios.** La anulación de una venta revierte el stock y no toca las líneas
de pago ni Tesorería. El cobro sigue registrado, y el estado pasa a `posted_cancelled_sale`.

**Si hubo devolución de dinero**, se registra aparte en Tesorería:

- un egreso;
- o anular la transacción (`void`, que exige `manage_finance`).

Este bloque no la automatiza ni la infiere.

### 18.6 Históricos: cómo detectarlos (sin reescribirlos)

Las ventas anteriores no se modificaron.

**Ventas probablemente mal registradas**

Son las que tienen líneas de pago y una única transacción por el total (`sale_payment` nulo) **y**:

- más de un medio;
- o un medio distinto del tipo de la cuenta usada.

```python
from django.db.models import Count
from apps.cash.models import Payment
from apps.treasury.models import Transaction

legacy = Transaction.objects.filter(business=b, reference_type='sale', sale_payment__isnull=True, status='posted')
for t in legacy.select_related('account'):
    methods = set(Payment.objects.filter(sale_id=t.reference_id).values_list('method', flat=True))
    if methods and (len(methods) > 1 or t.account.type != {'cash': 'cash', 'debit': 'card_float', 'credit': 'card_float',
                                                           'transfer': 'bank', 'wallet': 'mercadopago'}.get(next(iter(methods)))):
        print(t.reference_id, t.account.name, t.amount, sorted(methods))
```

**Ventas nuevas con configuración incompleta**

Son las que no tienen ninguna transacción, pero sí líneas de dinero, en un negocio con cuentas
activas. `sale_treasury_status(sale)['status'] == 'incomplete'` las identifica una por una.

**Qué queda fuera de este bloque**

- Su conciliación: un ajuste o una reclasificación entre cuentas, decidida por el comercio.
- Un comando para registrarlas después de completar la configuración. `post_sale_payments` es
  idempotente y sirve de base.

### 18.7 Pruebas

**`treasury.tests.test_sale_payment_postings`: 17 OK.** Datos ficticios, PostgreSQL de compose.

| Caso | Resultado |
|---|---|
| Efectivo 400 + débito 600 | Dos transacciones (Caja 400, Tarjetas 600), cada una con su `sale_payment`. Efectivo esperado = 100 inicial + 400 |
| Un solo medio (débito) | Tarjetas 1.000 (antes: Caja) |
| Transferencia + Otro | Banco 700, Otros 300; efectivo esperado sin cambios |
| Débito + crédito a la misma cuenta | Dos transacciones, suma 1.000 |
| Efectivo con vuelto | Se registra lo aplicado (1.000). Un pago de 1.500 por 1.000 → rechazado (400) |
| Efectivo + cuenta corriente | Solo el efectivo; `not_money_in` 600 |
| Venta sin líneas (Gestión) | Una transacción por el total con el medio declarado (`legacy_total`) |
| Aislamiento | Un mapeo a la cuenta de otro negocio no se usa → `incomplete`, sin transacciones |
| Cuenta faltante o inactiva | Ninguna transacción (ni el efectivo), `incomplete` con el medio; venta y pagos intactos |
| Cuenta única del tipo sin mapeo | Se usa. Con dos del tipo → `incomplete` |
| Negocio sin Tesorería | Nada registrado, `not_used`, Caja igual |
| Re-registro | `post_sale_payments` otra vez → 0, sin cambios |
| Reintento POS/offline real (`/pos/sales/`, token de empleado) | 201 y luego `duplicate`; siguen 2 transacciones |
| Falla en el 2.º movimiento | No queda venta, pago ni transacción |
| Anulación | Venta anulada; pagos y transacciones intactos; `posted_cancelled_sale` |
| HTTP Gestión con `payments` | 201, `treasury_status: posted` |
| Concurrencia | Dos registros simultáneos de la misma venta → uno escribe 2 y el otro 0 |

**Suites relacionadas, en una corrida:** `apps.treasury`, `apps.cash`, `apps.reports`,
`sales.test_pos_other_payment`, `sales.test_pos_concurrent_sales`, `sales.test_pos_sales` y
`catalog.test_product_sellability`.

- **333 pruebas**, con 25 fallas y 2 errores. **Todas preexistentes**:
  - `sales.test_pos_sales` (A1, A2, A3, A5, A10, C1, C2, C6, C7, C9 y el error C8) y `cash` (backfill
    y 2 de cobro de pendientes): coinciden con la lista B5 de §0.2.
  - `treasury.test_document_pipeline` y `treasury.test_expense_document` (12 fallas y 1 error,
    extracción QR/OCR de comprobantes de gasto): **no estaban en B5**. Se comprobó que fallan igual
    sin los cambios de T2 (código retirado temporalmente, misma corrida de 120 pruebas: 12 fallas y
    1 error).
- Esas suites escriben PDFs en `services/api/media/treasury/documents/`. Se borraron solo los
  generados por estas corridas.

### 18.8 Recorrido en navegador (base descartable, 2026-11-21)

**Entorno**

- Base `mirubro_imp1_ensayo_descartable`.
- Negocio «ENSAYO TESORERIA Pintureria ficticia» con 5 cuentas mapeadas, una caja física, una cajera
  POS y un producto de $1.000.
- API temporal sobre esa base; después se restauró `api-stock-e`.

| # | Paso | Resultado |
|---|---|---|
| 1 | POS: abrir caja con $100 | «Efectivo esperado $100» |
| 2 | Venta de $1.000: efectivo 400 + débito 600, «¿Con cuánto paga?» 500 | La pantalla mostró vuelto $100. `POST /pos/sales/` 201, `treasury_status: posted` |
| 3 | Terminal | Efectivo esperado $500, ventas $1.000. El vuelto no suma |
| 4 | Gestión › Finanzas › Cuentas | «Efectivo del local» $400, «Tarjetas ficticias» $600, demás en $0 |
| 5 | Finanzas › Movimientos | «Venta #1 · Débito» +$600 y «Venta #1 · Efectivo» +$400 |
| 6 | POS: cerrar caja contando $500 | Base: esperado 500, contado 500, diferencia 0, «Caja ficticia 1» |
| 7 | Base | 2 pagos, 2 transacciones `posted` con su línea; stock 20 → 19 |

### 18.9 Límites

- **Ventas sin líneas de pago** (formulario de Gestión, módulo de pedidos) siguen con una transacción
  por el total y el medio declarado.
  - Los cobros que después se registran en Caja para esas ventas no se reflejan por medio.
  - Si el formulario cobra con un medio y luego en Caja se cobra con otro, Tesorería conserva el
    declarado.
  - Igualarlo exige pasar el formulario a líneas de pago, que es otro bloque.
- **No hay devolución de dinero automática** al anular (§18.5).
- ~~Ventas `incomplete` sin reproceso~~ **Resuelto en §19.1**: Finanzas › Ventas por registrar y su recuperación.
- **Medio resumido de la venta.** `Sale.payment_method` sigue siendo el de mayor importe. Es
  informativo; Tesorería ya no lo usa para ventas con líneas.
- **Pantalla.** Ninguna pantalla de Gestión muestra todavía `treasury_status`; está en la API.

---
