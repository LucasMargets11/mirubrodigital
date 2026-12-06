# Preguntas a TusFacturasAPP (bloquean F2)

- Fecha: 2026-12-05. Diseño: [`DISENO_TUSFACTURAS_ARCA.md`](DISENO_TUSFACTURAS_ARCA.md).
- Estado de todas: **sin enviar / sin respuesta**. Mientras no haya respuesta escrita, no se
  supone ningún comportamiento y la emisión (F2) no se implementa.
- Al recibir una respuesta: registrar fecha, canal y texto en la columna «Respuesta», y quitar el
  código correspondiente de `PROVIDER_CONFIRMATIONS_PENDING` (`apps/fiscal/constants.py`) en un
  commit propio.
- Ya confirmado por el proveedor (no se repregunta): dentro de un espacio se comparten clientes y
  productos.

## Imprescindibles para empezar F2

| # | Código | Pregunta | Por qué importa | Respuesta |
|---|---|---|---|---|
| P01 | `instant_external_reference` | En la emisión **instantánea** (`/facturacion/nuevo`), ¿se acepta `external_reference`? ¿Queda guardado y se puede buscar con `consulta_avanzada` (`EXT_REF`) igual que en `nuevo_encola`? ¿Con qué demora aparece? | La conciliación de respuestas perdidas depende de buscar por referencia. Sin esto, F2 no puede resolver un resultado incierto. | — |
| P02 | `duplicate_and_non_emission` | Si llegan dos pedidos iguales (misma referencia o mismo contenido), ¿se emiten dos comprobantes? ¿Existe alguna forma de idempotencia? ¿Qué respuesta o consulta permite afirmar de forma **concluyente** que un pedido **no** se emitió (ni en TusFacturasAPP ni en ARCA)? | Sin idempotencia, reenviar ante una respuesta perdida puede duplicar una factura. Solo una confirmación concluyente habilita otro intento. | — |
| P03 | `test_environment` | Plan API DEV: ¿URL y credenciales propias? ¿Autoriza ante ARCA (homologación o producción)? ¿Devuelve CAE reales o simulados? ¿Puede usarse con un CUIT de prueba? ¿Los límites y la tolerancia de redondeo son iguales a producción? ¿Se puede pasar a producción la misma cuenta? | Sin entorno de prueba confirmado no hay forma segura de probar la emisión. No se supone que API DEV se comporte como producción. | — |
| P04 | `credential_scope` | ¿Un espacio admite varios CUIT? ¿Las credenciales (`apitoken`, `apikey`, `usertoken`) valen por punto de venta, por CUIT o por espacio? ¿Se pueden restringir por IP? | Aislamiento entre negocios y configuración de la salida a internet de producción. | — |
| P05 | `consult_fields` | En `consulta_avanzada` y `consulta`, ¿qué campos devuelve cada comprobante: estado, CAE, vencimiento del CAE, CUIT del emisor, punto de venta, tipo, número, documento del receptor, neto e IVA por alícuota, total, referencia? | La verificación exige comparar todos esos datos antes de dar un comprobante por emitido. | — |

## Afectan al pedido de Chascomús

| # | Código | Pregunta | Comportamiento actual de F1 | Respuesta |
|---|---|---|---|---|
| P06 | `c_item_vat_rate` | En Factura C, ¿qué valor va en `producto.alicuota`? | Prepara con `"0"` y queda bloqueado para enviar. | — |
| P07 | `anonymous_receiver` | Consumidor final sin documento: ¿qué se envía en `documento_nro`, `razon_social`, `domicilio` y `provincia`? | Prepara con «Consumidor Final», `-` y la provincia del emisor; bloqueado para enviar. | — |
| P08 | `product_period` | ¿`periodo_facturado_desde/hasta` se puede omitir en facturas solo de productos? ¿Qué configuración lo permite? | No lo envía; bloqueado para enviar. | — |
| P09 | `global_discount` | ¿Cómo se aplica `bonificacion` global: sobre qué subtotal, con varias alícuotas, y cómo se redondea? ¿`bonificacion_porcentaje` admite más de 2 decimales? | Solo descuento con una alícuota; con varias, bloqueado. | — |
| P10 | `unit_price_decimals` | ¿`precio_unitario_sin_iva` admite 3 decimales (redondeos) o 2 (tabla de campos)? | Usa 3. | — |
| P11 | `numbering_type` | En `numeracion`, ¿`tipo` es texto (`"FACTURA B"`) o código numérico? ¿El siguiente número es siempre el devuelto + 1? | Usa texto; probado solo con transporte simulado. | — |
| P12 | `class_a_legend_trigger` | Factura A a monotributista: ¿qué dispara la leyenda de la Ley 27.618 en el PDF (`condicion_iva = "M"`, `condicion_iva_operacion`, otro)? | Envía `condicion_iva = "M"`. | — |
| P13 | `due_date` | ¿Qué es exactamente `comprobante.vencimiento`: vencimiento de pago? ¿Debe ser igual a la fecha en contado y fecha + días en las demás condiciones de pago? ¿Admite fecha anterior a la del comprobante? | Fecha del comprobante, provisoria (diseño §7.1). | — |
| P14 | `issue_date_range` | ¿Qué rango de `fecha` acepta para productos respecto del día actual? | Exige la fecha del día al enviar (diseño §13.2). | — |
| P15 | `surcharge_representation` | ¿Cómo se informa un recargo sobre la venta (ítem propio, tributo, otro)? | Bloqueado. | — |

## Operación

| # | Código | Pregunta | Respuesta |
|---|---|---|---|
| P16 | `rate_limits_timeouts` | Confirmar el límite de 25 solicitudes cada 10 s, el tiempo máximo recomendado de espera y si hay ventanas de mantenimiento informadas. | — |
| P17 | `error_catalog` | ¿Hay catálogo de códigos de error? ¿Cómo distinguir un rechazo de validación de una falla transitoria con `error = "S"`? | — |
| P18 | `credit_note_deadline` | Notas de crédito: ¿plazo respecto del comprobante asociado (se mencionan 15 días)? ¿Parciales por ítem? | — |
| P19 | `arca_outage_case` | Ante «El comprobante existe en ARCA pero no en TusFacturasAPP», ¿cómo se recupera y cómo se consulta desde la API? | — |
| P20 | `pdf_storage` | ¿Por cuánto tiempo se puede regenerar el PDF de un comprobante emitido? | — |
