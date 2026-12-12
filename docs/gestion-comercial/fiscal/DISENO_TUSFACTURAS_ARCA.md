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
- Revisión 3 (2026-12-11, F2 incremento 2): se elimina toda regla de reenvío (un resultado
  incierto va a revisión manual); aislamiento por coincidencia estricta y no por credenciales;
  lista de IP permitidas; modo asíncrono como decisión de diseño; resultado DEV simulado y sin
  validez fiscal.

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
| Webhooks | Por punto de venta; cabecera `TF-WebhookToken` (token fijo, sin firma HMAC); eventos `encolado`, `emitido`, `error`, `eliminado`, `cambio_fecha`; reintentos a los 5 min, 30 min, 3 h, 6 h y 12 h; hay que responder 200 (20 s la primera vez, 5 s después), la URL no debe redirigir y se ignora tras 24 h de fallas. También se envían para ventas **instantáneas** que llevan `external_reference`, una vez emitido el comprobante. | `webhooks-notificaciones` |
| IP permitidas | Lista de IP por espacio de trabajo («Configurar éste espacio de trabajo» > «Configuraciones API») y por punto de venta (editar el punto de venta, sección API). IPv4/IPv6 fija o comodín `*`. Desde otra IP el proveedor rechaza con «La apikey y el apitoken enviando no concuerdan con la IP…». | centro de ayuda, artículos 11647900 y 10512613 |
| ARCA | Certificado de enlace para el CUIT de la sesión; punto de venta habilitado para web service (RECE); «Recuperar numeración desde ARCA» una vez; error conocido «El comprobante existe en ARCA pero no en TusFacturasAPP» tras caídas de ARCA. | `mi-cuenta/solicitar-certificado-de-enlace-con-afip`, `errores-comunes-de-arca-en-tusfacturasapp` |
| Plan API DEV | Existe; una cuenta enlazada con ARCA ya no puede usarlo (sugieren otra cuenta). | `como-paso-a-produccion` |
| Tope consumidor final | `/facturacion/topecf` devuelve el monto. | `…consulta-de-tope-para-ventas-a-consumidor-final` |
| Payload de emisión | `cliente` (`documento_tipo`, `documento_nro`, `razon_social`, `domicilio`, `provincia` codificada, `condicion_iva`, `condicion_pago`, `envia_por_mail`), `comprobante` (`fecha`, `tipo`, `operacion`, `punto_venta`, `moneda`, `cotizacion`, `vencimiento`, `rubro`, `rubro_grupo_contable`, `detalle`, `bonificacion`, `total`). Ítem: `cantidad` (2 decimales), `producto` (`descripcion` 4–255, `codigo`, `lista_precios`, `unidad_bulto`, `precio_unitario_sin_iva`, `alicuota`, `unidad_medida`), `afecta_stock`. Tablas de provincias (1 CABA, 2 Buenos Aires… 24 Tucumán) y de unidades (1 kg, 2 m, 5 l, 7 unidades…). Máximo 130 ítems. | `referencia-api-afip-arca`, `parametros/tablas-de-referencia` |
| Leyenda RI → monotributista | El proveedor la imprime automáticamente en sus PDF; indica **no** enviarla. | `referencia-api-afip-arca` |
| Límite | 25 solicitudes cada 10 s; HTTP 429 al excederlo. | `referencia-api-afip-arca` |

**Antecedente confirmado por el proveedor (no documentado públicamente):** dentro de un mismo
espacio de TusFacturasAPP se comparten clientes y productos. El diseño lo toma como dato (§3).

**Actualización 2026-12-11.** La revisión documental (`PREGUNTAS_PROVEEDOR_TUSFACTURAS.md`,
«Revisión documental») resolvió los puntos 2 (idempotencia: no existe, ahora regla interna), 3
(API DEV), 5, 8 y 12 de la lista siguiente. Se conservan como antecedente.

**No confirmado (al 2026-12-05).** Las preguntas formales, con su impacto, están en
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
- **Las credenciales por punto de venta no son una garantía de separación.** Dentro de un
  espacio compartido, unas credenciales podrían ver o afectar datos de otro punto de venta, y la
  consulta no devuelve el CUIT del emisor. Mi Rubro no da por bueno un resultado por haber usado
  «las credenciales correctas»: exige **coincidencia estricta** de referencia, tipo, punto de
  venta, importe y documento del receptor (§5.3). Cualquier respuesta ambigua o incompleta va a
  revisión manual.
- **IP permitidas.** El proveedor restringe por IP a nivel de espacio y de punto de venta. La IP
  de salida de cada ambiente debe cargarse ahí; Mi Rubro nunca amplía la lista ni usa el comodín
  `*` por su cuenta. Un rechazo por IP se clasifica como tal y no se reintenta.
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
   `queued`, `uncertain` o `review` por punto de venta (ya está en el modelo de F1). Un segundo proceso falla
   al intentar pasar a `sending` aunque el primero haya terminado su transacción.
3. Si el proceso muere durante la llamada, el comprobante queda en `sending`. Pasado el tiempo
   máximo de la llamada se trata como `uncertain`; **nunca** se libera solo.
4. Mientras exista ese comprobante, el punto de venta no admite otro envío, la venta no admite
   otro comprobante y no se puede anular.

### 5.2 Envío y resultado (corregido 2026-12-11)

**Corrección.** La versión del 2026-12-05 enviaba por el modo instantáneo y condicionaba la
conciliación a P01. Evidencia: en el modo asíncrono (`nuevo_encola`) `external_reference` es
obligatorio y la consulta `EXT_REF` devuelve los comprobantes emitidos **o en cola** con esa
referencia (fuentes en la revisión documental, P01).

**Modo asíncrono: decisión de diseño, no imposición.** El modo instantáneo también acepta
`external_reference` y dispara webhooks cuando la lleva, pero solo una vez emitido el
comprobante: un pedido instantáneo perdido no deja rastro en cola. Se elige el asíncrono porque
(1) exige la referencia, (2) `EXT_REF` encuentra el comprobante también mientras está en cola y
(3) los errores de validación vuelven en la misma respuesta y no se encolan. Costo aceptado: el
punto de venta necesita URL de webhook y el resultado final llega después.

- Envío por `POST /facturacion/nuevo_encola` con `numero = 0` y la `external_reference` del
  comprobante (`MR-<uuid>`, creada al preparar y **estable**: nunca se regenera para el mismo
  comprobante). El punto de venta debe tener URL de webhook
  configurada (requisito del proveedor) y consume un comprobante del cupo por llamada.
- `error = "N"`: **`queued`** (aceptado en cola). **No** es emisión; el punto de venta sigue
  ocupado hasta conciliar.
- `error = "S"` sin `mantenimiento`: `rejected` (los errores de validación no entran a la cola).
  La regla P17 se mantiene: corregir implica **otro** comprobante con otra referencia.
- Timeout, error de red, HTTP distinto de 200, mantenimiento o respuesta ilegible: **`uncertain`**,
  sin reintento automático.
- La idempotencia es **local** y no depende del proveedor (que no valida la unicidad de la
  referencia): índices únicos parciales por punto de venta y por venta, el paso a `sending`
  confirmado antes de llamar, y **ningún reenvío** del mismo comprobante. El estado vive en
  PostgreSQL; Redis o una cola no guardan trabajo pendiente.

### 5.3 Conciliación (corregido 2026-12-11)

- Se consulta `consulta_avanzada` con `EXT_REF` (credenciales del punto de venta del mismo
  negocio y el **mismo ambiente** del envío). Esta consulta no consume cupo.
- **Corrección.** La versión anterior exigía «CAE presente» y «CUIT del emisor» en la
  coincidencia. Evidencia: en API DEV la respuesta trae CAE vacío (`como-empiezo`), y `cae` y
  `vencimiento_cae` solo existen con el CUIT enlazado a ARCA; la consulta no devuelve el CUIT del
  emisor (`…consulta-de-comprobantes`, P05). Nueva condición para `issued`, con coincidencia
  **única**:
  - `status = EMITIDO`;
  - **coincidencia estricta**: exactamente un resultado, con `external_reference`, `tipo`,
    `punto_venta`, `total` (tolerancia 0,01) y `documento_tipo` + `documento_nro` del receptor
    iguales a los enviados. Si falta cualquiera de esos campos, el caso no coincide;
  - en producción, además, CAE presente (se guarda sin el espacio final) → `fiscal_validity =
    valid`;
  - en DEV, CAE vacío → `issued` con `fiscal_validity = simulated` («Simulado (API DEV): sin
    validez fiscal»). Un CAE **no vacío** en DEV pasa a `review`: sugiere credenciales que no son
    de API DEV.
  - Las credenciales usadas no prueban el emisor (§3); por eso se exige la coincidencia completa.
- `status` en cola: sigue `queued`. `status` con error, desconocido, más de una coincidencia,
  campos faltantes o cualquier diferencia: **`review`**. No se envía nada.
- Sin coincidencias: un comprobante `uncertain` pasa a **`review`**; uno `queued` sigue `queued`.
- **No hay reenvío** (P02, decisión interna). El proveedor no documenta ninguna garantía de que
  un pedido no se procesó, así que ninguna cantidad de consultas vacías ni el paso del tiempo
  prueban la no emisión, y **una autorización humana tampoco convierte una ausencia en prueba**.
  Un resultado incierto queda en revisión manual; la persona resuelve con el panel del proveedor
  y, si corresponde emitir, lo hace con un comprobante nuevo después de cerrar el anterior.
- Un comprobante en `sending` más viejo que el tiempo máximo de la llamada pasa a `uncertain`
  (proceso caído); nunca se libera solo.
- Webhooks: aviso para conciliar, nunca prueba (token fijo, sin firma). Se guardan y no cambian
  el estado de ningún comprobante (§15).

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

- ~~Respuestas generales P01–P05 y P08~~: resueltas por documentación el 2026-12-11 (P02 como
  decisión interna). Ver `PREGUNTAS_PROVEEDOR_TUSFACTURAS.md`, «Revisión documental».
- Para cada operación que se quiera habilitar, solo las preguntas de esa operación. Ejemplo:
  Factura B a cliente identificado, de contado, sin descuento y con precios de dos decimales no
  requiere ninguna pregunta por operación.
- Las decisiones internas (P14, P16, P17, P19, P20) no esperan respuesta.
- Cuenta de pruebas propia (B2) y datos fiscales del comercio (B5, B6).
- Decisiones §9.1 y §9.2.

## 14. F2, incremento 1 (2026-12-11): envío persistente y conciliación, sin emisión real

Implementado en `apps/fiscal/emission.py` (migración `fiscal.0002`), con pruebas sin red en
`tests/test_emission.py`:

- **Solicitud persistente:** el propio `ElectronicVoucher`; se agrega el estado `queued` (ocupa el
  punto de venta y la venta) y los datos del envío: `dispatch_environment`, `dispatch_count`,
  `last_dispatch_at` (los campos de reenvío se quitaron en el incremento 2).
- **Referencia estable:** `MR-<uuid>` creada al preparar; nunca se regenera.
- **Envío en tres fases:** (1) transacción que valida y confirma `sending`; (2) una sola llamada,
  sin reintentos, con un `sender` inyectado; (3) transacción que registra el intento y fija el
  estado solo si nadie lo cambió. Resultado: `queued`, `rejected`, `uncertain` o `review` (§5.2).
- **Intentos saneados:** `ElectronicVoucherAttempt` con operación `encolar` o `conciliar`, ambiente,
  HTTP, duración, pedido sin credenciales y respuesta sin valores de credenciales.
- **Resultado desconocido:** `uncertain`; `expire_stale_sending` pasa a `uncertain` un `sending`
  abandonado. Conciliación por `EXT_REF` (§5.3). La regla de reenvío de este incremento
  (`authorize_resend`) **se eliminó** en el incremento 2.
- **Aislamiento:** todo se resuelve con el negocio del comprobante; la conciliación exige el
  mismo ambiente del envío; producción no está en `ENABLED_ENVIRONMENTS`.
- **Sigue cerrado:** `send_blockers` incluye siempre `emission_not_implemented`; no existe ningún
  `sender` real ni ruta `/facturacion/nuevo*` en el código (hay una prueba que lo verifica).

Pendiente de este diseño, fuera del incremento: §13.1.3–4 (bloquear anulación y cambios de venta
con comprobante pendiente), §13.2.3–5 (huella, repetición de la preparación y fecha del día al
enviar), webhook como aviso, y la regla P17 sobre `rejected` en la preparación.

## 15. F2, incremento 2 (2026-12-11): comprobación previa, protección de ventas y envío DEV único

Sigue sin emisión. Implementado (migración `fiscal.0002`, regenerada; nunca aplicada fuera de la
base de pruebas descartable):

- **Comprobación previa (§13.2)** en `presend.py`, dentro de la fase 1 del envío y con la venta y
  el punto de venta bloqueados: borrador vigente; venta completada y sin otro comprobante en
  curso; huella de la venta; repetición de la preparación sin guardar (emisor, receptor, punto de
  venta, ítems, condición de pago, regla de vencimiento, cálculo, tipo y payload salvo fechas);
  fecha del día; configuración habilitada, punto de venta activo y con el mismo número,
  credenciales disponibles, punto de venta libre. Si cambió la venta, los datos fiscales o el día,
  el borrador pasa a `discarded` (no se edita) y hay que preparar otro.
- **Protección de ventas (§13.1.3 y §13.1.4)** en `sale_guard.py`: con la venta bloqueada, un
  comprobante `sending`, `queued`, `uncertain`, `review` o `issued` impide anularla
  (`SaleCancelSerializer`) o cambiar su descuento o total (`orders` → `_update_existing_sale`,
  que ahora bloquea la fila de la venta). Un borrador no la impide: se descarta en la misma
  transacción.
- **Sin reenvío:** `uncertain` sin coincidencias → `review` (§5.3). No existe operación de reenvío.
- **Vencimiento de contado en DEV (solo prueba):** con `DEBUG`,
  `FISCAL_DEV_CASH_SAME_DAY_DUE_DATE=true`, ambiente DEV y condición de pago de 0 días, el
  vencimiento es la fecha de emisión y la regla queda guardada como `dev_test_cash_same_day`. La
  comprobación previa la rechaza fuera de DEV. **No es la regla de producción**, que sigue
  pendiente (§7.1).
- **Transporte DEV y autorización única:** `dev_emission.py` es el único módulo con la ruta
  `nuevo_encola` (hay una prueba que lo verifica). Su `sender` exige `DEBUG`,
  `FISCAL_DEV_EMISSION_ENABLED=true` y ambiente DEV del negocio. El envío además exige una
  `DevEmissionAuthorization`: un registro por comprobante, ambiente `dev` (restricción de base),
  confirmaciones del operador de «plan API DEV activo» y «sin enlace ARCA» (restricción de base),
  usuario, vencimiento de 2 h, y el SHA-256 del pedido exacto revisado más referencia, importe,
  tipo y punto de venta. Se consume (`consumed_at`) en la misma transacción que pasa a `sending`;
  sin ella `emission_not_implemented` sigue bloqueando. No hay reintentos.
- **DEBUG no prueba API DEV.** Ninguna llamada distingue credenciales DEV de producción. Las
  salvaguardas son la confirmación registrada del operador y el canario de la conciliación (CAE no
  vacío en DEV → `review`). Todo comprobante DEV queda `fiscal_validity = simulated`.
- **Webhook de desarrollo:** `POST /api/v1/fiscal/dev/webhooks/tusfacturas/`, registrado solo con
  `DEBUG`; responde 404 si no hay `TUSFACTURAS_DEV_WEBHOOK_TOKEN` en el archivo privado. Compara
  `TF-WebhookToken` en tiempo constante (401 sin guardar si no coincide), limita el cuerpo a 64 KB,
  guarda en `FiscalWebhookEvent` dentro de una transacción **antes** de responder 200 (500 si no
  pudo, para que el proveedor reintente), deduplica por `hook_id` o por hash del cuerpo
  (`deliveries` cuenta las repeticiones), quita el token si aparece en el cuerpo y vincula el
  comprobante por referencia sin cambiar su estado.

## 16. Hito API DEV cerrado (2026-12-11) y propuesta del incremento 3

### 16.1 Hito cerrado

- Emisión simulada de punta a punta en API DEV: preparación → revisión → autorización única →
  `nuevo_encola` → webhooks `encolado`/`emitido` → conciliación `EXT_REF` → `issued` con
  `fiscal_validity = simulated`. Detalle en `DIAGNOSTICO_ENVIO_DEV_2026-12-11.md`; reproducción en
  `PRUEBA_EMISION_DEV.md`.
- Hubo un primer envío rechazado (`TFC-8002`, `TFC-6001`), que se conserva. Su causa individual no
  quedó aislada.
- Configuración real del PDV DEV: «Productos y servicios». `FiscalPointOfSale.billing_scope`
  decide si va el período facturado:
  - con «Productos» se omite;
  - en otro caso, la única regla implementada es de **prueba DEV** (período = fecha de emisión,
    `FISCAL_DEV_BILLING_PERIOD_ISSUE_DATE`);
  - sin esa regla, la preparación se bloquea (`billing_period_undefined`). Falta la regla real
    para servicios (decisión de negocio, §9).

### 16.2 Incremento 3: operar la emisión DEV desde Mi Rubro

Objetivo: que un usuario con permiso prepare, revise, pida la emisión DEV y siga su estado desde
la venta, sin scripts. **Sigue DEV únicamente**:
- emisión apagada por defecto (`FISCAL_DEV_EMISSION_ENABLED`);
- producción fuera de `ENABLED_ENVIRONMENTS`;
- ARCA sin enlazar.

Se reutilizan sin cambios de contrato:
- `prepare_invoice` y el índice de una factura activa por venta;
- `presend_issues` (§13.2);
- `dispatch` en tres fases y la exclusión por PDV (§5.1);
- `DevEmissionAuthorization` (hash, cuatro confirmaciones, un solo uso);
- `reconcile` con coincidencia estricta;
- `sale_guard`;
- el receptor de webhooks;
- los intentos saneados.

**API** (bajo `/api/v1/fiscal/`, negocio activo y permisos existentes):

| Método y ruta | Permiso | Qué hace |
|---|---|---|
| `POST sales/<id>/prepare-invoice/` (existe) | `issue_invoices` | Prepara el borrador. La respuesta agrega el paquete de revisión: pedido sin credenciales, cálculo, reglas, `pedido_sha256`, comprobación previa y puerta. |
| `GET vouchers/<id>/` | `view_invoices` | Detalle y **historial**: estados, intentos saneados (operación, HTTP, duración, resultado funcional, errores del proveedor), webhooks (evento, intento, entregas), borrador reemplazado o descartado y su motivo, autorización (sin credenciales). |
| `POST vouchers/<id>/dev-authorization/` | nuevo `emit_dev_invoices` (dueño/admin) | Cuerpo: `pedido_sha256` + las cuatro confirmaciones. Rechaza si el hash no coincide, falta una confirmación, el ambiente no es DEV o falla la comprobación previa. |
| `POST vouchers/<id>/dev-dispatch/` | `emit_dev_invoices` | Cuerpo: `authorization_id` + `Idempotency-Key`. Llama a `dispatch` con el sender DEV (una llamada, 30 s) y devuelve el estado. Repetir la solicitud nunca hace un segundo envío. |
| `POST vouchers/<id>/reconcile/` | `issue_invoices` | Una consulta `EXT_REF` (no consume cupo). Límite: una por minuto por comprobante. |

**Conciliación automática acotada:**
- un comando `fiscal_reconcile_pending` (cron o manual) concilia `queued`/`uncertain`/`review`
  del ambiente DEV, con espera creciente, a lo sumo N veces y luego solo a mano;
- un webhook `emitido`/`error` marca el comprobante para conciliar pronto;
- el webhook **nunca** cambia el estado.

**Pantalla (detalle de venta):**
- tarjeta «Factura electrónica» con estado y la marca **«Simulado (API DEV): sin validez
  fiscal»**;
- botones según el estado: preparar → revisar paquete → autorizar (cuatro casillas) → emitir;
- historial;
- en `uncertain`/`review`: aviso de revisión manual, sin botón de reenvío.

**Verificación, toda con pruebas locales y sin emisiones al proveedor:**

| Caso | Cómo se provoca | Esperado |
|---|---|---|
| Duplicado: doble clic o reintento HTTP | Dos `dev-dispatch` con la misma autorización (secuencial y en hilos con conexiones propias) | Una sola llamada al sender; la segunda recibe `voucher_not_sendable` o `authorization_consumed` |
| Duplicado entre comprobantes | Dos borradores del mismo PDV en paralelo | Uno pasa; el otro `point_of_sale_busy`, sin llamada |
| Error funcional con HTTP 200 | Sender falso `200` + `error: "S"` con `TFC-*` | `rejected`, errores guardados, sin reintento |
| Mantenimiento | `200` + `error: "S"` + `mantenimiento` | `uncertain` → revisión, sin reenvío |
| Timeout o red | El sender lanza `TransportTimeout`/`TransportError` | `uncertain`; conciliar sin resultados → `review`; nunca reenvía |
| Respuesta ambigua | `error: "N"` sin eco de la referencia | `review` |
| Webhooks duplicados | Mismo `hook_id` repetido | Un evento con `deliveries` > 1, 200 |
| Webhooks fuera de orden | `emitido` antes que `encolado` | Se guardan ambos; el estado no cambia; la conciliación decide (`WebhookOrderTests`) |
| CAE en DEV | Conciliación con CAE no vacío | `review` (posible credencial no DEV) |
| Cambio de venta o configuración | Editar venta, alícuota o `billing_scope` tras preparar | Borrador descartado con motivo; hay que preparar otro |

Además, un **proveedor falso local** (servidor HTTP en `127.0.0.1` con escenarios: ok, error `S`,
demora mayor que el timeout, 5xx, respuesta ilegible) prueba de punta a punta la API y el
`http_transport` real sin salir a internet. Las pruebas existentes ya cubren la mayoría a nivel de
servicio. El incremento las repite a nivel de API.

**Fuera de alcance:**
- producción y ARCA;
- regla real del período facturado y del vencimiento de pago (§7.1, §9);
- notas de crédito (F3);
- PDF.
