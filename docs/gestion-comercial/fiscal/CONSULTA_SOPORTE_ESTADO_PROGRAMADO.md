# Consulta para soporte de TusFacturasAPP (borrador, no enviada)

Destino sugerido: api@tusfacturas.app. La envía el equipo, no la integración.

---

**Asunto:** API DEV: significado del status «PROGRAMADO Y APROBADO. SE EMITE EL dd/mm/aaaa»

Hola. Integramos la API v2 en ambiente DEV. Encolamos una FACTURA B con `facturacion/nuevo_encola`
(external_reference `MR-67e5c1f7fdbc4ed09601186a0fa5569a`, 13/12/2026). Al consultarla por
external_reference, el campo `status` devolvió:

«PROGRAMADO Y APROBADO. SE EMITE EL 13/12/2026»

con número 0 y sin CAE. Unos 30 minutos después llegó el webhook `emitido`, y una consulta posterior devolvió
`EMITIDO` con número asignado.

Ese valor no figura en la lista de estados de la documentación. Les consultamos:

1. ¿Qué significa exactamente? ¿Es un estado transitorio que siempre termina en `EMITIDO` o en un
   estado de error?
2. ¿Cuál es la lista completa de valores posibles de `status` en la consulta de comprobantes, y
   cuáles son finales?
3. ¿Su formato es estable (texto fijo + fecha dd/mm/aaaa) para poder reconocerlo de forma exacta?

Gracias.
