# Facturación electrónica: Mi Rubro → TusFacturasAPP → ARCA (diseño)

- Fecha: 2026-12-05 (revisión 2, con F1). Comercio objetivo: Pinturería Chascomús (Gestión).
- Rama: `feat/fiscal-tusfacturas`, creada desde `pub/chascomus-gestion` `4aab76b` (base con el
  circuito vigente de Gestión: ingreso por línea de cobro, CAJA-1, stock por ubicación).
- Alcance: diseño y bloque F1 (base fiscal **sin emisión**). No se emitió ningún comprobante ni
  se usaron credenciales reales.
- Revisión 2: se eliminó la regla que reenviaba tras consultas vacías y numeración sin cambios;
  la exclusión entre procesos pasa a estado persistido; matriz fiscal con fuentes de ARCA
  (RI → monotributista = A); precios con IVA, alícuotas y unidades sin valores por defecto;
  cálculo desde los importes guardados en la venta.

## 1. Qué existe hoy en el código

| Pieza | Estado | ¿Sirve? |
|---|---|---|
| `invoices.Invoice` | Comprobante **interno, no fiscal**: numeración propia (`InvoiceSeries`, letra «X»), `OneToOne` con `Sale`, estados `issued`/`voided`, PDF propio (`invoices/pdf.py`). Solo ventas `completed`. | No como registro fiscal: la relación 1:1 impide factura + nota de crédito, y la numeración la asigna ARCA, no nosotros. Se conserva para quien no factura electrónicamente. |
| `invoices.DocumentSeries` | Series con letra, punto de venta y tipos (factura, NC, ND, remito). Numerador local con `select_for_update`. | Solo como referencia visual; **no** debe numerar comprobantes fiscales. |
| `business.BusinessBillingProfile` | Razón social, CUIT, condición de IVA (RI, monotributo, exento…), IIBB, inicio de actividades, domicilio fiscal en texto libre. | Sí: datos del emisor. Falta provincia codificada y validación de CUIT. |
| `customers.Customer` | `doc_type` (dni, cuit, passport, other), `doc_number`, `tax_condition` (consumer, registered, monotax, exempt, other), dirección y provincia en texto libre. | Sí, con mapeo y validaciones (ver §6). |
| `catalog.Product` | `price` y `cost`; **sin alícuota de IVA** ni indicador de precio con o sin IVA. | Falta el dato fiscal. |
| `sales.Sale` / `SaleItem` | Estados `completed`/`cancelled`; `discount` global en pesos (§7); ítems con `quantity` (2 decimales), `unit_price`, `line_total` (lo cobrado) y nombre copiado. Sin datos fiscales. | Sí: origen de importes y cantidades. |
| Cobros (`cash.Payment`) y Tesorería | Líneas de pago por medio; `sale_treasury_status` calcula `pending_collection` (saldo por cobrar). | Sí: el estado de cobro ya está separado y se mantiene así. |
| Anulación (`SaleCancelSerializer`) | Revierte stock y pasa la venta a `cancelled`; **no mira comprobantes**. | Hay que bloquearla o condicionarla si hay factura electrónica (§8). |
| `tax_backup` | Respaldo de comprobantes de **compras/gastos** (`FiscalDocument`). | No es emisión. Ojo: el nombre `FiscalDocument` ya está usado. |
| Cifrado (`merchant_payments.fields.EncryptedTextField`, `crypto.py`; también `leads/crypto.py`) | Fernet con clave dedicada por propósito, con *checks*. | Sí: patrón para las credenciales del proveedor, con clave propia. |
| Ciclo de vida y outbox (`billing.WebhookDelivery`, `leads.IntegrationOutbox`) | Reintentos con lease, `SKIP LOCKED`, estados finales. | Patrón para la conciliación (F2), sin reintento automático de emisiones. |
| Permisos y plan | `gestion.invoices` (entitlement) e `issue_invoices` / `view_invoices` (RBAC). | Sí: se reutilizan; F1 agrega `manage_fiscal_settings` para credenciales y configuración (§11). |
| Web | `app/gestion/facturas`, `ventas/invoice-actions.tsx`, `components/invoicing/*`. | Base para la pantalla; hoy muestran el comprobante interno. |

POS y Gestión crean la misma `Sale`, así que el diseño cubre ambos canales. Las ventas de
Gestión pueden quedar con saldo por cobrar (`pending_collection > 0`).

## 2. TusFacturasAPP: lo que dice la documentación oficial

Fuentes: portal de desarrolladores (índice `developers.tusfacturas.app/llms.txt`) y centro de
ayuda (`ayuda.tusfacturas.app`). Leído el 2026-12-05.

| Tema | Confirmado | Fuente |
|---|---|---|
| Autenticación | `apitoken`, `apikey`, `usertoken` en el cuerpo JSON de cada `POST`; TLS 1.2+. Se obtienen en «Mi espacio de trabajo > Puntos de venta», por punto de venta. | `como-empiezo/api-factura-electronica-afip-autenticacion`, `como-paso-a-produccion` |
| Emisión instantánea | `POST /app/api/v2/facturacion/nuevo`. `numero` opcional (si no se envía, toma el siguiente). | `referencia-api-afip-arca` |
| Emisión asíncrona | `POST /facturacion/nuevo_encola`; `external_reference` obligatorio, `numero = 0`, webhook por punto de venta. | `api-factura-electronica-afip-facturacion-nuevo-comprobante-1` |
| Respuesta | `error` S/N, `errores`, `error_details`, `cae`, `vencimiento_cae`, `comprobante_nro`, `afip_qr`, `comprobante_pdf_url`, `comprobante_ticket_url`. Errores de negocio con HTTP 200 y `error: "S"`. CAE y QR con espacio final. | ídem; `api-factura-electronica-afip-consulta-de-comprobantes` |
| Consulta | Simple: `/facturacion/consulta` por tipo + punto de venta + número (devuelve `status`: EMITIDO, EN COLA…). Avanzada: `/facturacion/consulta_avanzada` por fecha, rango o `EXT_REF`/`EXT_REF_LIST`; solo del punto de venta de las credenciales. Último número: `/facturacion/numeracion`. | `consulta-avanzada`, `…consultar-numeracion-de-comprobantes` |
| `external_reference` | Hasta 255 caracteres; «TusFacturasAPP no valida su unicidad». | `referencia-api-afip-arca` |
| PDF | URL temporal, válida el día de la consulta; `/facturacion/regenerar_pdf`. Hay que guardar el archivo. | `referencia-api-afip-arca`, `regenerar-el-archivo-pdf` |
| Nota de crédito | Mismo esquema, tipo `NOTA DE CREDITO A/B/C`; `comprobantes_asociados` (hasta 10) o un período; parcial o total; mismo CUIT y moneda. | `api-factura-electronica-afip-notas-credito-debito` |
| Precios | A y B: `precio_unitario_sin_iva`; C: precio final sin IVA discriminado. Alícuotas: 27, 21, 10.5, 0, −1 (exento), −2 (no gravado). | `referencia-api-afip-arca`, `parametros/tablas-de-referencia` |
| Descuentos | `bonificacion_porcentaje` por ítem; `bonificacion` global en importe sin IVA sobre el primer subtotal. | `referencia-api-afip-arca` |
| Redondeo | Recalcula totales desde los ítems; precio unitario hasta 3 decimales; IVA por alícuota sobre el subtotal, no por ítem; medio a par (*round half even*). Tolerancia: «hasta $0,03» hoy; 0,01 en cuentas API DEV desde 14/11/2026 y para todas desde 01/02/2027. No valida sumatorias: las valida el integrador. | `redondeos`, `referencia-api-afip-arca` |
| Webhooks | Por punto de venta; cabecera `TF-WebhookToken` (token fijo, sin firma HMAC); eventos `encolado`, `emitido`, `error`, `eliminado`, `cambio_fecha`; reintentos hasta ~12 h. | `webhooks-notificaciones` |
| ARCA | Certificado de enlace para el CUIT de la sesión; punto de venta habilitado para web service (RECE); «Recuperar numeración desde ARCA» una vez; error conocido «El comprobante existe en ARCA pero no en TusFacturasAPP» tras caídas de ARCA. | `mi-cuenta/solicitar-certificado-de-enlace-con-afip`, `errores-comunes-de-arca-en-tusfacturasapp` |
| Plan API DEV | Existe; una cuenta enlazada con ARCA ya no puede usarlo (sugieren otra cuenta). | `como-paso-a-produccion` |
| Tope consumidor final | `/facturacion/topecf` devuelve el monto. | `…consulta-de-tope-para-ventas-a-consumidor-final` |
| Payload de emisión | `cliente` (`documento_tipo`, `documento_nro`, `razon_social`, `domicilio`, `provincia` codificada, `condicion_iva`, `condicion_pago`, `envia_por_mail`), `comprobante` (`fecha`, `tipo`, `operacion`, `punto_venta`, `moneda`, `cotizacion`, `vencimiento`, `rubro`, `rubro_grupo_contable`, `detalle`, `bonificacion`, `total`). Ítem: `cantidad` (2 decimales), `producto` (`descripcion` 4–255, `codigo`, `lista_precios`, `unidad_bulto`, `precio_unitario_sin_iva`, `alicuota`, `unidad_medida`), `afecta_stock`. Tablas de provincias (1 CABA, 2 Buenos Aires… 24 Tucumán) y de unidades (1 kg, 2 m, 5 l, 7 unidades…). Máximo 130 ítems. | `referencia-api-afip-arca`, `parametros/tablas-de-referencia` |
| Leyenda RI → monotributista | El proveedor la imprime automáticamente en sus PDF; indica **no** enviarla. | `referencia-api-afip-arca` |
| Límite | 25 solicitudes cada 10 s; HTTP 429 al excederlo. | `referencia-api-afip-arca` |

**Antecedente confirmado por el proveedor (no documentado públicamente):** dentro de un mismo
espacio de TusFacturasAPP se comparten clientes y productos. El diseño lo toma como dato (§3).

**No confirmado.** Las preguntas formales, con su impacto, están en
[`PREGUNTAS_PROVEEDOR_TUSFACTURAS.md`](PREGUNTAS_PROVEEDOR_TUSFACTURAS.md) (P01–P20). En el
código figuran en `PROVIDER_QUESTIONS`, clasificadas en **bloqueantes generales** (P01–P05,
P08), **bloqueantes por operación** (P06, P07, P09–P13, P15, P18) y **decisiones internas** (P14,
P16, P17, P19, P20, que no bloquean). No se supone su respuesta. Resumen:
1. Si un espacio admite varios CUIT y si las credenciales valen por punto de venta o por espacio.
2. Idempotencia: no existe. No está documentado qué pasa con dos envíos iguales en modo
   instantáneo ni si hay un criterio concluyente de «no emitido» (§5).
3. Entorno de pruebas: plan API DEV sin URL, modo *testing* ni CUIT de prueba documentados. No
   se supone que API DEV autorice ante ARCA, devuelva CAE reales o se comporte igual que producción.
4. Restricción de credenciales por IP; catálogo numérico de errores; tiempos de espera.
5. `tipo` en `numeracion`: la tabla dice numérico y el ejemplo usa texto (`"FACTURA B"`). F1 usa
   texto.
6. Valor de `alicuota` en ítems de Factura C (la documentación solo dice «precio final»).
7. Datos del receptor anónimo (consumidor final sin documento): `razon_social`, `domicilio` y
   `provincia` son obligatorios y no hay valor documentado.
8. `periodo_facturado_desde/hasta` en facturas solo de productos: «obligatorio, salvo que la
   configuración del CUIT/PDV lo permita».
9. Cómo se aplica `bonificacion` global sobre el subtotal antes del IVA y su redondeo exacto.
10. Precio unitario: la tabla dice 2 decimales; la página de redondeos recomienda 3. F1 usa 3.
11. Plazo de las notas de crédito sobre el comprobante asociado (se mencionan 15 días).
12. Si la emisión **instantánea** acepta y guarda `external_reference`: la tabla de campos lo
    presenta como propio del modo asíncrono. No se supone ninguna de las dos respuestas. La
    conciliación del §5.3 depende de poder buscar por `EXT_REF`; sin confirmación, F2 no emite.
13. Significado exacto de `comprobante.vencimiento` (§7.1).

## 3. Aislamiento por negocio

- **Un negocio = un CUIT = un espacio de TusFacturasAPP propio.** El proveedor confirmó que en un
  espacio se comparten clientes y productos: un `cliente.codigo` o un producto de un negocio
  podría actualizar los de otro. El alta exige un espacio dedicado por negocio.
- Un punto de venta **no** aísla datos: solo separa la numeración y las credenciales. Dos
  negocios nunca comparten espacio aunque usen puntos de venta distintos.
- Las credenciales se guardan **por negocio y por punto de venta** (`FiscalPointOfSale`),
  cifradas con una clave propia (`FISCAL_PROVIDER_ENCRYPTION_KEY`). No vuelven por la API ni van a
  logs ni a los intentos registrados. Sin la clave no se pueden guardar ni leer.
- Cada operación resuelve las credenciales desde el negocio del comprobante, nunca desde un
  parámetro del cliente. Los permisos se verifican con el negocio activo.
- En los envíos van `afecta_stock = "N"` y `actualiza_precio = "N"`: Mi Rubro sigue siendo la
  fuente de stock y precios.
- Antes de usar un punto de venta se compara el CUIT del emisor guardado en la configuración
  fiscal con el del perfil de facturación del negocio; si difieren, se bloquea.

## 4. Vínculo venta ↔ comprobantes y estados separados

Nueva app `fiscal`; el nombre evita choques con `tax_backup.FiscalDocument`.

- `FiscalSettings` (1:1 negocio): habilitación (apagada por defecto), entorno, CUIT del emisor
  copiado, autorización para clase A, precios con IVA (**sin valor por defecto**: pendiente hasta
  confirmarlo), rubro y grupo contable, provincia del emisor, tope de identificación de consumidor
  final (sin valor por defecto).
- `FiscalPointOfSale`: negocio, número, credenciales cifradas, activo.
- `ProductFiscalData` (1:1 producto, opcional): alícuota y unidad de medida, **ambas sin valor por
  defecto**. No se crean automáticamente para productos existentes ni importados.
- `ElectronicVoucher`: negocio, `sale` (FK, **no** 1:1), punto de venta, `kind`
  (`invoice`/`credit_note`), tipo (`FACTURA B`…), comprobante asociado, `external_reference`
  (única en nuestra base), estado, número, CAE, vencimiento, totales calculados, diferencia contra
  la venta y una **copia de los datos fiscales usados** (emisor, receptor, ítems con alícuota y
  unidad, condición de pago, pedido sin credenciales) más una huella de la venta.
- `ElectronicVoucherAttempt`: cada llamada al proveedor con pedido saneado, respuesta, código
  HTTP, duración y resultado. Solo se agrega: no se edita ni se borra.

Tres estados independientes:

| Eje | Fuente | Valores |
|---|---|---|
| Venta | `Sale.status` | `completed`, `cancelled` |
| Cobro | `sale_treasury_status` / `pending_collection` | sin cobrar, parcial, cobrada (ya existe) |
| Facturación | derivado de `ElectronicVoucher` | `not_invoiced`, `prepared`, `in_progress`, `uncertain`, `review`, `invoiced`, `partially_credited`, `credited`, `rejected` |

Estados del comprobante: `draft` (preparado, sin enviar) → `sending` → `issued` | `rejected` |
`uncertain`. Desde `uncertain`: `issued` (verificado), `review` (revisión manual) o `not_issued`
(solo con confirmación concluyente, §5). `discarded` reemplaza a un borrador. No se borra ningún
comprobante. La preparación no modifica la venta ni sus cobros.

## 5. Respuestas perdidas y reintentos

El proveedor **no tiene idempotencia**: `external_reference` no se valida como único.

### 5.1 Exclusión entre procesos

Un `select_for_update` solo protege mientras dura la transacción; la llamada al proveedor ocurre
**después** de confirmarla, así que el bloqueo de fila no alcanza. La exclusión se apoya en estado
persistido:

1. En una transacción corta se bloquea la fila del punto de venta y se crea (o pasa) el
   comprobante a `sending`. Se confirma **antes** de llamar al proveedor.
2. Un índice único parcial de la base impide que exista más de un comprobante en `sending`,
   `uncertain` o `review` por punto de venta (ya está en el modelo de F1). Un segundo proceso falla
   al intentar pasar a `sending` aunque el primero haya terminado su transacción.
3. Si el proceso muere durante la llamada, el comprobante queda en `sending`. Pasado el tiempo
   máximo de la llamada se trata como `uncertain`; **nunca** se libera solo.
4. Mientras exista ese comprobante, el punto de venta no admite otro envío, la venta no admite
   otro comprobante y no se puede anular.

### 5.2 Envío y resultado

- Envío instantáneo (`/facturacion/nuevo`) sin `numero`. Antes se guarda el último número de
  `numeracion` (N0) solo como dato de auditoría: **no prueba nada por sí mismo**.
- Respuesta legible con `error = "N"` y CAE: se verifica (5.3) antes de marcar `issued`.
- Respuesta legible con `error = "S"`: `rejected`, con los errores. Sin catálogo de errores (P17)
  no se distingue un rechazo de una falla transitoria, así que la regla interna es conservadora:
  un `rejected` **no** habilita otro comprobante para esa venta hasta la confirmación concluyente
  de no emisión (P02) o una resolución manual registrada. Corregir implica **otro** comprobante
  con otra referencia.
- Timeout, error de red, 5xx, 429, mantenimiento o respuesta ilegible: **`uncertain`**, sin
  reintento automático. Se conservan el comprobante, su `external_reference` y su pedido.

### 5.3 Conciliación de un comprobante incierto

- Se consulta `consulta_avanzada` con `EXT_REF` (mismas credenciales del punto de venta),
  **solo si** el proveedor confirma que la emisión instantánea guarda la referencia (P01). Sin esa
  confirmación, este paso no existe y F2 no se habilita.
- **Encontrar la referencia no implica emisión.** Para marcar `issued`, la coincidencia debe ser
  **única** y cumplir todo:
  - estado emitido y CAE presente;
  - CUIT del emisor, punto de venta y tipo iguales a los guardados;
  - documento del receptor igual;
  - total (y neto/IVA por alícuota, si vienen) iguales a los calculados.
- Más de una coincidencia o cualquier diferencia: **`review`** (revisión manual). No se envía
  nada.
- Sin coincidencias: **sigue `uncertain`**. Que la numeración no haya avanzado, o varias consultas
  vacías, **no** prueban que no se emitió (puede existir en ARCA y no en el proveedor).
- Solo una **confirmación concluyente de no emisión** pasa a `not_issued` y habilita otro
  intento, con una referencia nueva. Qué cuenta como concluyente queda pendiente con el proveedor
  (B3). Hasta entonces, únicamente una resolución manual de un usuario autorizado, con la evidencia
  registrada (respuesta escrita del proveedor o consulta en ARCA del rango de números del punto de
  venta).
- El modo asíncrono (`nuevo_encola`) no resuelve la idempotencia y agrega un webhook con token
  fijo; no va en los primeros bloques.

## 6. Reglas fiscales: tipo de comprobante

Fuentes oficiales de ARCA:
[Régimen general: comprobantes](https://www.afip.gob.ar/facturacion/regimen-general/comprobantes.asp)
(menciona la RG 5762, vigente desde el 01/12/2025, que derogó la RG 1575 y la clase M) y
[Monotributo: facturación](https://www.afip.gob.ar/monotributo/ayuda/facturacion.asp).
Consultadas el 2026-12-05.

| Emisor | Receptor | Clase | Soporte en Mi Rubro |
|---|---|---|---|
| RI con autorización «A» simple | RI | A | Soportado |
| RI con autorización «A» simple | Monotributista | A, con la leyenda del crédito fiscal (Ley 27.618). La imprime el proveedor. | Soportado |
| RI | Consumidor final, exento | B | Soportado |
| RI | No categorizado / sin condición informada | B según ARCA | **Bloqueado**: el cliente debe tener la condición cargada (no se infiere) |
| RI con «A con leyenda Pago en CBU informada» u «Operación sujeta a retención» | RI o monotributista | A con leyenda | **Bloqueado** (no soportado en F1) |
| RI sin autorización de clase A declarada | RI o monotributista | — | **Bloqueado** hasta declararla |
| Monotributista | Cualquiera | C | Soportado (pendiente confirmación 6) |
| Exento en IVA | Cualquiera | C | Soportado (pendiente confirmación 6) |
| Cualquiera | Exterior (exportación) | E | **Bloqueado** |
| Turista del extranjero | — | B o T | **Bloqueado** |
| Emisor sin condición, «consumidor final» o «no responsable» | — | — | **Bloqueado** |

Además:
- Clase A exige CUIT del receptor con dígito verificador válido.
- Consumidor final sin documento solo hasta el tope de identificación configurado; sin tope
  configurado, se bloquea (el valor se obtiene de `/facturacion/topecf` o de la normativa vigente,
  no se asume).
- Condición del receptor: `consumer` → CF, `registered` → RI, `monotax` → M, `exempt` → E.
  `other` o vacío se bloquean.
- Documento: `dni` → DNI, `cuit` → CUIT (validado), `passport` → PASAPORTE. `other` se bloquea.
- Provincia del receptor: se traduce el texto libre a la tabla del proveedor; si no coincide
  exactamente con un nombre de la tabla, se bloquea.

## 7. Datos y cálculos

**Origen de los importes.** Se usan los ítems guardados en la venta (`SaleItem.quantity` y
`line_total`, que es lo cobrado), `Sale.subtotal`, `Sale.discount` y `Sale.total`. Nunca el precio
actual del catálogo. Se verifica que `Σ line_total = subtotal` y `subtotal − discount = total`; si
no, se bloquea.

**Qué es `Sale.discount`** (verificado en `sales/serializers.py` y `orders/serializers.py`):
importe global absoluto en pesos, restado del subtotal de los ítems a precio cobrado. Puede ser
negativo (recargo) si el negocio activa `allow_negative_price_or_discount`. Además, el circuito de
pedidos puede actualizar el descuento de una venta existente (`_update_existing_sale`): por eso la
preparación guarda una huella de la venta y F2 la vuelve a comparar antes de enviar.

**Precios con IVA.** Dato del negocio sin valor por defecto. Sin confirmar, se bloquea la
preparación para A y B. Si se confirmara que los precios **no** incluyen IVA, la venta no
representaría el total facturado: también se bloquea (no soportado).

**Alícuota y unidad.** Por producto en `ProductFiscalData`, cargadas explícitamente. No se
asignan 21 % ni «unidades» por defecto. Un ítem sin producto, sin alícuota o sin unidad bloquea.
La alícuota usada queda copiada en el comprobante.

**Cálculo (A y B).** Por ítem, `precio_unitario_sin_iva = line_total / (1 + alícuota) / cantidad`
con 3 decimales (*round half even*); exento y no gravado sin IVA. Se reproduce el cálculo del
proveedor: subtotal por alícuota sin redondear (Σ cantidad × precio), IVA por alícuota sobre ese
subtotal redondeado a 2 decimales, total = Σ subtotales redondeados + Σ IVA, a 2 decimales. Para
C, el precio final por unidad y total = Σ cantidad × precio.

**Descuento.**
- Una sola alícuota: `bonificacion` global = descuento sin IVA (a 2 decimales).
- Varias alícuotas con descuento: **bloqueado** en F1. El proveedor aplica `bonificacion` solo al
  primer subtotal y un porcentaje por ítem con 2 decimales no reproduce el importe exacto.
- Descuento negativo (recargo): **bloqueado**.

**Diferencia contra la venta.** Se envía el total recalculado (desde el 01/02/2027 el proveedor
exige que coincida con su cálculo). Diferencia contra `Sale.total`: 0 → sin aviso; hasta 0,01 →
aviso registrado en la copia; mayor → bloqueo. Nunca se modifica la venta ni los cobros para
compensarla.

**Otros bloqueos:** más de 130 ítems, cantidad o importe no positivo, descripción de menos de 4
caracteres, total no positivo, venta cancelada, venta de otro negocio.

**Emisor:** perfil de facturación con CUIT válido y condición de IVA; CUIT igual al de la
configuración fiscal; rubro y grupo contable cargados.

**Condición de pago** (`condicion_pago`): la elige quien prepara (decisión §9.2); sin ella se
bloquea. No se deduce del medio de cobro.

### 7.1 Vencimientos

Son dos datos distintos y no se mezclan:

| Dato | Qué es | Origen | En Mi Rubro |
|---|---|---|---|
| `comprobante.vencimiento` (pedido) | Fecha obligatoria del pedido, `dd/mm/aaaa`. Por su relación con `condicion_pago` (que trae días: 30, 60…), se entiende como **vencimiento de pago**; el significado exacto se pregunta (P13). | Lo envía Mi Rubro. | F1 la completa **provisoriamente con la fecha del comprobante**, como si todo fuera de contado, y la guarda en la copia como `payment_due_date` con regla `provisional_issue_date`. **Mientras la regla sea provisoria, ese borrador no puede enviarse** (`payment_due_date_provisional` en `send_blockers`). Se resuelve con la decisión interna §9.2 sobre la condición de pago y, solo para condiciones a plazo, con la respuesta P13; el borrador provisorio se descarta y se prepara uno nuevo. |
| `vencimiento_cae` (respuesta) | Vencimiento del CAE que otorga ARCA. | Solo la respuesta fiscal del proveedor (emisión o consulta verificada). | `ElectronicVoucher.cae_due_date`, vacío en todo borrador. F1 nunca lo completa ni lo estima; F2 lo registra únicamente desde una respuesta verificada. |

«El vencimiento usa la fecha del comprobante» se refiere solo a la primera fila: es un valor
provisorio del pedido, no un vencimiento del CAE.

### 7.2 Casos bloqueados

Cada caso devuelve un código explícito y no genera borrador. Ninguno se resuelve modificando la
venta ni sus cobros.

| Caso | Código | Por qué | Qué lo destraba |
|---|---|---|---|
| Recargo (descuento negativo, `allow_negative_price_or_discount`) | `sale_surcharge_unsupported` | El pedido no tiene un campo de recargo documentado; representarlo como ítem extra o subiendo precios cambia lo facturado respecto de la venta sin regla fiscal confirmada. | Respuesta P15 y decisión de producto sobre cómo mostrarlo. |
| Descuento con varias alícuotas | `discount_multiple_rates_unsupported` | `bonificacion` global se aplica al primer subtotal; `bonificacion_porcentaje` por ítem tiene 2 decimales y no reproduce el importe exacto. | Respuesta P09 (bonificación global con varias alícuotas) o una regla de prorrateo aprobada que dé el total exacto. |
| Precios con IVA sin confirmar / precios sin IVA | `prices_include_vat_pending` / `prices_exclude_vat_unsupported` | Sin el dato no se puede separar neto e IVA; con precios sin IVA la venta no representa el total facturado. | Confirmación del comercio (B6). |
| Producto sin alícuota o sin unidad; ítem sin producto | `product_vat_rate_missing`, `product_unit_missing`, `item_without_product` | No se asignan valores por defecto. | Carga explícita por producto. |
| Cliente sin condición de IVA soportada o sin documento | `receiver_condition_missing`, `receiver_document_missing` | No se infiere la condición. | Corregir el cliente. |
| A sin CUIT válido del receptor | `class_a_requires_cuit`, `receiver_cuit_invalid` | Requisito de la clase A. | Corregir el cliente. |
| Provincia del cliente fuera de la tabla | `receiver_province_unknown` | No se infieren alias («CABA», «Bs As»). | Corregir el cliente. |
| Autorización A con leyenda o sin autorización A | `class_a_variant_unsupported`, `class_a_authorization_missing` | Variantes no soportadas. | Desarrollo específico / dato del emisor. |
| Emisor sin condición soportada; receptor exterior o no categorizado | `issuer_condition_unsupported`, `receiver_condition_unsupported` | Fuera de la matriz §6. | — |
| Consumidor final sin documento sin tope o por encima del tope | `consumer_threshold_missing`, `consumer_identification_required` | El tope no se asume. | Cargar el tope; identificar al cliente. |
| Diferencia contra `Sale.total` mayor a $0,01 | `total_difference_exceeded` | No se compensa tocando la venta. | — (revisar la venta o los datos). |
| Venta inconsistente, cancelada, sin ítems, total no positivo, más de 130 ítems | `sale_*`, `too_many_items` | Integridad. | — |
| Venta con factura enviada, emitida o sin resolver | `invoice_already_in_progress` | Una sola factura activa por venta. | Resolver la anterior (F2/F3). |
| CUIT del perfil distinto del configurado; integración deshabilitada | `issuer_cuit_mismatch`, `fiscal_disabled` | Aislamiento. | Corregir la configuración. |

## 8. Flujo de pantalla y cuándo se emite

- Detalle de venta (Gestión) y ticket de POS muestran **Venta / Cobro / Factura** como tres
  indicadores separados.
- **Emitir factura**:
  1. Panel de vista previa (la preparación de F1): tipo, receptor, ítems con neto, IVA y total, y
     bloqueos o avisos.
  2. Al confirmar se envía y la pantalla muestra «Emitiendo…».
  3. Termina en «Emitida», con CAE y PDF; en «Rechazada», con el motivo; o en «Resultado
     incierto — verificando», que no deja reintentar.
- POS: después del cobro, «Facturar» con los mismos pasos. Si el resultado es incierto, la venta
  queda hecha igual y la factura pendiente de verificación.
- **Nota de crédito**: desde una factura emitida; total o parcial por ítems; motivo obligatorio.
- **Anular una venta con factura emitida**: no se permite sin nota de crédito total. Con un
  comprobante `sending`, `uncertain` o `review`, se bloquea hasta resolverlo.
- Configuración (dueño o administrador): datos del emisor, alícuotas y unidades por producto,
  credenciales por punto de venta (solo carga y reemplazo, nunca lectura), prueba de conexión con
  `numeracion` y la lista de lo que falta.

## 9. Decisiones pendientes (del negocio)

1. **¿Emisión automática o manual?** Recomendación: manual con confirmación en el primer tramo.
2. **Ventas sin cobrar (Gestión)** y condición de pago del comprobante: (a) facturar al vender,
   con «Cuenta corriente» o a plazo; (b) facturar recién al cobrar el total; (c) ambas según la
   venta. No se usa el medio `account` (CAJA-1).
3. **Notas de crédito:** ¿parciales por ítem o solo totales? ¿quién las emite? ¿reemplazan la
   anulación de venta? ¿qué pasa con el stock en una parcial?
4. ¿Se envía el comprobante por email desde el proveedor o desde Mi Rubro?
5. ¿El comprobante interno «X» sigue disponible en paralelo?
6. Condición de IVA de Chascomús, autorización de clase A y tipo habitual.
7. ¿Los precios cargados incluyen IVA?

## 10. Bloqueantes

| # | Bloqueante | Quién |
|---|---|---|
| B1 | Confirmar con TusFacturasAPP si un espacio admite varios CUIT y el alcance de las credenciales. | Proveedor |
| B2 | Entorno de pruebas: cuenta API DEV propia, si devuelve CAE, si admite CUIT de prueba. | Proveedor |
| B3 | Envíos duplicados en modo instantáneo y **criterio concluyente de no emisión**; restricción por IP. | Proveedor |
| B4 | Confirmaciones 5–11 del §2 (campos del pedido). | Proveedor |
| B5 | Datos fiscales de Chascomús: CUIT, condición de IVA, autorización A, punto de venta web service, certificado, rubro. | Comercio |
| B6 | Alícuota y unidad por producto; si los precios incluyen IVA; tope de consumidor final. | Comercio |
| B7 | Decisiones del §9. | Producto / comercio |
| B8 | Para **publicar**: PUB-1B integrado (la rama parte de él); D1/D2 pendientes. No bloquea el desarrollo local. | Equipo |

## 11. Primer bloque (F1): base fiscal sin emisión

Contenido:
1. App `fiscal` con `FiscalSettings`, `FiscalPointOfSale`, `ProductFiscalData`,
   `ElectronicVoucher` y `ElectronicVoucherAttempt`. Migraciones nuevas; ninguna tabla existente
   cambia.
2. Credenciales cifradas con `FISCAL_PROVIDER_ENCRYPTION_KEY`. Sin clave (o con una inválida) se
   rechaza guardar y usar credenciales; el resto de Mi Rubro, incluida la lectura de la
   configuración fiscal, sigue funcionando.
3. Permiso nuevo `manage_fiscal_settings` (solo dueño y administrador) para configuración,
   credenciales y datos fiscales de productos; `issue_invoices` para preparar; entitlement
   `gestion.invoices`.
4. Preparación del comprobante (`prepare_invoice`): matriz del §6, cálculos del §7, copia de los
   datos usados y borrador `draft` con `external_reference` propia. No modifica la venta.
5. `GET /api/v1/fiscal/readiness/`: estado de preparación del negocio, incluidas las
   confirmaciones pendientes del proveedor.
6. Cliente `TusFacturasClient` con transporte inyectable que **solo** implementa `numeracion`. No
   existe código que llame a `facturacion/nuevo` ni variable que lo habilite. La prueba de
   conexión se ejecuta solo con transporte simulado en los tests.

Criterios de aceptación:
- **Aislamiento.** Un usuario del negocio A no puede leer, cargar ni usar configuración,
  credenciales ni comprobantes del negocio B. Las credenciales no aparecen en respuestas, logs ni
  intentos.
- **Cifrado.** Sin clave: guardar y leer credenciales fallan con error explícito; la vista de
  preparación y el resto de la API responden. Con clave: la base guarda texto cifrado.
- **Cálculo.** Casos con resultado escrito a mano: cantidades fraccionadas, varias alícuotas,
  exento y no gravado, Factura C, descuento con una alícuota, ejemplos de la página de redondeos.
- **Bloqueos explícitos.** Precios con IVA sin confirmar, producto sin alícuota o unidad, cliente
  sin condición, A sin CUIT válido, autorización A no soportada, descuento con varias alícuotas,
  recargo, diferencia mayor a 0,01, venta inconsistente o cancelada.
- **Venta intacta.** Preparar no cambia la venta, sus ítems ni sus cobros.
- **Sin emisión.** El cliente no tiene operación de emisión y ninguna ruta la expone.
- **Sin red.** `numeracion` solo con transporte simulado (éxito, `error = "S"`, timeout).
- **Compatibilidad.** Migraciones aditivas; `makemigrations --check` limpio; suites de ventas y
  permisos en verde.

Siguientes bloques (no incluidos): F2 (§13), **pendiente de las respuestas del proveedor**; F3,
PDF y nota de crédito; F4, POS.

## 12. Resultado de F1 (2026-12-05)

Commits locales en `feat/fiscal-tusfacturas`, sin push:
- `e19759d` diseño revisado (este documento);
- `d2ac480` modelos, cifrado de credenciales y permiso `manage_fiscal_settings`;
- `d29b892` preparación del comprobante (matriz y cálculo);
- `84b305b` estado de preparación, configuración y cliente de numeración.

API (`/api/v1/fiscal/`): `readiness/`, `settings/`, `points-of-sale/`,
`points-of-sale/<id>/credentials/` (solo escritura), `products/<id>/`,
`sales/<id>/prepare-invoice/` y `sales/<id>/vouchers/`. No hay ruta de emisión ni de conexión con
el proveedor.

Verificación (PostgreSQL 16 descartable en red `--internal`, sin credenciales reales ni salida a
internet): `apps.fiscal` 63 tests OK al cierre de F1 (2026-12-06); `makemigrations --check` sin cambios; `check` sin errores y
`fiscal.E001` con clave inválida. Suites vecinas (permisos, POS, pedidos, facturas internas,
catálogo): 131 tests con 12 fallas **idénticas en la base `4aab76b`** (PDF de facturas internas,
login POS, `test_no_new_role` de leads), no introducidas por F1.

Límites de F1:
- No emite, no concilia y no consulta al proveedor fuera de los tests.
- No hay pantallas web; solo API.
- La anulación de ventas todavía no mira los comprobantes: es alcance **obligatorio de F2**
  (§13.1), no de F3.
- Una venta modificada después de preparar deja el borrador desactualizado; la comprobación del
  §13.2 lo detecta antes de enviar.
- `comprobante.vencimiento` es provisorio (§7.1); `cae_due_date` queda vacío.
- Las confirmaciones pendientes del §2 siguen bloqueando la emisión.

## 13. F2: alcance obligatorio y condiciones de inicio

**Estado: pendiente de las respuestas generales del proveedor** (P01–P05 y P08, ver
`PREGUNTAS_PROVEEDOR_TUSFACTURAS.md`). No se empieza a implementar la emisión sin ellas. F1 sigue
cerrado: `send_blockers` siempre incluye `emission_not_implemented`.

### 13.1 Protecciones obligatorias (todas en F2, no diferibles)

1. **Exclusión por punto de venta.** Un solo comprobante en `sending`, `uncertain` o `review` por
   punto de venta (índice único de F1). El paso a `sending` se hace en una transacción corta y
   confirmada antes de llamar al proveedor; un conflicto del índice se informa como «punto de
   venta ocupado», nunca se reintenta solo.
2. **Una sola factura por venta.** Índice único de F1 (una factura `draft`, `sending`,
   `uncertain`, `review` o `issued` por venta) más la comprobación del §13.2 bajo bloqueo de la
   venta. Solo una factura `not_issued` (confirmado) o una `rejected` con confirmación de no
   emisión o resolución manual registrada (P17, decisión interna) libera la venta.
3. **Anulación de ventas.** `SaleCancelSerializer.save` (única ruta que pasa una venta a
   `cancelled`) bloquea la anulación, dentro del mismo `select_for_update` de la venta, si existe
   un comprobante `sending`, `uncertain`, `review` o `issued`. Un borrador `draft` no la impide:
   pasa a `discarded` en la misma transacción. Con factura emitida, la anulación queda bloqueada
   hasta que exista la nota de crédito total (F3); F2 no ofrece otro camino.
4. **Cambios de la venta.** `orders/serializers.py::_update_existing_sale` puede cambiar descuento
   y total de una venta existente: debe bloquearse con las mismas condiciones que la anulación, y
   descartar un borrador si lo modifica.

Criterios de aceptación de estas protecciones (tests obligatorios de F2): dos procesos que pasan a
`sending` por el mismo punto de venta (uno falla por el índice); segunda factura para la misma
venta rechazada en base y en servicio; anulación y actualización de venta rechazadas con
comprobante en cada uno de los cuatro estados; anulación con borrador lo descarta.

### 13.2 Comprobación del borrador antes de enviar

Se ejecuta en la transacción que pasa el borrador a `sending`, con la venta y el punto de venta
bloqueados. Si **cualquier** punto falla, no se envía: el borrador pasa a `discarded` con el motivo
y hay que preparar uno nuevo (con otra `external_reference`). El borrador nunca se edita.

1. **Borrador vigente.** Estado `draft`, del mismo negocio, y es el borrador más reciente de la
   venta.
2. **Venta vigente.** Existe, es del negocio, está `completed` y no hay otro comprobante activo
   para ella.
3. **Importes sin cambios.** La huella recalculada desde la base (estado, cliente, subtotal,
   descuento, total y cada ítem con producto, cantidad, precio e importe) es igual a
   `sale_fingerprint`.
4. **Datos fiscales sin cambios.** Se vuelve a ejecutar la preparación **sin guardar** con la misma
   condición de pago y punto de venta, y el resultado debe ser idéntico a la copia guardada:
   - emisor (CUIT, condición, autorización A, rubro, grupo contable) y CUIT de la configuración;
   - receptor (condición, documento, nombre, domicilio, provincia);
   - alícuota y unidad de cada ítem; «precios con IVA»;
   - tipo de comprobante, precios unitarios, totales por alícuota y total;
   - pedido completo, salvo `fecha` y `vencimiento` (ver 5).
   Cualquier bloqueo nuevo de la preparación también descarta el borrador.
5. **Fecha.** La fecha del borrador debe ser la del día del envío; si cambió el día, se prepara de
   nuevo (no se corrige la fecha sobre el borrador).
6. **Configuración operativa.** Integración habilitada, punto de venta activo con el mismo número,
   credenciales descifrables con la clave actual y ningún otro comprobante pendiente en el punto
   de venta.
7. **Puerta de envío.** `send_blockers` del borrador sin bloqueos: preguntas generales
   respondidas, preguntas de las operaciones que **ese** borrador incluye respondidas (las de
   operaciones ajenas no cuentan) y vencimiento de pago no provisorio.

### 13.3 Qué falta para habilitar F2

- Respuestas generales P01–P05 y P08 (referencia en emisión instantánea, duplicados y no
  emisión, API DEV, alcance de credenciales, datos de la consulta, período facturado).
- Para cada operación que se quiera habilitar, solo las preguntas de esa operación. Ejemplo:
  Factura B a cliente identificado, de contado, sin descuento y con precios de dos decimales no
  requiere ninguna pregunta por operación.
- Las decisiones internas (P14, P16, P17, P19, P20) no esperan respuesta.
- Cuenta de pruebas propia (B2) y datos fiscales del comercio (B5, B6).
- Decisiones §9.1 y §9.2.
