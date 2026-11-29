# PROD-10C3B — Revocación de autorizaciones y desactivación de canales WhatsApp

Fecha: 2026-11-29. Rama `feat/recepcionista`, base `452b24f`. Bot sin cambios (`de7e932`).
Solo backend de Mi Rubro. Sin modelos, migraciones, dependencias, frontend, llamadas a Meta ni despliegue.

## 1. Contratos HTTP

```
POST /api/v1/platform-admin/clients/{business_id}/whatsapp-connections/authorizations/{authorization_id}/revoke/
POST /api/v1/platform-admin/clients/{business_id}/whatsapp-connections/{channel_id}/deactivate/
```

- **Acceso y forma:**
  - Solo superadmin. Operations, otros roles y comercios reciben 403.
  - Body exacto `{"reason"}`, de 1 a 255 caracteres.
  - Siempre con `Cache-Control: no-store`. Sin throttle de operaciones externas, porque no llaman a Meta.
- **Resolución:**
  - La autorización se busca solo entre las propias del comercio de la ruta. Las de otro comercio, las de plataforma y las inexistentes dan `404 authorization_not_found`.
  - El canal se busca solo dentro del comercio. Si no, `404 channel_not_found`.
- **Respuestas 200**, con la misma fila del GET en `channels`:

```json
{"contract_version": 1, "business_id": 12, "evaluated_at": "…",
 "outcome": "revoked" | "already_revoked", "changed": true, "authorization_id": "…",
 "revocation": {"scope": "local", "meta_revocation": "not_performed"},
 "channels": [ "…todos los canales del comercio con esa autorización…" ]}

{"…", "outcome": "deactivated" | "already_inactive", "changed": true, "channel_id": "…",
 "effects": {"credential_delivery": "blocked", "authorization_revoked": false, "meta_webhook_unsubscribed": false},
 "channels": [ "…el canal…" ]}
```

- **Errores:** `{code, detail, field, retryable}`, la misma tabla de 10C1–10C3A.

## 2. Componentes reutilizados

- **Revocación:** `revoke_whatsapp_authorization` (04B).
  - Recibe un `reason` opcional que solo va a su auditoría existente `WHATSAPP_AUTHORIZATION_REVOKED`. Así hay una sola fila de auditoría, sin duplicar.
  - Ya era idempotente.
- **Desactivación:** `AgentChannel.is_active` + `deactivated_at`, campos y constraint existentes. Se audita como `WHATSAPP_CHANNEL_DEACTIVATED`.
- **Bloqueo:** `channel_credential_problem` para revocadas o canales inactivos, y `resolve_channel_by_phone` (04C), que resuelve solo canales activos. No hace falta una regla nueva de bloqueo.
- **Resto:** los locks, `record_platform_action`, la fila del GET, el parser estricto de body, `_service_error`, `_require_superadmin` y `_clean_reason`.
- **Nuevo:**
  - `services/whatsapp_restrictions.py`.
  - `admin_restrictive_business`.
  - Las dos vistas y URLs.
  - La regla de números históricos (§4).

## 3. Efectos operativos y seguridad

- **Revocación:**
  - Es **local y terminal**: no revoca tokens ni permisos en Meta, y nada la reactiva, ni rotar (409) ni revincular el número (409).
  - Bloquea la entrega a **todos** los canales que la usan. El GET HMAC responde `403 whatsapp_authorization_revoked`.
  - Conserva la autorización (token cifrado y `revoked_at`), sus canales e historial.
  - La evidencia de Meta deja de ser vigente.
- **Desactivación:**
  - Bloquea solo ese canal: el GET HMAC responde `403 channel_disabled`.
  - No revoca la autorización, aunque sea compartida. Los otros canales siguen entregando.
  - Conserva la autorización, la WABA, el número, la instancia, las conversaciones y el historial.
  - No desuscribe webhooks.
- **Idempotencia:** `already_revoked` / `already_inactive` (`changed: false`), sin escrituras ni auditoría nueva.
- **Emergencia:**
  - Las dos funcionan con la atención automática habilitada, sin tocarla.
  - Funcionan también con la Recepcionista suspendida, vencida o cancelada.
  - El gate `admin_restrictive_business` exige solo un cliente HQ, y las operaciones actúan únicamente sobre recursos propios.
  - Vincular, rotar, reverificar, suscribir, habilitar y el GET siguen con `admin_reception_business`, sin cambios.
- **Secretos:** ninguna respuesta, log ni auditoría incluye tokens ni valores cifrados. Los tests lo comprueban.

## 4. Números históricos

- **Brecha encontrada:**
  - `link_whatsapp_channel` solo miraba canales **activos**.
  - Después de desactivar un número, otro comercio podía vincularlo: una reasignación implícita.
  - El mismo comercio podía crear una conexión nueva y eludir la desactivación o revocación.
- **Regla nueva (`_require_no_history`):**
  - Si el número tiene algún canal histórico (inactivo) y ninguno activo, la vinculación se rechaza para **cualquier** comercio, con el mismo `phone_number_unavailable`, que no revela historia ni dueño.
  - Se aplica antes de Meta y otra vez bajo lock.
- La recuperación queda para una operación explícita futura. No se implementa reactivación, transferencia ni reasignación.
- `provision_agent` (shell, 04B) conserva su comportamiento.

## 5. Concurrencia

- **Orden de locks:** Business `NO KEY UPDATE` → autorización → canal, el de 10C1–10C3A. Modificación y auditoría van en la misma transacción. Un test de rollback lo comprueba en ambas operaciones.
- **Reverificación en curso** (10C2):
  - Su revalidación bajo lock detecta `updated_at` cambiado, por la revocación, o el canal inactivo, por la desactivación.
  - Aborta con `channel_changed_concurrently` sin restaurar evidencia.
  - Una evidencia escrita antes de la revocación deja de ser vigente igual.
- **Rotación en curso** (10C3A): aborta si cambió la autorización o el conjunto de canales activos. El token anterior queda.
- **Vinculación en curso:** la regla de historia se revalida bajo lock.
- **Tests con hilos:** revocación primero vs reverificación, reverificación primero vs revocación, y desactivación primero vs reverificación. Siempre en estado consistente.
- **Limitación documentada:** una solicitud del bot que **ya obtuvo** la credencial antes de la revocación o desactivación puede seguir usándola. Puede ser un envío en curso, o una caché o reintento del lado del bot. Mi Rubro no puede retirarla, y el token sigue válido en Meta hasta que el cliente lo revoque allá. A partir de la confirmación, ninguna entrega nueva se concede.

## 6. Tests

`apps/leads/tests/test_whatsapp_restrictions_10c3b.py`: 24 tests sobre PostgreSQL descartable.

- **Revocación:** local, de todos los canales, con historial conservado y entrega HMAC bloqueada; idempotente y terminal (rotar y revincular fallan); aislamiento, plataforma e inexistente.
- **Desactivación:** individual (el otro canal sigue entregando); idempotente; aislamiento; un canal desactivado no se reverifica.
- **Seguridad operativa:**
  - Atención habilitada, intacta.
  - Recepcionista suspendida o cancelada (y el GET sigue con su gate).
  - Sucursal o cliente inexistente.
  - Permisos de operations, support y comercio.
  - Body estricto.
  - Logs y auditoría sin secretos.
- **Números históricos:** no se reasignan ni se revinculan; el endpoint de vincular no revela historia; la regla actúa bajo lock aunque la historia aparezca durante Meta.
- **Carreras y atomicidad:** reverificación y rotación en curso abortan; rollback por falla de auditoría en revocar y desactivar.
- **Concurrencia real:** 3 tests con hilos.
- **Mutaciones de control:**
  - Sin la regla de historia, fallan los tests de reasignación y del endpoint.
  - Sin la comprobación bajo lock, falla el test de historia durante Meta. En la primera versión ese test pasaba igual; lo reescribí para que la ejercite de verdad.

## 7. Riesgos

- **Bot con credencial ya entregada:** ver §5. Mitigación completa: revocar también en Meta, del lado del cliente.
- **Webhooks:** la desactivación no desuscribe. Los mensajes del número siguen llegando al bot, que los rechaza por canal inactivo.
- **Números con historia quedan bloqueados para vincular** hasta que exista la recuperación explícita. Es un cambio de comportamiento, intencional.
- **Gate de emergencia:** cualquier cliente HQ, incluso sin Recepcionista, puede ser objetivo de las dos operaciones restrictivas. Están limitadas a sus propios recursos y a superadmin.

## 8. Regresiones y HEAD

- Concurrentes repetidos **3 veces OK**, 20 tests por corrida:
  - Restricciones 10C3B.
  - Rotación 10C3A.
  - Operaciones 10C2.
  - Autorización IA vs atención 10C1.1.
  - Vinculación vs atención 10C1.
  - Carreras de vinculación 10B2.
- `apps.leads` completo: **1111/1111 OK**. Incluye las autorizaciones 04B, la entrega 04C, las conexiones 08E1, el cliente Graph 10B1, la vinculación 10B2/10C1, las operaciones 10C2/10C3A, la configuración y la atención 09C1.
- `manage.py check`: sin problemas.
- `makemigrations --check`: sin cambios.
- HEAD final: el commit de este reporte en `origin/feat/recepcionista`.
