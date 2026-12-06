# Preguntas a TusFacturasAPP

- Fecha: 2026-12-06. Diseño: [`DISENO_TUSFACTURAS_ARCA.md`](DISENO_TUSFACTURAS_ARCA.md) (§13).
- Estado de todas: **sin enviar / sin respuesta**. No se supone ningún comportamiento.
- F1 está cerrado y la emisión no existe. Esta clasificación define qué exigirá F2 para cada
  borrador; está implementada en `apps/fiscal/constants.py` (`PROVIDER_QUESTIONS`) y evaluada por
  `apps/fiscal/emission_gate.py` (`send_blockers`).
- Al recibir una respuesta escrita: registrar fecha, canal y texto en «Respuesta» y agregar su
  código a `PROVIDER_ANSWERED` en el mismo commit.
- Ya confirmado por el proveedor (no se repregunta): dentro de un espacio se comparten clientes y
  productos.

## Clasificación

| Categoría | Efecto | Preguntas |
|---|---|---|
| **Bloqueante general** | Ningún borrador se envía sin la respuesta. | P01, P02, P03, P04, P05, P08 |
| **Bloqueante por operación** | Solo bloquea los borradores que incluyen esa operación. Una operación completamente validada que no la incluye **no** espera esta respuesta. | P06, P07, P09, P10, P11, P12, P13, P15, P18 |
| **Decisión interna** | No bloquea: Mi Rubro adoptó una regla propia, conservadora. La respuesta solo podría relajarla. | P14, P16, P17, P19, P20 |

La operación de un borrador se deduce de su copia (`draft_operations`): letra C, consumidor final
sin documento, descuento, recargo, precio unitario con tercer decimal, factura A a monotributista,
condición de pago a plazo y nota de crédito. Ejemplo: una Factura B a un cliente identificado, sin
descuento, de contado y con precios de dos decimales solo depende de las generales.

## Bloqueantes generales

| # | Código | Pregunta | Por qué es general | Respuesta |
|---|---|---|---|---|
| P01 | `instant_external_reference` | En la emisión **instantánea** (`/facturacion/nuevo`), ¿se acepta `external_reference`? ¿Queda guardado y se puede buscar con `consulta_avanzada` (`EXT_REF`)? ¿Con qué demora aparece? | Sin buscar por referencia no se puede resolver ningún resultado incierto. | — |
| P02 | `duplicate_and_non_emission` | Si llegan dos pedidos iguales, ¿se emiten dos comprobantes? ¿Hay idempotencia? ¿Qué respuesta o consulta permite afirmar de forma **concluyente** que un pedido **no** se emitió (ni en TusFacturasAPP ni en ARCA)? | Sin esto, cualquier respuesta perdida puede terminar en una factura duplicada. | — |
| P03 | `test_environment` | Plan API DEV: ¿URL y credenciales propias? ¿Autoriza ante ARCA (homologación o producción)? ¿Devuelve CAE reales o simulados? ¿Admite CUIT de prueba? ¿Límites y tolerancia iguales a producción? | Sin entorno de prueba confirmado no se valida ninguna operación. | — |
| P04 | `credential_scope` | ¿Un espacio admite varios CUIT? ¿Las credenciales valen por punto de venta, CUIT o espacio? ¿Se restringen por IP? | Aislamiento entre negocios en todo envío. | — |
| P05 | `consult_fields` | En `consulta_avanzada` y `consulta`, ¿qué campos devuelve cada comprobante: estado, CAE, vencimiento del CAE, CUIT del emisor, punto de venta, tipo, número, documento del receptor, neto e IVA por alícuota, total, referencia? | La verificación previa a «emitido» los necesita siempre. | — |
| P08 | `product_period` | ¿`periodo_facturado_desde/hasta` se puede omitir en facturas solo de productos? ¿Qué configuración lo permite? | Todas las facturas del alcance son solo de productos. | — |

## Bloqueantes por operación

| # | Código | Operación afectada | Pregunta | Comportamiento actual | Respuesta |
|---|---|---|---|---|---|
| P06 | `c_item_vat_rate` | Factura C | ¿Qué valor va en `producto.alicuota`? | Prepara con `"0"`. | — |
| P07 | `anonymous_receiver` | Consumidor final sin documento | ¿Qué se envía en `documento_nro`, `razon_social`, `domicilio` y `provincia`? | Prepara con «Consumidor Final», `-` y la provincia del emisor. | — |
| P09 | `global_discount` | Venta con descuento | ¿Cómo se aplica y redondea `bonificacion` global? ¿Y con varias alícuotas? ¿`bonificacion_porcentaje` admite más de 2 decimales? | Una alícuota: bonificación neta. Varias: bloqueado en la preparación. | — |
| P10 | `unit_price_decimals` | Precio unitario con tercer decimal distinto de cero | ¿`precio_unitario_sin_iva` admite 3 decimales? | Envía 3; con 2 decimales exactos no aplica. | — |
| P11 | `numbering_type` | Prueba de conexión (`numeracion`); no es emisión | ¿`tipo` es texto o código? ¿El siguiente número es el devuelto + 1? | Texto; solo con transporte simulado. La emisión no depende de la numeración. | — |
| P12 | `class_a_legend_trigger` | Factura A a monotributista | ¿Qué dispara la leyenda de la Ley 27.618 (`condicion_iva = "M"`, `condicion_iva_operacion`, otro)? | Envía `condicion_iva = "M"`. | — |
| P13 | `due_date` | Condición de pago a plazo (más de 0 días o cuenta corriente) | ¿`comprobante.vencimiento` es el vencimiento de pago? ¿Fecha + días de la condición? | Vencimiento provisorio = fecha del comprobante, que bloquea el envío (diseño §7.1). | — |
| P15 | `surcharge_representation` | Venta con recargo | ¿Cómo se informa un recargo? | Bloqueado en la preparación. | — |
| P18 | `credit_note_deadline` | Nota de crédito (F3) | ¿Plazo respecto del comprobante asociado? ¿Parciales por ítem? | No implementado. | — |

## Decisiones internas (no bloquean)

| # | Código | Pregunta (informativa) | Regla adoptada por Mi Rubro | Respuesta |
|---|---|---|---|---|
| P14 | `issue_date_range` | ¿Qué rango de `fecha` acepta para productos? | Solo la fecha del día del envío; si cambia el día, se prepara de nuevo (§13.2). | — |
| P16 | `rate_limits_timeouts` | Límite de 25 solicitudes cada 10 s, tiempo de espera recomendado, mantenimiento. | Un envío a la vez por punto de venta; sin reintentos automáticos de emisión; espera acotada y vencida = incierto. | — |
| P17 | `error_catalog` | ¿Hay catálogo de errores? ¿Cómo distinguir rechazo de falla transitoria con `error = "S"`? | Un `error = "S"` registra el rechazo, pero no habilita otro intento para esa venta sin la confirmación concluyente de no emisión (P02). | — |
| P19 | `arca_outage_case` | «El comprobante existe en ARCA pero no en TusFacturasAPP»: ¿cómo se recupera? | Revisión manual con soporte del proveedor; sin recuperación automática. | — |
| P20 | `pdf_storage` | ¿Por cuánto tiempo se puede regenerar el PDF? | Mi Rubro guarda el PDF al emitir (F3) y no depende de regenerarlo. | — |
