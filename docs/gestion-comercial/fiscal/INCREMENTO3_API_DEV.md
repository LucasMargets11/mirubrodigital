# Incremento 3: API de la emisión simulada en API DEV

Estado: **implementado en la rama local `feat/fiscal-inc3-api`, sin publicar ni desplegar.**
Sin pantalla. Ninguna prueba llama a TusFacturasAPP: todas usan el proveedor falso local
(`apps/fiscal/tests/fake_provider.py`).

Producción y ARCA sin cambios:
- la emisión sigue apagada por defecto (`FISCAL_DEV_EMISSION_ENABLED`, que exige DEBUG);
- las rutas que emiten solo existen con DEBUG;
- `dispatch` solo envía en DEV.

## 1. Base y dependencias

| Rama | Commit | Qué es |
|---|---|---|
| `origin/develop` | `11bbcfe` | Base publicada (PR 9–12 de pedidos y anteriores). |
| `feat/fiscal-tusfacturas-dev` | `6492c5d` | Hito API DEV consolidado. Partía de `4aab76b` (2026-11-23): 261 commits detrás de `origin/develop`. |
| `backup/fiscal-tusfacturas-dev-pre-consolidacion` | `7511fdc` | Respaldo de la historia previa a la consolidación. Sin tocar. |
| **`feat/fiscal-inc3-api`** | — | Rama local de trabajo: la rama fiscal + merge de `origin/develop` + este incremento. |

Ninguna rama publicada se modificó: no hubo push, y `develop` local quedó como estaba.

**Merge con `origin/develop`:** sin conflictos. Los dos lados tocaban seis archivos:
`.env.example`, `accounts/rbac.py`, `accounts/rbac_registry.py`, `sales/serializers.py`,
`config/settings.py` y `config/urls.py`.

**Dependencias de develop que usa el incremento:**
- **Permisos por persona** (`accounts/member_permissions.py`, migración `accounts.0037`): los
  permisos efectivos (`membership_effective_permissions`) aplican el rol, los cambios del rol en
  el negocio y los permisos individuales. `emit_dev_invoices` pasa por ahí. Un permiso quitado a
  una persona se respeta en el request **y** al ejecutar.
- **Migraciones fiscales** `0001`–`0006`: dependen de `business.0028`, `catalog.0004` y
  `sales.0010`, todas presentes en develop.
- **Celery** (ya configurado en develop): una tarea opcional. Solo se agenda con el
  interruptor encendido.

## 2. Permisos

- **`emit_dev_invoices`** (nuevo, servicio gestión):
  - por defecto, owner y admin; el manager no lo tiene;
  - exige el entitlement `gestion.invoices`;
  - se puede quitar por persona.
- **Autorizar y solicitar emisión exigen los dos** permisos, `issue_invoices` y
  `emit_dev_invoices` (`fiscal/permissions.py::HasAllPermissions`). Quitar cualquiera de los dos
  a una persona la bloquea.
- **`emit_dev_invoices` no habilita producción.** Además del permiso, cada acción exige:
  - el negocio en ambiente DEV;
  - DEBUG;
  - `FISCAL_DEV_EMISSION_ENABLED`;
  - una autorización DEV (con restricción CHECK `environment = 'dev'` en la base);
  - `dispatch` con `ENABLED_ENVIRONMENTS = {DEV}`.
- **Al ejecutar**, el proceso aparte vuelve a evaluar los permisos efectivos de quien pidió. Si
  ya no los tiene, la solicitud queda `blocked` / `requester_not_allowed` sin llamada.
- **Todo se filtra por `request.business`.** Un recurso de otro negocio responde 404.

## 3. Contrato de endpoints

Base `/api/v1/fiscal/`.

Todas las rutas exigen:
- usuario autenticado;
- membresía del negocio activo (cookie `bid`);
- entitlement `gestion.invoices`.

Los errores de operación tienen la forma `{code, codes[], message}`.

### 3.1 `POST sales/<sale_id>/prepare-invoice/` (existente, ampliado)

- **Permiso:** `issue_invoices`.
- **Cuerpo:** `{payment_condition, point_of_sale_id?}`.
- **201:**
  - lo que ya devolvía (`prepared`, `voucher_type`, `calculation`, `blocking`, `warnings`,
    `voucher`, `send_blockers`);
  - más `dev_emission_available: bool` y `review` (el paquete de 3.3).
- **422:** no se pudo preparar (`blocking`).

### 3.2 `GET vouchers/<voucher_id>/`: detalle e historial

- **Permiso:** `view_invoices`.

```json
{
  "voucher": {"id", "sale", "kind", "voucher_type", "status", "status_label", "point_of_sale_number",
              "external_reference", "number", "cae", "cae_due_date", "fiscal_validity",
              "fiscal_validity_label", "payment_condition", "net_total", "vat_total", "total",
              "sale_total", "dispatch_environment", "dispatch_count", "last_dispatch_at",
              "review_reason", "discard_reason", "discarded_at", "superseded_by", "created_at", "updated_at"},
  "supersedes": ["<id>"],
  "reconciliation": {"auto_count", "auto_max", "next_at", "manual_requested_at", "last_at"},
  "authorization": null | {"id", "environment", "request_sha256", "total", "voucher_type",
                           "point_of_sale_number", "billing_scope", "confirmations": {...4},
                           "note", "authorized_by", "authorized_at", "expires_at", "consumed_at"},
  "emission_requests": [<3.6>],
  "attempts": [{"id", "operation", "environment", "outcome", "http_status", "duration_ms",
                "error_detail", "created_at",
                "provider": {...}}],
  "webhook_events": [{"event", "resource", "attempt_number", "deliveries", "received_at", "last_received_at"}]
}
```

**Saneado:**
- nunca se devuelve `request_redacted`, el cuerpo crudo de la respuesta ni el `payload` o
  `raw_excerpt` de un webhook;
- `provider` es una selección de campos:
  - en el envío: `error`, `rta`, `comprobante_nro`, `comprobante_tipo`, `observaciones`,
    `errors[]` y `reference_echoed`;
  - en la conciliación: `matches[]` con `status`, `voucher_type`, `point_of_sale`, `number`,
    `total` y `cae_present`, más `errors[]`.
- Los textos se recortan a 300 caracteres.

### 3.3 `GET vouchers/<voucher_id>/review/`: paquete de revisión

- **Permiso:** `issue_invoices`.

```json
{"voucher": {...}, "environment": "dev", "simulated": true,
 "fiscal_validity_notice": "Simulado (API DEV): sin validez fiscal",
 "request": {"cliente": {...}, "comprobante": {..., "numero": 0, "external_reference": "MR-…"}},
 "request_sha256": "<64 hex>", "calculation": {...},
 "rules": {"payment_due_date", "billing_scope", "billing_period"},
 "presend_issues": [], "send_blockers": [{"code": "emission_not_implemented", ...}],
 "dev_emission_available": true, "required_confirmations": ["plan_api_dev_confirmed", ...]}
```

- `request` es el pedido definitivo **sin credenciales**: se agregan solo dentro de `dispatch`.
- `presend_issues` y `send_blockers` se calculan en el momento, solo para un borrador.
- `emission_not_implemented` siempre figura: solo la levanta la autorización DEV.

### 3.4 `POST vouchers/<voucher_id>/dev-authorization/` (solo DEBUG)

- **Permisos:** `issue_invoices` **y** `emit_dev_invoices`.
- **Cuerpo:**

  ```json
  {"request_sha256": "<del paquete revisado>", "plan_api_dev_confirmed": true, "arca_not_linked_confirmed": true,
   "responsable_inscripto_confirmed": true, "billing_scope_confirmed": true, "note": "opcional"}
  ```

| Respuesta | Cuándo |
|---|---|
| **201** | Autorización creada (3.2, `authorization`). Vence en 2 h y es de un solo uso. |
| **400** | Falta una confirmación o el hash no tiene formato válido. |
| **409** `request_changed` | El pedido cambió desde la revisión: volver a revisar. |
| **409** `authorization_exists` | El borrador ya tiene una autorización: preparar otro. |
| **409** `dev_emission_unavailable` | No es DEV o el interruptor está apagado. |
| **409** `emission_blocked` | Falló la comprobación previa o la puerta, con sus `codes`. |

### 3.5 `POST vouchers/<voucher_id>/dev-emission-requests/` (solo DEBUG)

- **Permisos:** `issue_invoices` **y** `emit_dev_invoices`.
- **Cabecera:** `Idempotency-Key`, de 8 a 128 caracteres `[A-Za-z0-9_-]`. La pantalla genera
  una por intención de emitir y la reutiliza en los reintentos.
- **Cuerpo:** `{"authorization_id": "<uuid>"}`.

| Respuesta | Cuándo |
|---|---|
| **202** | Solicitud registrada (`pending`). **No llama al proveedor.** |
| **200** | Misma clave, mismo comprobante y misma autorización: la misma solicitud (doble clic, reintento HTTP). |
| **400** `idempotency_key_invalid` | La clave falta o no tiene formato válido. |
| **409** `idempotency_key_reused` | La clave ya se usó para otra solicitud. |
| **409** `emission_already_requested` | Ya hay una solicitud no bloqueada para este comprobante. |
| **409** `emission_blocked` | La autorización no sirve: `authorization_missing`, `_consumed`, `_expired`, `_request_changed`, `_not_dev`, `dev_emission_switch_off` o `voucher_not_sendable`. |

### 3.6 `GET dev-emission-requests/<request_id>/` (solo DEBUG)

- **Permiso:** `view_invoices`.

```json
{"id", "voucher", "authorization", "status": "pending|processing|completed|blocked|interrupted",
 "status_label", "requested_by", "created_at", "claimed_at", "finished_at",
 "result_status": "<estado del comprobante al terminar>", "result_codes": [], "attempt": "<id>|null"}
```

### 3.7 `POST vouchers/<voucher_id>/reconcile/` (solo DEBUG)

- **Permiso:** `issue_invoices`.
- Válido para comprobantes `queued`, `uncertain` o `review` enviados en DEV.

| Respuesta | Cuándo |
|---|---|
| **202** | Conciliación pedida: `{"auto_count", "auto_max", "next_at", "manual_requested_at", "last_at"}`. La hace el proceso aparte. |
| **409** `not_reconcilable` | El comprobante está en otro estado. |
| **409** `environment_not_dev` | El envío no fue en DEV. |
| **429** `reconcile_too_soon` | Hubo una conciliación hace menos de 1 minuto o ya hay una pedida. |

Conciliar **nunca reenvía**, tampoco con la automática agotada o en revisión.

## 4. Proceso aparte

`python manage.py fiscal_dev_worker [--once] [--interval 15]` (exige DEBUG). La tarea de Celery
`fiscal.process_dev_queue` hace lo mismo; se agenda cada 30 s solo con el interruptor encendido.
Pueden correr varias instancias a la vez.

Cada pasada (`dev_operations.process_dev_queue`) hace tres cosas.

**1. Recupera procesos caídos.**
- Un comprobante en `sending` con más de 5 minutos pasa a `uncertain` y se programa su
  conciliación.
- Una solicitud en `processing` con más de 6 minutos:
  - Si la autorización sigue sin consumir y `dispatch_count = 0`, es seguro que no hubo
    llamada, porque los dos cambian en la misma transacción que confirma `sending`, antes de la
    red. Vuelve a `pending`, hasta 3 veces.
  - Si no, queda `interrupted` y **no se repite**.

**2. Ejecuta solicitudes pendientes.**
- Las toma con `SELECT … FOR UPDATE SKIP LOCKED`, de a una.
- Vuelve a evaluar los permisos de quien pidió.
- Llama a `emission.dispatch` con el sender DEV real: una llamada, timeout de 30 s, sin
  reintentos.
- Un bloqueo previo a la red deja la solicitud `blocked`, con la autorización sin consumir.
- Un error desconocido deja la solicitud `processing`; la recuperación decide con el estado
  persistido.

**3. Concilia.**
- **Automática** para `queued` y `uncertain`: esperas de 1, 2, 5, 10 y 30 minutos, es decir,
  como máximo 5 consultas.
- **Al agotarse sin resolver:** `review`, con `review_reason = reconcile_exhausted`. El punto de
  venta sigue ocupado y no hay reenvío.
- **Exclusión:** un `UPDATE` condicional sobre `reconcile_claimed_until` impide que dos procesos
  concilien el mismo comprobante a la vez.
- **Manual:** la pide el endpoint 3.7 y no suma consultas automáticas.
- **Webhook** `emitido` o `error`: solo adelanta la próxima conciliación automática si quedan
  consultas. No cambia el estado.

El trabajo pendiente vive en PostgreSQL (`DevEmissionRequest` y los campos de conciliación del
comprobante). Celery o Redis solo despiertan al proceso.

**Restricciones únicas** de `DevEmissionRequest`:
- `(business, idempotency_key)`;
- una solicitud no bloqueada por comprobante;
- una solicitud no bloqueada por autorización.

Se suman a las que ya existían: un comprobante pendiente por punto de venta y una factura activa
por venta.

## 5. Pruebas

`apps/fiscal/tests/test_dev_operations.py`, contra el proveedor falso HTTPS en `127.0.0.1`. Usa
una CA efímera y el transporte real; la CA de prueba solo se acepta con DEBUG
(`FISCAL_DEV_PROVIDER_CA_FILE`). El proveedor falso cuenta las llamadas, que es lo que verifican
las pruebas de «nunca reenvía».

| Caso | Prueba | Resultado verificado |
|---|---|---|
| Flujo completo por la API | `test_full_flow_prepare_review_authorize_request_worker_reconcile` | El request web no llama. El proceso hace 1 envío; la conciliación llega al 2.º minuto → `issued` simulado. El historial queda saneado y no aparece ninguna credencial en las respuestas. |
| Permisos por rol | `test_permissions_by_role_and_individual_restrictions` | El cajero y el manager reciben 403 al autorizar y al solicitar, y 200 al ver el detalle. |
| Restricciones individuales | (misma) | Un admin sin `emit_dev_invoices`, o sin `issue_invoices`, recibe 403. |
| Permiso quitado antes de ejecutar | `test_permission_revoked_before_execution_blocks_without_call` | La solicitud queda `blocked` / `requester_not_allowed`, con 0 llamadas. |
| Aislamiento entre negocios | `test_business_isolation` | Todas las rutas sobre recursos ajenos dan 404. Una autorización ajena no sirve. |
| Producción e interruptor | `test_production_and_switch_off_never_emit`, `…_changed_to_prod_after_request…`, `…switch_turned_off_after_request…` | 409 en la API, o `blocked` en el proceso. 0 llamadas; la autorización queda sin consumir. |
| Sin DEBUG | `test_dev_routes_answer_404_without_debug` | Las rutas DEV dan 404 y el detalle sigue disponible. |
| Hash y confirmaciones | `test_authorization_requires_current_hash_and_all_confirmations` | `request_changed`, 400 si falta una confirmación, `authorization_exists`. |
| Doble clic con la misma clave | `test_double_click_same_key…` y `test_simultaneous_double_click_same_key` (hilos) | Una sola solicitud y 1 llamada. |
| Otra clave, mismo comprobante | `test_simultaneous_requests_for_same_voucher_with_different_keys` (hilos) | Una se registra; la otra recibe `Conflict`. |
| Clave inválida o reutilizada | `test_idempotency_key_required_and_not_reusable_for_another_voucher` | 400 / 409. |
| Concurrencia de procesos | `test_two_workers_never_send_the_same_request_twice` (3 hilos) | `claim_count = 1`, 1 llamada. |
| Dos comprobantes del mismo PDV | `test_two_requests_same_point_of_sale_one_call` (hilos) | Uno completa; el otro queda `blocked` / `point_of_sale_busy`. 1 llamada. |
| Rechazo con HTTP 200 | `test_rejection_with_http_200_is_final_and_never_resent` | `rejected` y errores del proveedor en el historial. Sin conciliación ni reenvío; una nueva solicitud da 409. |
| Timeout | `test_timeout_is_uncertain_then_reconciled_without_resending` | `uncertain`; conciliado → `issued`. 1 envío. |
| Timeout sin resultado | `test_timeout_and_not_found_goes_to_review_never_resend` | `review`. Las pasadas siguientes no consultan ni envían. |
| Aceptación ambigua o error HTTP | `test_ambiguous_acceptance_and_http_errors_are_not_resent` | Sin eco de la referencia → `review`; 500 o respuesta ilegible → `uncertain`. 1 envío cada uno. |
| Conciliación acotada | `test_reconcile_is_bounded_ends_in_review_and_manual_does_not_resend` | 5 consultas y después `review` (`reconcile_exhausted`). La manual da 202 y luego 429. No hay reenvío y un comprobante nuevo del mismo PDV no se puede autorizar. |
| Conciliación concurrente | `test_concurrent_reconcile_runs_one_query` (hilos) | 1 consulta. |
| Caída del proceso después del envío | `test_crash_after_send_never_repeats_and_reconciles` | `sending` → `uncertain`; solicitud `interrupted`. Conciliado → `issued`. 1 envío. |
| Caída antes del envío | `test_crash_before_send_is_safely_requeued_and_sent_once` | Vuelve a `pending` (`claim_count = 2`) y sale una sola vez. |
| Webhooks duplicados o fuera de orden | `test_webhooks_duplicated_or_out_of_order_only_bring_reconcile_forward` | Se guardan con `deliveries`; el estado no cambia; la conciliación se adelanta. Un webhook tardío no reprograma nada. |
| CA de prueba sin DEBUG | `TransportCaFileTests` | Se ignora. |

## 7. Resultados

- `apps.fiscal`: **170 pruebas OK**, las 145 anteriores más las 25 nuevas. Corrida sobre la rama
  ya mezclada con `origin/develop`.
- `apps.accounts` + `apps.leads` (afectadas por el permiso nuevo): 2391 pruebas, **43 fallan, las
  mismas 43 que en `origin/develop` (11bbcfe) sin cambios**. Se compararon una por una corriendo
  los seis módulos afectados sobre develop puro. Los motivos son ajenos a fiscal: límite de 2
  usuarios del plan, falta de suscripción activa, `FieldError 'membership'` y respuestas 403 en
  `test_employees`. Ninguna falla nueva.
- `makemigrations --check`: sin cambios pendientes. Migración nueva: `fiscal.0006`.
- Nota de entorno: esas suites necesitan un Redis alcanzable. Sin él, cada email encolado espera
  unos 80 s reintentando. Se usó un Redis local descartable (`REDIS_URL` y `CELERY_BROKER_URL`).
- No se hizo ninguna llamada a TusFacturasAPP ni se publicó nada.

## 8. Pendientes concretos para conectar la pantalla

1. **Flujo en el detalle de la venta:**
   - «Preparar» → `prepare-invoice`;
   - mostrar `review`, con importe, receptor, reglas y la marca «Simulado (API DEV): sin validez
     fiscal»;
   - las cuatro casillas → `dev-authorization`, con el `request_sha256` mostrado;
   - «Emitir» → `dev-emission-requests`, con una `Idempotency-Key` generada una vez por
     intención (`crypto.randomUUID()`) y reutilizada en los reintentos del mismo clic.
2. **Seguimiento:**
   - sondear `dev-emission-requests/<id>/` mientras esté `pending` o `processing`, y después
     `vouchers/<id>/`;
   - intervalo sugerido de 5 s, con un máximo; no hay push.
3. **Estados y mensajes:**
   - el texto de cada `code` de 409, 400 y 429 (§3);
   - en `uncertain` y `review`, un aviso de revisión manual, **sin botón de reenvío**, y solo
     «Conciliar» (3.7);
   - en `rejected`, los `provider.errors` del intento y «Preparar otro comprobante».
4. **Mostrar u ocultar acciones:** según los permisos que ya expone la sesión (`issue_invoices`,
   `emit_dev_invoices`) y `dev_emission_available`. El servidor igual decide, y con DEBUG=False
   las rutas DEV dan 404.
5. **Historial:** línea de tiempo con `attempts`, `webhook_events`, `emission_requests`,
   `authorization` y el borrador reemplazado o descartado.
6. **Proceso en el ambiente donde se pruebe la pantalla:** correr
   `python manage.py fiscal_dev_worker`, o Celery beat con el interruptor encendido. Sin él, las
   solicitudes quedan `pending`; la pantalla debería avisarlo si una sigue `pending` más de un
   minuto.
7. **Textos del permiso:** el editor de permisos por persona ya lista `emit_dev_invoices` desde
   el registro. Falta revisar el texto con negocio.
8. **Decisiones abiertas** (no bloquean la pantalla DEV):
   - si `emit_dev_invoices` debe poder **otorgarse** por persona a roles sin él (hoy sí, como
     cualquier capacidad del registro, y sigue exigiendo `issue_invoices`);
   - los tiempos de espera de la conciliación y el máximo de 5 consultas;
   - la regla real del período facturado y del vencimiento (fuera de DEV).
