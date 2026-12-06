# PROD-10C2 — Reverificación de recursos y suscripción de webhooks WhatsApp

Fecha: 2026-11-29. Rama `feat/recepcionista`, base `77e5381`. Bot sin cambios (`de7e932`).
Solo backend de Mi Rubro. Sin modelos, migraciones, dependencias, frontend, llamadas reales a Meta ni despliegue.

## 1. Contratos HTTP

```
POST /api/v1/platform-admin/clients/{business_id}/whatsapp-connections/{channel_id}/verify/
POST /api/v1/platform-admin/clients/{business_id}/whatsapp-connections/{channel_id}/subscribe-webhook/
```

- **Acceso:** solo superadmin. Operations, otros roles y comercios reciben 403.
- **Throttle:** el mismo de vincular (`admin_whatsapp_link`, por usuario). Siempre con `Cache-Control: no-store`.
- **Body vacío:** la credencial es siempre la guardada y nunca se pide el token. Cualquier campo da `400 unexpected_fields`.
- **Canal:** se resuelve dentro del Business de la ruta. Si es de otro cliente o no existe, `404 channel_not_found`.
- **Respuesta 200:** `{contract_version, business_id, outcome, automatic_attention_enabled, evaluated_at, channel}`.
  - `channel` es la misma fila del GET (`admin_whatsapp_channel`).
  - `outcome`: `verified` | `subscribed` | `already_subscribed`.
- **Errores:** `{code, detail, field: null, retryable}`, con el mismo mapeo de 10C1 (función compartida `_service_error`).

| HTTP | Códigos nuevos o relevantes |
|---|---|
| 404 | `client_not_found`, `channel_not_found` |
| 409 | `whatsapp_authorization_revoked`/`_invalid`/`_missing`, `channel_not_active`, `platform_authorization_not_supported`, `agent_instance_disabled` (suscripción), `automatic_attention_must_be_paused`, `webhook_override_configured`, `waba_shared_with_other_client`, `channel_changed_concurrently` (retryable) |
| 422 | `whatsapp_authorization_expired`, `phone_platform_not_supported`, negativas de Meta (10B1) |
| 502 | `webhook_subscription_unconfirmed`, `webhook_subscribed_not_recorded` (retryable), `meta_invalid_response` |
| 503 | `meta_unavailable`, `meta_rate_limited` (retryable) |

El GET suma un único estado aditivo en `meta_verification`: `{"status": "rejected", "checked_at", "code"}`. También agrega `operation` (`link`, `reverify` o `subscribe_webhook`) a la evidencia `valid`.

## 2. Operaciones reutilizadas

- **Credencial guardada:** `resolve_channel_whatsapp_credential`, que descifra y aplica `channel_credential_problem`. Por eso nunca se usa una credencial revocada, inválida o vencida, y nunca se reactiva.
- **Verificación:** `verify_whatsapp_resources` y `_require_cloud_api` (10B1/10C1). No hay otro sistema de verificación.
- **Helpers de 10B2/10C1:**
  - `_evidence`, extendida con `operation` y con la suscripción confirmada.
  - `_effective_expiry`, `_attention_enabled`, `_PAUSE_REQUIRED`, `_require_superadmin`, `_eligible_business`.
- **Del ecosistema existente:**
  - `_locked_authorization` y `record_platform_action`.
  - La fila y el contrato del GET.
  - El throttle y la tabla de errores de 10C1.
- **Nuevo en el cliente Graph:**
  - `subscribe_app`: `POST /{WABA}/subscribed_apps` sin parámetros, ni override ni body, y `True` solo con `{"success": true}`.
  - Para eso, `_get` pasó a `_request(method, …)` sin cambiar el comportamiento.
- **Nuevo módulo:** `services/whatsapp_verification.py`.

## 3. Estados de verificación (los existentes, sin campos nuevos)

| Resultado de Meta | Efecto local |
|---|---|
| Válido | Evidencia nueva (`result=verified`, ligada a la versión actual). `expires_at` solo se **adelanta** si el vencimiento efectivo informado es anterior; nunca se extiende, ni con `0` |
| `debug_token` responde `is_valid=false` u otra app (negativa del cuerpo) | Autorización `invalid`, el estado existente «rechazada por Meta». El agente deja de recibir la credencial |
| Vencimiento informado por el cuerpo de `debug_token` | `expires_at` se adelanta a ahora, y la regla local la bloquea |
| Otras negativas definitivas: permisos, alcance no otorgado, número fuera de la WABA, plataforma no Cloud API, acceso denegado, recurso inexistente, token rechazado por HTTP | Solo la evidencia del canal pasa a `rejected`. La credencial no se toca |
| Transitorias o ambiguas: Meta caído, límites, respuesta inválida, alcance no verificable, configuración | Ninguna escritura. La evidencia anterior sigue igual |

- **Por qué un 190 por HTTP no invalida:** `debug_token` se llama con el app token. Un error HTTP de token puede ser de nuestra app y no de la credencial del cliente, y los códigos exactos siguen sin validar hasta el sandbox 10E. Solo el cuerpo de `debug_token`, que describe el token del cliente, justifica invalidar.
- **Las credenciales de plataforma se excluyen** (`platform_authorization_not_supported`): una negativa podría afectar a canales de otros negocios.
- **La evidencia `rejected`** se muestra mientras siga ligada a la credencial, la WABA y el número actuales. Si cambian, se muestra `invalidated`. Una verificación válida posterior la reemplaza.
- **Auditoría obligatoria de cada efecto local:** `WHATSAPP_CHANNEL_VERIFIED`, `WHATSAPP_WEBHOOK_SUBSCRIBED`, `WHATSAPP_CHANNEL_VERIFICATION_REJECTED` (con `local_effect`) y `WHATSAPP_WEBHOOK_SUBSCRIBE_UNCONFIRMED`. Las transitorias sin efecto no se auditan.

## 4. Suscripción y seguridad operativa

1. Se verifica todo como en la reverificación. Ante una falla no hay ninguna escritura externa.
2. **Si nuestra app ya está suscripta sin override:** no hay `POST` y se registra la observación como `already_subscribed`. No exige pausa.
3. **Si hay un override configurado:** `409 webhook_override_configured`. No se sobrescribe y nunca se informa la URL.
4. **Antes de una suscripción efectiva:**
   - La suscripción vale para **toda la WABA**. Se rechaza con `waba_shared_with_other_client`, sin revelar a quién, si algún canal activo de **otro** comercio tiene esa WABA registrada o un número de esa WABA, leído de Meta.
   - Los canales del mismo comercio en la misma WABA se admiten.
   - La instancia del canal debe estar habilitada.
   - La atención automática debe estar pausada (`automatic_attention_must_be_paused`). Nunca se modifica.
5. `POST subscribed_apps` y luego una **lectura posterior**. Solo se registra `subscribed` si la lectura muestra nuestra app sin override. Un `{"success": true}` sin confirmación da `webhook_subscription_unconfirmed`, auditado y retryable.
6. No se registran números, no se toca el PIN y nunca se desuscribe.

## 5. Concurrencia

- **Meta fuera de transacciones:** ninguna llamada ocurre dentro de una transacción. Un test lo comprueba en las 6 llamadas de una suscripción.
- **Orden de locks:** el registro usa el de 10C1/10C1.1, Business `NO KEY UPDATE` → config → autorización → canal.
- **Revalidación contra la foto tomada antes de Meta:** canal activo del comercio, misma autorización, mismo `updated_at`, misma WABA y mismo número. Si algo cambió (rotación, revocación, nueva vinculación): `channel_changed_concurrently`, y nada observado con la credencial anterior se escribe, ni evidencia ni negativa.
- **Habilitación de la atención:** tests con hilos en ambos órdenes, sin deadlock. Si la reverificación tiene los locks, la habilitación espera.
- **Ventana residual pausa → `POST`:**
  - Entre la comprobación de pausa y el `POST`, un superadmin podría habilitar la atención: no se mantienen locks durante Meta.
  - El registro lee la atención bajo lock y deja `automatic_attention_enabled` en la respuesta y la auditoría. No hay compensación.
  - Es una acción deliberada de otro superadmin, y cerrarla exigiría locks distribuidos, fuera de alcance.

## 6. Fallas parciales

- **Meta confirmó pero falló la escritura local** (auditoría o base, o cambió la credencial):
  - `502 webhook_subscribed_not_recorded`, retryable.
  - La evidencia anterior no cambia y no se afirma lo no registrado.
  - No se desuscribe.
  - Repetir la operación observa la suscripción (`already_subscribed`, sin `POST`) y el registro converge.
- **Error transitorio en el `POST`:** retryable, sin escrituras. La suscripción es idempotente en Meta.
- **Tres conceptos distintos:**
  - Suscripción observada: `app_subscribed_observed`.
  - Estado local: `local_status`.
  - Funcionamiento real: `external_verification.meta_connectivity`, que sigue en `unknown`.

  Nada afirma conectividad ni recepción de mensajes.

## 7. Tests

`apps/leads/tests/test_whatsapp_reverify_subscribe_10c2.py`: 36 tests con Graph simulado (GET y POST distinguidos) y PostgreSQL descartable.

| Bloque | Cubre |
|---|---|
| Reverificación | Credencial guardada sin token en URLs; vencimiento adelantado y nunca extendido; revocada, vencida e inválida sin llamar a Meta ni reactivar; `is_valid=false` y otra app → `invalid`; vencimiento del cuerpo; 190 HTTP solo `rejected`; permisos perdidos; número fuera y plataforma con recuperación; transitorias y ambiguas sin escrituras; aislamiento entre clientes; plataforma excluida; permisos y body; logs y auditoría sin secretos |
| Suscripción | Ya suscripta sin `POST` ni pausa; nueva confirmada por lectura (sin parámetros, Bearer del cliente); éxito sin confirmación (3 variantes); atención habilitada bloquea; override existente; varios canales del mismo cliente; WABA con canal ajeno (por WABA y por número); instancia deshabilitada; verificación fallida sin `POST`; falla parcial y convergencia; `POST` transitorio; habilitación durante el `POST` registrada |
| Credenciales | Rotación durante la reverificación; negativa observada con credencial vieja descartada |
| Cliente Graph | `subscribe_app` sin parámetros ni redirects, `success` estricto, validación |
| Concurrencia real | Meta fuera de transacciones; habilitación vs reverificación en ambos órdenes; rotación vs registro |

- **Mutación de control:** sin la revalidación de `updated_at`, los dos tests de carrera de credenciales fallan.
- **Regresiones:** ver §9.

## 8. Riesgos

- **Sin validación real (sandbox 10E):** el `POST subscribed_apps` (respuesta y efecto), los códigos exactos de error y si el token del cliente tiene permiso para suscribir. Lo mismo que quedaba pendiente de 10B1.
- **Invalidación con riesgo de outage:** solo se invalida con negativa del cuerpo de `debug_token`. Si Meta reportara `is_valid=false` erróneamente, el canal dejaría de operar hasta rotar.
- **Comprobación de WABA compartida:** cubre los canales locales activos de otros comercios. Un número de la WABA sin canal local no se atiende, porque el bot rechaza los pnid desconocidos.
- **Ventana residual pausa → `POST`:** ver §5.
- **Revocación del lado del cliente:** solo se detecta al reverificar. No hay reverificación periódica automática.

## 9. Regresiones y HEAD

- Concurrentes repetidos **3 veces OK**: 10C2 (hilos), 10C1.1 (autorización IA vs atención), 10C1 (vinculación vs atención) y 10B2 (carreras de vinculación). Son 16 tests por corrida.
- `apps.leads` completo: **1070/1070 OK**. Incluye la vinculación, la configuración, la atención 09C1, las credenciales 04B/04C, las conexiones 08E1 y el cliente Graph 10B1.
- `manage.py check`: sin problemas.
- `makemigrations --check`: sin cambios.
- HEAD final: ver el commit de este reporte en `origin/feat/recepcionista`.
