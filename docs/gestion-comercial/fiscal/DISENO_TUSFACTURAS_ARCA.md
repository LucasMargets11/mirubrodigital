# Facturación electrónica: Mi Rubro → TusFacturasAPP → ARCA (diseño, bloque 0)

- Fecha: 2026-12-05. Comercio objetivo: Pinturería Chascomús (Gestión Comercial).
- Rama: `feat/fiscal-tusfacturas`, creada desde `pub/chascomus-gestion` `4aab76b` (base con el
  circuito vigente de Gestión: ingreso por línea de cobro, CAJA-1, stock por ubicación).
  Relevamiento de código hecho sobre ese commit.
- Alcance: relevamiento y diseño. **No se emitió ningún comprobante**, no se usaron credenciales
  y no hay código nuevo en esta rama.

## 1. Qué existe hoy en el código

| Pieza | Estado | ¿Sirve? |
|---|---|---|
| `invoices.Invoice` | Comprobante **interno, no fiscal**: numeración propia (`InvoiceSeries`, letra «X»), `OneToOne` con `Sale`, estados `issued`/`voided`, PDF propio (`invoices/pdf.py`). Solo ventas `completed`. | No como registro fiscal: la relación 1:1 impide factura + nota de crédito, y la numeración la asigna ARCA, no nosotros. Se conserva para quien no factura electrónicamente. |
| `invoices.DocumentSeries` | Series con letra, punto de venta y tipos (factura, NC, ND, remito). Numerador local con `select_for_update`. | Solo como referencia visual; **no** debe numerar comprobantes fiscales. |
| `business.BusinessBillingProfile` | Razón social, CUIT, condición de IVA (RI, monotributo, exento…), IIBB, inicio de actividades, domicilio fiscal en texto libre. | Sí: datos del emisor. Falta provincia codificada y validación de CUIT. |
| `customers.Customer` | `doc_type` (dni, cuit, passport, other), `doc_number`, `tax_condition` (consumer, registered, monotax, exempt, other), dirección y provincia en texto libre. | Sí, con mapeo y validaciones (ver §6). |
| `catalog.Product` | `price` y `cost`; **sin alícuota de IVA** ni indicador de precio con o sin IVA. | Falta el dato fiscal. |
| `sales.Sale` / `SaleItem` | Estados `completed`/`cancelled`; `discount` global; ítems con `quantity` (2 decimales), `unit_price`, `line_total` y nombre de producto copiado. Sin datos fiscales. | Sí: origen de los ítems. |
| Cobros (`cash.Payment`) y Tesorería | Líneas de pago por medio; `sale_treasury_status` calcula `pending_collection` (saldo por cobrar). | Sí: el estado de cobro ya está separado y se mantiene así. |
| Anulación (`SaleCancelSerializer`) | Revierte stock y pasa la venta a `cancelled`; **no mira comprobantes**. | Hay que bloquearla o condicionarla si hay factura electrónica (§7). |
| `tax_backup` | Respaldo de comprobantes de **compras/gastos** (`FiscalDocument`). | No es emisión. Ojo: el nombre `FiscalDocument` ya está usado. |
| Cifrado (`merchant_payments.fields.EncryptedTextField`, `crypto.py`; también `leads/crypto.py`) | Fernet con clave dedicada por propósito, con *checks*. | Sí: patrón para las credenciales del proveedor, con clave propia. |
| Ciclo de vida y outbox (`billing.WebhookDelivery`, `leads.IntegrationOutbox`) | Reintentos con lease, `SKIP LOCKED`, estados finales. | Patrón reutilizable para la conciliación de emisiones inciertas. |
| Permisos y plan | `gestion.invoices` (entitlement) e `issue_invoices` / `view_invoices` (RBAC). | Sí: se reutilizan; la emisión electrónica agrega un permiso propio si se decide (§9). |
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

**No confirmado por la documentación** (hay que preguntarle al proveedor):
1. Si una cuenta o espacio admite varios CUIT, y si las credenciales son por punto de venta o por
   espacio. Solo hay indicios: la grilla «CUITs/PDV».
2. Alcance de clientes y productos: el proveedor nos dijo que se comparten dentro de un espacio;
   la documentación no lo dice.
3. Idempotencia: no existe. Tampoco está documentado qué pasa con dos envíos iguales en modo
   instantáneo.
4. Entorno de pruebas: el plan API DEV existe, pero no hay URL de prueba, modo *testing* ni CUIT de
   prueba documentados, y no se sabe si devuelve CAE reales.
5. Límite de solicitudes: un resumen dice 25 cada 10 s, sin verificar. Tampoco hay catálogo
   numérico de errores ni tiempos de espera.
6. Restricción de credenciales por IP: solo hay un título de artículo en el centro de ayuda.
7. El campo `tipo` en `numeracion`: la documentación lo describe como numérico pero el ejemplo usa
   texto.
8. El plazo de las notas de crédito sobre el comprobante asociado: se mencionan 15 días, sin
   confirmar.

## 3. Aislamiento por negocio

- **Un negocio = un CUIT = un espacio de TusFacturasAPP propio.** No se comparte un espacio entre
  negocios: allí se comparten clientes y productos, y un `cliente.codigo` o un producto de un
  negocio podría actualizar los de otro. Mientras el proveedor no confirme lo contrario, el alta
  exige un espacio dedicado por negocio.
- Las credenciales se guardan **por negocio y por punto de venta** (`FiscalPointOfSale`), cifradas
  con una clave propia (`FISCAL_PROVIDER_ENCRYPTION_KEY`). Nunca vuelven por la API ni van a logs.
- Cada operación resuelve las credenciales desde `sale.business`, nunca desde un parámetro del
  cliente. El permiso se verifica con el negocio activo (`HasBusinessMembership`).
- En los envíos van `afecta_stock = "N"` y `actualiza_precio = "N"`, para que el proveedor no
  altere su catálogo. Mi Rubro sigue siendo la fuente de stock y precios.
- Las consultas de conciliación usan las mismas credenciales del punto de venta del comprobante:
  la consulta avanzada solo ve ese punto de venta.

## 4. Vínculo venta ↔ comprobantes y estados separados

Nueva app `fiscal`; el nombre evita choques con `tax_backup.FiscalDocument`.

- `FiscalProviderAccount`: negocio (1:1), proveedor (`tusfacturas`), entorno (`dev`/`prod`),
  CUIT del emisor copiado, estado de habilitación.
- `FiscalPointOfSale`: cuenta, número de punto de venta, credenciales cifradas, token del webhook
  cifrado, activo.
- `ElectronicVoucher`: negocio, `sale` (FK, **no** 1:1), punto de venta, `kind`
  (`invoice`/`credit_note`), tipo (`FACTURA B`…), `associated_voucher` (para la nota de crédito),
  `external_reference` (único en nuestra base), `status`, número, CAE, vencimiento del CAE, QR,
  totales enviados (neto, IVA por alícuota, total), copia del receptor y de los ítems enviados,
  PDF guardado por nosotros, intentos y última conciliación.
- `ElectronicVoucherAttempt`: cada envío y cada consulta, con request saneado (sin credenciales),
  respuesta, código HTTP, duración y resultado. Solo se agrega, nunca se edita.

Tres estados independientes:

| Eje | Fuente | Valores |
|---|---|---|
| Venta | `Sale.status` | `completed`, `cancelled` |
| Cobro | `sale_treasury_status` / `pending_collection` | sin cobrar, parcial, cobrada (ya existe) |
| Facturación | derivado de `ElectronicVoucher` | `not_invoiced`, `in_progress`, `uncertain`, `invoiced`, `partially_credited`, `credited`, `rejected` |

Estados del comprobante: `draft` (validado, sin enviar) → `sending` → `issued` | `rejected` |
`uncertain`. Desde `uncertain`, la conciliación lleva a `issued` o a `not_issued`; solo
`not_issued` habilita un nuevo envío. No se borra ningún comprobante.

## 5. Respuestas perdidas y reintentos

El proveedor **no tiene idempotencia**: `external_reference` no se valida como único. Reglas:

1. **Un envío a la vez por punto de venta.** Se bloquea la fila `FiscalPointOfSale`
   (`select_for_update`), como pide la documentación.
2. **Antes de enviar** se consulta `/facturacion/numeracion` y se guarda el último número N0. Se
   crea el comprobante en `sending` con un `external_reference` nuevo, en transacción propia y
   confirmada antes de llamar al proveedor.
3. **Envío instantáneo** (`/facturacion/nuevo`) sin `numero`, para que lo asigne el proveedor.
4. Resultados:
   - Respuesta con `error = "N"` y CAE: queda `issued`. Se guarda el PDF.
   - `error = "S"` con rechazo de validación (datos, ARCA rechaza): queda `rejected`, con los
     errores. Se puede corregir y crear **otro** comprobante.
   - Timeout, error de red, 5xx, 429, mantenimiento o respuesta ilegible: queda **`uncertain`**.
     **No se reintenta automáticamente.**
5. **Conciliación de `uncertain`** (tarea periódica y botón «Verificar»):
   - `consulta_avanzada` con `EXT_REF`. Si aparece, se completa como `issued` con sus datos.
   - Si no aparece, se compara `numeracion` con N0. Si sigue en N0 tras al menos dos consultas
     espaciadas, queda `not_issued` y se puede reenviar, con un **nuevo** `external_reference`.
   - Si el número avanzó y no aparece nuestra referencia (emisión desde la web del proveedor,
     otro sistema o el caso «existe en ARCA pero no en TusFacturasAPP»), queda en **revisión
     manual**. Nunca se reenvía.
   - Mientras ARCA o el proveedor no respondan, sigue `uncertain`, con aviso en pantalla.
6. Un comprobante `uncertain` bloquea emitir otro para la misma venta y punto de venta, y también
   anular la venta.
7. El modo asíncrono (`nuevo_encola` con webhook) queda como alternativa. No resuelve la
   idempotencia, agrega un *endpoint* público con token fijo y la documentación exige orden
   secuencial. No va en el primer bloque.

## 6. Datos fiscales faltantes

**Emisor** (`BusinessBillingProfile` más la configuración nueva):
- CUIT validado (dígito verificador) y condición de IVA real. Si es **monotributo**, emite
  Factura C sin IVA discriminado; si es **RI**, emite A o B con alícuotas.
- Domicilio fiscal y provincia con código del proveedor; inicio de actividades; IIBB.
- Punto de venta habilitado para web service en ARCA; certificado de enlace; numeración
  recuperada.
- Rubro y `rubro_grupo_contable` (campos obligatorios del proveedor). Concepto: productos.

**Receptor** (`Customer`):
- Mapeo de `doc_type`: dni → DNI, cuit → CUIT, passport → PASAPORTE, other → OTRO. Agregar CUIL.
- Mapeo de `tax_condition`: consumer → CF, registered → RI, monotax → M, exempt → E. `other` no
  tiene mapeo y se bloquea hasta corregirlo.
- Domicilio y provincia codificada, obligatorios para el proveedor. Email si se envía por correo.
- Consumidor final anónimo: «OTRO» sin número, hasta el tope de `/facturacion/topecf`; por encima
  se exige identificación.
- Reglas de tipo: emisor RI y receptor RI → A; RI con CF, M o E → B; emisor monotributo → C.
  Validación de CUIT del receptor para A.

**Productos y precios:**
- Alícuota de IVA por producto (pinturería: probablemente 21 % en general; confirmar excepciones).
- Definir si `Product.price` es **final con IVA**; lo esperable en mostrador es que sí. Para A y B
  se calcula `precio_unitario_sin_iva = precio / (1 + alícuota)` con 3 decimales; para C, el
  precio final.
- Unidad de medida (código 7 = unidades por defecto; litros = 5, kilogramos = 1, metros = 2). Las
  cantidades fraccionadas ya existen (2 decimales).

**Descuentos y redondeos:**
- `Sale.discount` es global y con IVA. Se convierte a `bonificacion` sin IVA prorrateada por
  alícuota, o se distribuye en `bonificacion_porcentaje` por ítem. Recomendación: prorrateo por
  ítem, que es más fácil de auditar.
- Cálculo local idéntico al del proveedor: subtotal por alícuota, IVA por alícuota sobre el
  subtotal sin redondear, *round half even* a 2 decimales. Antes de enviar, el total calculado
  se compara con `Sale.total`:
  - una diferencia de hasta 0,01 se informa;
  - una mayor bloquea la emisión con el detalle.
- Límite de 130 ítems por comprobante.

## 7. Flujo de pantalla y cuándo se emite

- Detalle de venta (Gestión) y ticket de POS muestran **Venta / Cobro / Factura** como tres
  indicadores separados.
- **Emitir factura**:
  1. Abre un panel de vista previa: tipo, receptor, ítems con neto, IVA y total, y advertencias
     (datos faltantes, diferencias de redondeo).
  2. Al confirmar se envía y la pantalla muestra «Emitiendo…».
  3. Termina en «Emitida», con CAE y PDF; en «Rechazada», con el motivo; o en «Resultado
     incierto — verificando», que no deja reintentar.
- POS: después del cobro, «Facturar» con los mismos pasos. Si el resultado es incierto, la venta
  queda hecha igual y la factura pendiente de verificación.
- **Nota de crédito**: desde una factura emitida; total o parcial por ítems; motivo obligatorio.
- **Anular una venta con factura emitida**: no se permite sin nota de crédito total (y se ofrece
  emitirla). Con comprobante `uncertain`, se bloquea hasta conciliar.
- Configuración (dueño o administrador): datos fiscales del emisor, alícuotas por producto,
  credenciales por punto de venta (solo carga y reemplazo, nunca lectura), prueba de conexión con
  `numeracion` (de solo lectura) y una lista de verificación de lo que falta.

## 8. Decisiones pendientes (del negocio)

1. **¿Emisión automática o manual?** Recomendación: manual con confirmación en el primer tramo.
   Automática al cobrar en POS solo después de un período estable.
2. **Ventas sin cobrar (Gestión):**
   - (a) facturar al vender, el comprobante con condición «Cuenta corriente» o a plazo;
   - (b) facturar recién al cobrar el total;
   - (c) permitir ambas según la venta.

   Afecta D1 y CAJA-1: no se acepta `account` en cobros nuevos, así que la condición de pago del
   comprobante sale de la venta, no de un medio `account`.
3. **Notas de crédito:**
   - ¿parciales por ítem o solo totales?
   - ¿quién las emite?
   - ¿la anulación de venta queda reemplazada por la nota de crédito?
   - ¿qué pasa con el stock en una nota de crédito parcial?
4. ¿Se envía el comprobante por email desde el proveedor (`envia_por_mail`) o desde Mi Rubro?
5. ¿El comprobante interno «X» sigue disponible en paralelo, o se oculta cuando el negocio
   factura electrónicamente?
6. Condición de IVA de Chascomús y tipo de comprobante habitual (B o C).

## 9. Bloqueantes

| # | Bloqueante | Quién |
|---|---|---|
| B1 | Confirmar con TusFacturasAPP: espacio por CUIT, alcance de credenciales (punto de venta o espacio), qué se comparte, si un espacio admite varios CUIT. | Proveedor |
| B2 | Entorno de pruebas: cuenta API DEV propia, si devuelve CAE, límites, tolerancia y si puede usar un CUIT de prueba. | Proveedor |
| B3 | Comportamiento ante envíos duplicados en modo instantáneo, límite de solicitudes y si las credenciales se restringen por IP (la egress de producción es fija). | Proveedor |
| B4 | Datos fiscales de Chascomús: CUIT, condición de IVA, domicilio fiscal, punto de venta web service, certificado, rubro. | Comercio |
| B5 | Alícuotas por producto y confirmación de que los precios cargados incluyen IVA. | Comercio |
| B6 | Decisiones del §8 (emisión, ventas sin cobrar, notas de crédito, anulación). | Producto / comercio |
| B7 | PUB-1B integrado y desplegado (la rama parte de él); D1/D2 pendientes. | Equipo |

## 10. Primer bloque implementable (F1): base fiscal sin emisión

Objetivo: dejar el modelo, el aislamiento y los cálculos listos y probados, sin llamar a la
emisión del proveedor.

Contenido:
1. App `fiscal`: modelos `FiscalProviderAccount`, `FiscalPointOfSale`, `ElectronicVoucher` y
   `ElectronicVoucherAttempt`, con migraciones nuevas y sin tocar tablas existentes.
2. Credenciales cifradas con `FISCAL_PROVIDER_ENCRYPTION_KEY` (patrón de `merchant_payments`),
   *check* de arranque y API de alta y reemplazo de solo escritura.
3. Datos fiscales:
   - `Product.vat_rate` (nullable);
   - parámetro de negocio «precios con IVA» (por defecto, sí);
   - mapeos de cliente (CUIL, códigos de provincia).

   Son migraciones aditivas y no cambian ventas existentes.
4. `build_voucher_payload(sale, kind, options)`: arma el pedido para el proveedor sin credenciales.
   - Elige el tipo A, B o C.
   - Pasa precios a sin IVA y prorratea el descuento.
   - Redondea *round half even* por alícuota y compara contra `Sale.total`.
   - Devuelve la lista de faltantes que bloquean.
5. Cliente HTTP `TusFacturasClient` con transporte inyectable. En F1 solo se habilita
   `numeracion`, de solo lectura, para la prueba de conexión; `nuevo` existe pero queda
   deshabilitado por *flag* (`FISCAL_EMISSION_ENABLED=false`) y sin ruta.
6. Endpoint de solo lectura `GET /api/v1/fiscal/readiness/`: lista de verificación del negocio
   (emisor, punto de venta, credenciales cargadas, productos sin alícuota, clientes con datos
   faltantes).

Criterios de aceptación:
- **Aislamiento.** Un usuario del negocio A no puede leer, cargar ni usar credenciales o
  comprobantes del negocio B (tests con dos negocios). Las credenciales no aparecen en respuestas,
  logs ni `ElectronicVoucherAttempt`.
- **Cifrado.** Sin `FISCAL_PROVIDER_ENCRYPTION_KEY`, el *check* falla y no se puede guardar una
  credencial. Con la clave, el valor en la base no es el texto plano.
- **Cálculo.** Casos fijos con resultado esperado escrito a mano:
  - RI→CF (B, 21 %), RI→RI (A), monotributo (C);
  - descuento global prorrateado y cantidades fraccionadas;
  - ejemplos de *round half even* de la documentación (66,165 → 66,16; 66,115 → 66,12);
  - diferencia contra `Sale.total` mayor a 0,01, que bloquea.
- **Faltantes.** Producto sin alícuota, cliente `tax_condition=other`, A sin CUIT válido o
  emisor sin punto de venta devuelven bloqueos explícitos y no generan pedido.
- **Sin emisión.** No existe ruta HTTP que llame a `facturacion/nuevo`; un test verifica que con
  el *flag* apagado el cliente rechaza `nuevo` sin abrir conexión.
- **Prueba de conexión.** `numeracion` con transporte simulado:
  - éxito: devuelve el último número;
  - `error = "S"` y timeout: se informan como «no verificado».

  Ninguna prueba sale a internet.
- **Compatibilidad.** Las migraciones son aditivas. Las suites de PUB-1B (ventas, POS, Caja,
  Tesorería) siguen en verde y `makemigrations --check` queda limpio.

Siguientes bloques (no incluidos): F2, emisión manual instantánea con estados y conciliación
(§5), contra la cuenta de prueba de B2; F3, PDF guardado, nota de crédito y bloqueo de anulación;
F4, POS y la decisión de emisión automática.
