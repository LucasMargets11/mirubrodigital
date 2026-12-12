# Preguntas a TusFacturasAPP

- Fecha: 2026-12-06. Diseño: [`DISENO_TUSFACTURAS_ARCA.md`](DISENO_TUSFACTURAS_ARCA.md) (§13).
- Estado: ninguna enviada a soporte. El 2026-12-11 se revisó la documentación oficial (ver
  «Revisión documental»): P01, P03, P04, P05, P08 y P11 quedan **respondidas por documentación u
  observación** y P02 pasa a **decisión interna**. Lo que la documentación no cubre figura como
  «duda residual» para soporte, sin bloquear.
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
| **Bloqueante general** | Ningún borrador se envía sin la respuesta. | P01, P03, P04, P05, P08 (todas respondidas el 2026-12-11) |
| **Bloqueante por operación** | Solo bloquea los borradores que incluyen esa operación. Una operación completamente validada que no la incluye **no** espera esta respuesta. | P06, P07, P09, P10, P11, P12, P13, P15, P18 |
| **Decisión interna** | No bloquea: Mi Rubro adoptó una regla propia, conservadora. La respuesta solo podría relajarla. | P02 (desde 2026-12-11), P14, P16, P17, P19, P20 |

La operación de un borrador se deduce de su copia (`draft_operations`): letra C, consumidor final
sin documento, descuento, recargo, precio unitario con tercer decimal, factura A a monotributista,
condición de pago a plazo y nota de crédito. Ejemplo: una Factura B a un cliente identificado, sin
descuento, de contado y con precios de dos decimales solo depende de las generales.

## Revisión documental (2026-12-11)

Fuentes leídas el 2026-12-11 en `developers.tusfacturas.app` (versión Markdown de cada página).
«Documentado» resume la fuente; «Duda residual» es lo que la fuente no dice y queda para soporte
(api@tusfacturas.app). Ninguna duda residual bloquea: o no afecta el camino elegido (asíncrono),
o Mi Rubro aplica una regla conservadora que la respuesta solo podría relajar.

| # | Pregunta (texto original abajo) | Respuesta documentada | Fuente oficial | Duda residual (soporte) | Estado |
|---|---|---|---|---|---|
| P01 | `external_reference` en emisión **instantánea** y búsqueda por `EXT_REF` | En el modo **asíncrono** (`nuevo_encola`) `external_reference` es obligatorio (hasta 255, letras, números, `_` y `-`). La consulta por `EXT_REF` devuelve los comprobantes **emitidos o en cola** con esa referencia, individual o en lote (hasta 100). En el modo instantáneo el campo es opcional. | `api-factura-electronica-afip-facturacion-ventas/api-factura-electronica-afip-facturacion-nuevo-comprobante-1`; `web-services-afip-api-arca/consulta-avanzada-por-external-reference`; `api-factura-electronica-afip-facturacion-ventas/consulta-avanzada-listar-comprobantes-por-fecha-rango-o-external-reference`; `…/referencia-de-la-api-campos-para-crear-comprobantes-en-arca` | Si una referencia enviada por el modo instantáneo también aparece en `EXT_REF`. **No afecta**: F2 usa el modo asíncrono. | Respondida (cambia el diseño: §5) |
| P02 | Duplicados, idempotencia y criterio concluyente de no emisión | **No hay idempotencia**: el proveedor no valida la unicidad de `external_reference`; si llega dos veces, procesa ambas. Los errores de validación se responden en el acto y **no** entran a la cola. La cola reintenta hasta 100 veces y avisa por webhook `error`. | `…nuevo-comprobante-1`; `…referencia-de-la-api-campos-para-crear-comprobantes-en-arca` | Demora entre la aceptación de `nuevo_encola` y su visibilidad en `EXT_REF`; si un pedido cuya respuesta se perdió puede aparecer tarde; si los eliminados de la cola aparecen en `EXT_REF`. | Reclasificada a **decisión interna**: la idempotencia es local (índices únicos + estado persistido); **no hay reenvío** (corregido 2026-12-11): ninguna cantidad de consultas vacías ni una autorización humana prueban la no emisión; un resultado incierto va a revisión manual y, si corresponde, se emite otro comprobante tras cerrar el anterior |
| P03 | Plan API DEV | Cuenta gratuita y renovable; hasta 1.500 comprobantes de prueba desde 2 puntos de venta; **no** se puede enlazar el CUIT con ARCA; la respuesta **simula** producción con **CAE vacío**; **no** se aplican las validaciones adicionales de ARCA; sin validez legal. Misma URL de API; credenciales por punto de venta. Se usa el CUIT personal con un punto de venta de prueba (no hay CUIT de prueba). Límite general 25 solicitudes / 10 s. | `como-empiezo`; `como-paso-a-produccion`; `…referencia-de-la-api-campos-para-crear-comprobantes-en-arca` (límites) | Si en DEV la cola asíncrona y los webhooks se comportan igual que en producción (tiempos, eventos). | Respondida. Consecuencia: en DEV un «emitido» no lleva CAE; nunca prueba aceptación de ARCA |
| P04 | Varios CUIT por espacio; alcance de credenciales; IP | Las credenciales se obtienen **por punto de venta** (Mi espacio de trabajo > Puntos de venta). Los planes limitan CUIT/puntos de venta por espacio (un espacio puede tener varios). La consulta avanzada responde con las credenciales del punto de venta. No se documenta restricción por IP. | `como-empiezo/api-factura-electronica-afip-autenticacion`; `faqs-or-preguntas-frecuentes`; `como-empiezo` | Restricción por IP en producción. Observado: la consulta de numeración en DEV funcionó desde la PC de desarrollo sin configurar lista blanca (2026-12-11). | Respondida. El diseño mantiene un espacio por negocio (§3) |
| P05 | Campos de `consulta` y `consulta_avanzada` | Cada comprobante de `consulta_avanzada` tiene la estructura de la consulta simple: `cliente` (tipo y número de documento), `comprobante` con `tipo`, `punto_venta`, `numero`, `fecha`, `detalle` (con alícuota), `total`, `external_reference`, `status` (`EMITIDO`, `APROBADO Y EN COLA…`, `EN COLA, ESPERANDO APROBACION`, `ENVIADO A PROCESAR - CON ERROR`, `PROGRAMADO - PROCESADO CON ERRORES`), `cae` (con espacio final; solo con ARCA enlazado), `vencimiento_cae` (solo con ARCA enlazado), `afip_observaciones`. | `api-factura-electronica-afip-facturacion-ventas/api-factura-electronica-afip-consulta-de-comprobantes`; `…consulta-avanzada-listar-comprobantes-…` | **No** devuelve el CUIT del emisor ni neto/IVA por alícuota totalizados. | Respondida. El diseño deja de exigir esos campos (§5.3) |
| P08 | `periodo_facturado` en facturas solo de productos | Obligatorio para servicios o productos y servicios; **opcional** solo para quien factura productos y lo indica en la configuración del CUIT + punto de venta. | `…referencia-de-la-api-campos-para-crear-comprobantes-en-arca` | Nombre exacto de esa opción en el panel. | Respondida. Pasa a **requisito de configuración** del punto de venta (verificable por el comercio) |
| P11 | `tipo` en `numeracion` y número siguiente | El ejemplo usa texto (`NOTA DE DEBITO B`); la numeración es secuencial por tipo y punto de venta. **Observado** el 2026-12-11 en API DEV: `tipo` texto `FACTURA B` respondió `error: N` con el último número. | `web-services-afip-api-arca/api-factura-electronica-afip-consultar-numeracion-de-comprobantes.`; `faqs-or-preguntas-frecuentes`; prueba controlada (correlación `a9e42319-2ee3-4906-b58d-2b71fe54799c`) | — | Respondida |

**Texto original de las preguntas** (sin cambios): ver la tabla «Bloqueantes generales» y P11
más abajo.

**Para soporte (no bloquea):** dudas residuales de P01, P02, P03, P04 y P08 de la tabla anterior.

## Bloqueantes generales

| # | Código | Pregunta | Por qué es general | Respuesta |
|---|---|---|---|---|
| P01 | `instant_external_reference` | En la emisión **instantánea** (`/facturacion/nuevo`), ¿se acepta `external_reference`? ¿Queda guardado y se puede buscar con `consulta_avanzada` (`EXT_REF`)? ¿Con qué demora aparece? | Sin buscar por referencia no se puede resolver ningún resultado incierto. | Respondida por documentación (2026-12-11). |
| P02 | `duplicate_and_non_emission` | Si llegan dos pedidos iguales, ¿se emiten dos comprobantes? ¿Hay idempotencia? ¿Qué respuesta o consulta permite afirmar de forma **concluyente** que un pedido **no** se emitió (ni en TusFacturasAPP ni en ARCA)? | Sin esto, cualquier respuesta perdida puede terminar en una factura duplicada. | Decisión interna (2026-12-11); dudas residuales arriba. |
| P03 | `test_environment` | Plan API DEV: ¿URL y credenciales propias? ¿Autoriza ante ARCA (homologación o producción)? ¿Devuelve CAE reales o simulados? ¿Admite CUIT de prueba? ¿Límites y tolerancia iguales a producción? | Sin entorno de prueba confirmado no se valida ninguna operación. | Respondida por documentación (2026-12-11). |
| P04 | `credential_scope` | ¿Un espacio admite varios CUIT? ¿Las credenciales valen por punto de venta, CUIT o espacio? ¿Se restringen por IP? | Aislamiento entre negocios en todo envío. | Respondida por documentación (2026-12-11). |
| P05 | `consult_fields` | En `consulta_avanzada` y `consulta`, ¿qué campos devuelve cada comprobante: estado, CAE, vencimiento del CAE, CUIT del emisor, punto de venta, tipo, número, documento del receptor, neto e IVA por alícuota, total, referencia? | La verificación previa a «emitido» los necesita siempre. | Respondida por documentación (2026-12-11). |
| P08 | `product_period` | ¿`periodo_facturado_desde/hasta` se puede omitir en facturas solo de productos? ¿Qué configuración lo permite? | Todas las facturas del alcance son solo de productos. | Respondida por documentación (2026-12-11). |

## Bloqueantes por operación

| # | Código | Operación afectada | Pregunta | Comportamiento actual | Respuesta |
|---|---|---|---|---|---|
| P06 | `c_item_vat_rate` | Factura C | ¿Qué valor va en `producto.alicuota`? | Prepara con `"0"`. | — |
| P07 | `anonymous_receiver` | Consumidor final sin documento | ¿Qué se envía en `documento_nro`, `razon_social`, `domicilio` y `provincia`? | Prepara con «Consumidor Final», `-` y la provincia del emisor. | — |
| P09 | `global_discount` | Venta con descuento | ¿Cómo se aplica y redondea `bonificacion` global? ¿Y con varias alícuotas? ¿`bonificacion_porcentaje` admite más de 2 decimales? | Una alícuota: bonificación neta. Varias: bloqueado en la preparación. | — |
| P10 | `unit_price_decimals` | Precio unitario con tercer decimal distinto de cero | ¿`precio_unitario_sin_iva` admite 3 decimales? | Envía 3; con 2 decimales exactos no aplica. | — |
| P11 | `numbering_type` | Prueba de conexión (`numeracion`); no es emisión | ¿`tipo` es texto o código? ¿El siguiente número es el devuelto + 1? | Texto; solo con transporte simulado. La emisión no depende de la numeración. | Respondida (documentación + observación, 2026-12-11). |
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

### Precisiones (2026-12-11, incremento 2)

- **P04, alcance de credenciales:** aunque las credenciales sean por punto de venta, no se toman
  como separación dentro de un espacio compartido. Toda respuesta se valida por coincidencia
  estricta (referencia, punto de venta, receptor, tipo e importe); lo ambiguo va a revisión manual.
- **IP permitidas:** documentado en el centro de ayuda (artículos 11647900, por espacio de
  trabajo, y 10512613, por punto de venta); IP fija o comodín `*`. La consulta de numeración del
  2026-12-11 funcionó sin cargar ninguna IP desde la PC de desarrollo; no se modificó la lista.
- **P01:** el modo instantáneo también acepta `external_reference` y dispara webhooks con ella,
  pero solo una vez emitido. El modo asíncrono es una decisión de diseño (§5.2 del diseño).
- **P03, API DEV:** el resultado es simulado y sin validez fiscal. `DEBUG=True` no prueba que las
  credenciales sean de API DEV: se registra la confirmación del operador y un CAE no vacío en DEV
  pasa a revisión.
