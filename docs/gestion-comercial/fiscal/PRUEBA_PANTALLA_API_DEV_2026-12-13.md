# Prueba desde la pantalla contra TusFacturasAPP API DEV (2026-12-13)

Recorrido real de una emisión **simulada, sin validez fiscal** iniciada desde la pantalla del
incremento 4, con el proceso aparte y el webhook DEV. Horas en Argentina (UTC−3).

## Entorno

- Código: PR #14 en `78238e6` durante el envío; `017bbe6` (motivo de revisión + auditoría de la
  conciliación manual, migración `fiscal.0007`) para la recuperación.
- Checkout separado, base PostgreSQL propia de la prueba (no la de la demo ni producción), negocio
  y cliente ficticios, punto de venta 1. Credenciales API DEV leídas de un archivo privado fuera del
  repositorio; nunca se imprimieron ni se registraron.
- Webhook: receptor dedicado (solo la ruta del webhook) detrás de un túnel con política que admite
  únicamente `POST` a esa ruta. Túnel y receptor se cerraron al terminar.
- Interruptor `FISCAL_DEV_EMISSION_ENABLED` encendido solo durante el envío y, después, solo dentro
  del proceso aislado de la recuperación.

## Comprobante

FACTURA B, PV 1, total $1.210, receptor DNI ficticio, condición de pago 201, fecha 13/12/2026.
Referencia `MR-67e5c1f7fdbc4ed09601186a0fa5569a`.

## Recorrido

| Hora | Paso | Resultado |
|---|---|---|
| 00:21 | Evento de prueba del panel del proveedor (2) | Registrados como `test`, sin comprobante |
| 00:29:07 | Autorización desde la pantalla con las cuatro confirmaciones | Autorización de un solo uso |
| 00:29:34 | Solicitud de emisión desde la pantalla | Solicitud durable `pending` |
| 00:29:35–37 | El proceso aparte la toma (1 vez) | **Único envío** a `nuevo_encola`: HTTP 200, 1648 ms → `queued`. Autorización consumida, `dispatch_count = 1` |
| 00:30:02 | Webhook `encolado` | Registrado y vinculado |
| 00:30:40 | Conciliación automática por referencia | HTTP 200. `status` = «PROGRAMADO Y APROBADO. SE EMITE EL 13/12/2026», número 0, sin CAE, sin PDF. Los seis controles estrictos coincidieron; el estado **no figura en la documentación oficial** → `review` (`unknown_status`) |
| 01:01:10 | Webhook `emitido` | Registrado y vinculado. Por diseño no saca de revisión ni dispara consultas |
| 05:09:16 | Conciliación manual auditada (ver abajo) | Pedido registrado con su autor y estado previo `review` |
| 05:09:17 | Consulta única por la misma referencia | HTTP 200, 968 ms. `status` `EMITIDO`, **número 2**, CAE vacío (API DEV), con PDF; los seis controles coinciden → **`issued`, `fiscal_validity = simulated`** |

Resultado final: emitido simulado número 2, sin validez fiscal. **Un solo envío**
(`dispatch_count = 1`, una solicitud, una autorización consumida). Se conservan los tres intentos
(envío, conciliación automática con `unknown_status`, conciliación manual) y los dos webhooks.

## Cómo se hizo la recuperación

**No se usó el botón «Conciliar» de la pantalla.** Se ejecutó un proceso aislado, de una sola vez,
con autorización explícita para este comprobante:

1. Verificación previa sin red: ninguna solicitud de emisión pendiente o en proceso, ningún
   comprobante en `sending`, ninguna otra conciliación manual pedida ni automática programada en la
   base de la prueba; ningún worker de la prueba en ejecución (el único activo era el de la demo,
   sobre otra base).
2. En ese proceso, con el interruptor encendido solo en su entorno: `request_manual_reconcile`
   (registra el pedido a nombre del usuario dueño de la prueba) y `_reconcile_one` solo para este
   comprobante. No se corrió `process_dev_queue`, así que no podía tomar otras solicitudes ni
   conciliaciones.
3. El proceso terminó al responder; la API quedó reiniciada con la emisión apagada.

El pedido (`DevReconcileRequest`) quedó `completed`, vinculado con su intento; el intento lleva como
autor a quien figura en el pedido.

## Lo que quedó sin confirmar

«PROGRAMADO Y APROBADO. SE EMITE EL dd/mm/aaaa» no está en la lista oficial de `status`. El
evaluador **no se cambió**: sigue mandando ese texto a revisión como cualquier estado desconocido.
Consulta preparada para soporte en `CONSULTA_SOPORTE_ESTADO_PROGRAMADO.md` (no enviada).
