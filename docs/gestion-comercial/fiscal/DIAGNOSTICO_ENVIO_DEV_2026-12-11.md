# Diagnóstico del primer envío a API DEV (2026-12-11)

Estado: **hito cerrado; causa del primer rechazo sin aislar** (ver §8). El comprobante
rechazado y su trazabilidad se conservan sin cambios.

## 1. Hechos registrados (separados)

| # | Hecho | Fuente |
|---|---|---|
| H1 | Envío único a `nuevo_encola`: HTTP 200, `error: "S"`, 1.062 ms, operación `1147a297-f8da-4aa9-a11a-34f5fadf08d1`, referencia `MR-b1e47457cc3e46d4b5f8ba5fec180685`. | Intento `encolar`; `registro-pruebas.jsonl` |
| H2 | Rechazo explícito del proveedor con dos detalles: `TFC-8002` «No se permite enviar un comprobante a la cola si el CUIT + PDV no tiene una direccion de webhook.» y `TFC-6001` «Error al crear al cliente. No se podra generar el comprobante. Revise los datos enviados.» | Mismo intento |
| H3 | Una consulta `consulta_avanzada` por `EXT_REF` con esa referencia: HTTP 200, 862 ms, **sin resultados**, operación `d2b251ea-ddc1-4f57-b050-1dbb7fd8a590`. | Intento `conciliar` |
| H4 | Un evento de webhook `test` recibido (200) a las 23:07; ninguno del comprobante. | `FiscalWebhookEvent` |

**Corrección del informe anterior.** H3 por sí sola **no demuestra** que no haya nada en cola. La
consulta devuelve solo comprobantes del punto de venta de las credenciales, y no hay garantía
documentada de visibilidad inmediata. Lo que sí está documentado es H2 + la regla del proveedor:
«Los errores de validación de datos bloquean el envío a la cola y generan una respuesta
inmediata» (`…nuevo-comprobante-1`). Las dos evidencias se conservan por separado. El estado local
es `rejected` por H2, no por H3.

## 2. Qué CUIT + PDV usó cada llamada

Documentación oficial:
- Las credenciales se obtienen en «Menú > Mi espacio de trabajo > Puntos de venta», por punto de
  venta (`como-empiezo/api-factura-electronica-afip-autenticacion`).
- El cuerpo **no lleva CUIT**. El CUIT y el PDV los determinan las credenciales. `punto_venta` va
  en el cuerpo de `numeracion` y `nuevo_encola`. **No está documentado** si `punto_venta` debe
  coincidir con el PDV de las credenciales ni qué pasa si difiere.
- `consulta_avanzada` «Devuelve solo los comprobantes del punto de venta desde el cual se hace la
  consulta» y no lleva `punto_venta`.
- Los códigos TFC no tienen catálogo. El único ejemplo de `TFC-8002` en la documentación tiene
  otro texto («La external reference enviada, posee caracteres no validos»). El código no
  identifica la causa: la causa es el texto.

Código y registros (verificado comparando huellas, sin imprimir valores):

| Llamada | Credenciales | `punto_venta` en el cuerpo |
|---|---|---|
| Numeración (operación `a9e42319…`, anterior al envío) | Leídas del archivo privado en ese momento | `"1"` (del archivo) |
| Envío `encolar` | Cifradas en el POS desde el archivo a las 02:08:50 UTC; **iguales** a las del archivo actual | `"1"` |
| Consulta `conciliar` | Las mismas del POS | (no lleva) |

- Envío y consulta usaron **el mismo conjunto** de credenciales que el archivo actual.
- Para la numeración no quedó una huella local; el registro del proveedor (§2.1) confirma que usó
  las mismas credenciales.
- El CUIT del emisor local coincide con el del archivo privado. No viaja al proveedor.
- Ningún pedido ni respuesta guardados contiene valores de credenciales.

### 2.1 Registro de solicitudes del proveedor (Menú > API Request), exportado por el operador

El operador exportó el registro del panel. Se comparó con los registros locales **sin copiar
valores**. El archivo exportado contiene las credenciales en texto plano: no se guarda en el
repositorio ni en ningún registro.

| Solicitud (hora del panel) | Credenciales = archivo privado | `punto_venta` | Pedido y respuesta = registro local |
|---|---|---|---|
| `facturacion/numeracion` 20:58:57 | Sí | "1" | (sin registro local en base) |
| `facturacion/nuevo_encola_error` 23:09:04 | Sí | "1" | Sí, idénticos |
| `facturacion/consulta_avanzada` 23:09:35 | Sí | (no lleva) | Sí, idénticos |

- **Confirmado:** las tres solicitudes usaron **el mismo conjunto de credenciales**, el del archivo
  privado. La numeración y el envío llevaron `punto_venta: "1"`. Esto cierra la duda sobre la
  numeración del §2.
- **Confirmado:** el proveedor recibió exactamente el pedido revisado y respondió lo mismo que
  quedó registrado aquí.
- El registro **no indica** a qué CUIT ni a qué PDV atribuye las credenciales, y no incluye la
  sección «Hooks». La asociación credenciales ↔ CUIT + PDV ↔ URL de webhook sigue sin verificar.

## 3. TFC-8002: hipótesis abiertas

La URL se cargó y el evento `test` llegó, lo que acredita **recepción**. No acredita que la
configuración de esa URL sea la del CUIT + PDV de estas credenciales.

- **A.** La URL quedó guardada en un CUIT + PDV distinto del de las credenciales.
- **B.** Se guardó en el PDV correcto pero no se aplicó a `nuevo_encola` (por demora, caché o
  porque el botón de prueba no guarda la URL).
- **C.** Las credenciales pertenecen a otro CUIT/PDV del espacio, y `punto_venta: 1` del cuerpo se
  resolvió en otro contexto.

Ninguna está verificada. No se atribuye el problema a otro punto de venta.

## 4. TFC-6001: análisis independiente

Campos enviados del cliente, contrastados con «Referencia de la API» y «Tablas de referencia»:

| Campo | Enviado | Contrato | ¿Cumple? |
|---|---|---|---|
| documento_tipo | DNI | CUIT, DNI, PASAPORTE, OTRO (+ CDI, CUIL, LE, FCICNV) | Sí |
| documento_nro | 8 dígitos | numérico, sin puntos ni guiones, máx. 11 | Sí |
| razon_social | 23 caracteres | obligatorio, máx. 255 | Sí |
| domicilio | 18 caracteres | obligatorio, máx. 255 | Sí |
| provincia | "2" | código de tabla (2 = Buenos Aires) | Sí |
| envia_por_mail | N | S/N | Sí |
| condicion_pago | 201 | tabla (201 = Contado) | Sí |
| condicion_iva | CF | CF, RI, M, E, CDEX, IVNA, PDEX | Sí |
| codigo | 20 caracteres | obligatorio, máx. 20 (el proveedor no verifica unicidad) | Sí (en el límite) |
| reclama_deuda | N | S/N, opcional | Sí |
| email | (no se envía) | opcional | Sí |

No se encontró incumplimiento del contrato. Hipótesis abiertas, sin suponer relación con TFC-8002:

- **D.** Ya existe en el espacio un cliente con el mismo `codigo` o el mismo DNI y datos
  incompatibles. La documentación dice que actualiza salvo tipo, número y condición de IVA; no
  dice que falle.
- **E.** Validación no documentada del DNI ficticio (por ejemplo, contra un padrón).
- **F.** Límite real de `codigo` menor que 20 o con caracteres restringidos (se envían 20
  alfanuméricos).
- **G.** Efecto del rechazo anterior en la misma solicitud. Se lista sin suponerlo.

No se hicieron llamadas de escritura para crear clientes.

## 5. Verificaciones en el panel (las hace el operador; solo lectura)

1. **Registro de la solicitud:** «Menú > API Request». Buscar la solicitud de las 23:09 (hora
   Argentina) del 11/12. Anotar a qué CUIT y PDV la atribuye el panel y el detalle completo de los
   dos errores. Revisar también la sección «Hooks» (últimos 3 días): a qué PDV se asocia el evento
   `test` de las 23:07.
2. **PDV de las credenciales:** «Menú > Mi espacio de trabajo > Puntos de venta». Ubicar el PDV
   cuyas credenciales coinciden con las del archivo privado. Basta comparar los últimos 4
   caracteres; no copiarlos en el chat.
3. **Webhook en ese mismo PDV:** editar ese PDV y bajar al final de la pantalla. Confirmar que el
   campo de webhook contiene la URL completa y que está guardada (salir y volver a entrar).
4. **CUIT de ese PDV:** confirmar que es el CUIT cargado en el archivo privado y que el número de
   PDV es 1.
5. **Cliente (TFC-6001):** en el listado de clientes del espacio, buscar el DNI 20111222 y el
   código que empieza con `Cfd0e7db`. Anotar si existe y con qué tipo de documento y condición de
   IVA.

La URL anterior de ngrok **ya no funciona** (el túnel se cerró). Antes de cualquier prueba nueva se
reabren el receptor y el túnel, se verifica la URL vigente y se actualiza en el panel.

## 6. Corrección concreta según el resultado

- Si 1–4 muestran la URL en otro CUIT/PDV, o vacía en el de las credenciales: cargarla en el PDV
  de las credenciales. Antes de otro envío, reabrir el túnel y actualizar la URL.
- Si 5 muestra un cliente existente con el mismo código o DNI: usar un `codigo` y un DNI ficticio
  que no existan, o el cliente existente con sus mismos datos inmutables.
- Si nada de lo anterior explica los errores: consulta a soporte (§7) antes de preparar otro
  comprobante.

## 7. Consulta para soporte (sin credenciales ni datos personales)

> Hola. Estamos probando la integración API en un espacio con plan API DEV, sin enlace ARCA.
> El 11/12/2026 a las 23:09 (hora Argentina) enviamos un comprobante a
> `/facturacion/nuevo_encola` (FACTURA B, PDV 1, external_reference
> `MR-b1e47457cc3e46d4b5f8ba5fec180685`). La respuesta fue `error: "S"` con:
> - `TFC-8002`: «No se permite enviar un comprobante a la cola si el CUIT + PDV no tiene una
>   direccion de webhook.» La URL de webhook estaba cargada y el envío de prueba del panel llegó
>   bien a las 23:07.
> - `TFC-6001`: «Error al crear al cliente.» Cliente consumidor final con DNI y todos los campos
>   obligatorios según la referencia.
>
> Preguntas:
> 1. ¿En qué nivel exacto debe estar la URL de webhook para `nuevo_encola` (CUIT + PDV de las
>    credenciales)? ¿El botón de prueba usa esa misma configuración?
> 2. ¿El `punto_venta` del cuerpo debe coincidir con el PDV al que pertenecen las credenciales?
> 3. ¿Qué causas concretas producen `TFC-6001`? ¿Es consecuencia del `TFC-8002` o independiente?
> 4. ¿Hay un catálogo de códigos `TFC-xxxx`?
> 5. Tras un `error: "S"` de validación, ¿hay garantía de que no quedó nada en cola?
>
> Gracias.

## 8. Segundo envío (2026-12-11 23:45) y cierre

Cambios entre el primer y el segundo envío (los dos a la vez, por eso no se puede atribuir cada
código a uno solo):
1. El operador guardó la URL de webhook en el CUIT + PDV 1 de las credenciales. Cuatro eventos
   `test` (23:30–23:32) llegaron por el túnel vigente con el token correcto.
2. Configuración real del PDV: **«Productos y servicios»**, no «Productos». La referencia de la
   API dice que `periodo_facturado_desde/hasta` son «Obligatorio para quienes facturen Servicios o
   Productos y Servicios». El primer pedido no los llevaba. El segundo lleva los dos iguales a la
   fecha de emisión (`FiscalPointOfSale.billing_scope`).
   **Período = fecha de emisión es una decisión de esta prueba**, no una regla general: en el
   código es la regla `dev_test_issue_date_period`, que exige `DEBUG`,
   `FISCAL_DEV_BILLING_PERIOD_ISSUE_DATE=true` y ambiente DEV. Fuera de eso, un PDV que no sea solo
   «Productos» bloquea la preparación (`billing_period_undefined`) hasta definir la regla real para
   servicios.

La confirmación «PDV configurado para productos» registrada en la primera autorización era
**incorrecta**. Pasó a ser «la configuración del PDV es la declarada» (`billing_scope_confirmed`,
con `billing_scope = products_services`).

Resultado del segundo envío (comprobante `04c0d134-df07-4704-bfa7-da2e5145cf11`, referencia
`MR-ed699e0de08441a9ba045830762bd1dd`, $1.210, mismos cliente y producto ficticios):
- Envío: HTTP 200, `error: "N"`, 1.701 ms, operación `2181d676-3be2-400d-889d-bc8a378ff5d2` →
  `queued`.
- Webhooks: `encolado` 23:46:03 y `emitido` 23:47:03, guardados y vinculados, sin cambiar estado.
- Conciliación `EXT_REF`: una coincidencia exacta, `EMITIDO`, CAE vacío, número 1, operación
  `ac47ed9a-6c57-44c1-8f46-c18a08b6c05c` → **`issued`, `fiscal_validity = simulated`
  (API DEV: sin validez fiscal)**.

Lecturas:
- **TFC-6001** no apareció en el segundo envío con el **mismo** bloque `cliente`. Eso demuestra que
  esos datos fueron **aceptados en el segundo envío**; **no prueba** qué causó el rechazo del
  primero. Las hipótesis D–G del §4 siguen abiertas.
- **TFC-8002** desapareció después de guardar la URL en ese PDV. Coincide con el texto del error,
  pero el período también cambió en el mismo envío.
- El aviso de «CUIT limitada» del panel no impidió la emisión simulada. No se sabe si afectaría a
  producción.
- La consulta de numeración previa había informado último número 1, y este comprobante recibió el
  número 1. Puede ser propio de la simulación de API DEV. Se registra sin conclusión.

Pendiente para soporte (opcional): preguntas 1, 3 y 4 del §7 (nivel del webhook, causas de
TFC-6001, catálogo de códigos).
