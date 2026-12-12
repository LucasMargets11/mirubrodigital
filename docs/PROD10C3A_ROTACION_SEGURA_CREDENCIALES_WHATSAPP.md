# PROD-10C3A — Rotación segura de credenciales WhatsApp

Fecha: 2026-11-29. Rama `feat/recepcionista`, base `1b06cc4`. Bot sin cambios (`de7e932`).
Solo backend de Mi Rubro. Sin modelos, migraciones, dependencias, frontend, llamadas reales a Meta ni despliegue.

## 1. Contrato HTTP

`POST /api/v1/platform-admin/clients/{business_id}/whatsapp-connections/authorizations/{authorization_id}/rotate/`

- **Acceso:** solo superadmin. Operations, otros roles y comercios reciben 403.
- **Throttle:** el de las operaciones externas (`admin_whatsapp_link`). Siempre con `Cache-Control: no-store`.
- **Body exacto:** `{"access_token", "reason"}`. Cualquier otro campo da `400 unexpected_fields`, nunca con valores.
- **Autorización:** se resuelve solo entre las **propias del comercio de la ruta**.
  - Las de otro comercio, las de plataforma (sin dueño) y las inexistentes dan `404 authorization_not_found`, sin distinguir.
- **Respuesta 200:**

```json
{"contract_version": 1, "business_id": 12, "outcome": "rotated", "authorization_id": "…",
 "automatic_attention_enabled": false, "evaluated_at": "…", "channels": [ "…filas del GET…" ]}
```

- **Errores:** `{code, detail, field, retryable}`, con la tabla de 10C1/10C2.
  - 404 `authorization_not_found`.
  - 409:
    - `whatsapp_authorization_revoked`, `authorization_without_active_channels`, `whatsapp_waba_missing`.
    - `automatic_attention_must_be_paused`.
    - `channel_changed_concurrently` (retryable).
  - 422: `phone_platform_not_supported`, `whatsapp_authorization_expired` y las negativas de Meta.
  - 503/502: Meta.

## 2. Servicios reutilizados

- **Rotación:** `rotate_whatsapp_authorization` (04B).
  - Misma fila y mismo `authorization_id`.
  - Token cifrado reemplazado con el cifrado existente.
  - `status=active`, lo que recupera autorizaciones vencidas o inválidas.
  - Las revocadas se rechazan antes.
  - Mantiene su auditoría `WHATSAPP_AUTHORIZATION_ROTATED` con `meta_revocation: not_performed`.
- **Verificación:** `verify_whatsapp_resources` y `_require_cloud_api`, una vez por canal activo.
- **Evidencia y helpers:** `_evidence` (con `operation: "rotate"`), `_effective_expiry`, `channel_meta_verification`, `_locked_authorization`, `_attention_enabled`.
- **Resto:** `record_platform_action`, la fila del GET y el parser estricto de body de 10C1 (ahora recibe la lista de campos).
- **Nuevo:**
  - `rotate_verified_whatsapp_authorization` en `services/whatsapp_verification.py`.
  - La vista y la URL.
  - La acción de auditoría `WHATSAPP_AUTHORIZATION_ROTATION_VERIFIED`, con motivo, canales, WABAs y vencimientos antes y después.

## 3. Autorizaciones compartidas

- Se verifican **todos los canales activos** que usan la autorización, cada uno con su WABA y su número:
  - Token válido de nuestra app, permisos y alcance (`target_ids`) sobre cada WABA.
  - Número dentro de su WABA, Cloud API, token y acceso a datos vigentes.
- **Si un solo canal falla, no se rota nada:** ni token, ni estado, ni vencimiento, ni evidencia.
- **Vencimiento efectivo:** el menor informado. `None` si Meta no informa ninguno.
- **Canales inactivos con esa autorización:** no se verifican. Su evidencia queda invalidada automáticamente, porque cambió la versión de la autorización.
- **Sin canales activos:** `409 authorization_without_active_channels`, porque no hay recursos contra los cuales verificar.

## 4. Seguridad operativa

- **Atención pausada:**
  - Se exige antes de verificar y otra vez bajo lock, incluso cuando la rotación recupera un canal inoperativo.
  - Nunca se pausa ni se habilita automáticamente.
- **Sin efectos externos:** no se tocan suscripciones de webhook, PIN, configuración del agente, canales, instancias, conversaciones ni historial.
- **Sin revocación ante Meta:** no revoca el token anterior. Queda válido allá hasta que el cliente lo revoque.
- **Ante cualquier error la credencial anterior queda íntegra:** negativo, transitorio, de un solo canal, de concurrencia o de auditoría.
- **Secretos:** el token va solo en el body. Nunca se devuelve ni se registra; los tests lo comprueban en respuestas, errores, logs y auditoría.

## 5. Concurrencia y evidencia

- Ninguna llamada a Meta ocurre dentro de una transacción.
- **Foto previa:** `updated_at` y estado de la autorización, y el conjunto de canales activos (id, negocio, WABA y número).
- **Transacción única:**
  - Orden de locks de 10C1/10C1.1: Business `NO KEY UPDATE` → config (revalida la pausa) → autorización → canales.
  - Revalidación de la foto: si cambió la autorización (otra rotación, revocación, invalidación) o sus canales (alta, baja, cambio de WABA o número), `channel_changed_concurrently` sin escrituras.
  - Rotación, evidencia nueva por canal ligada a la nueva versión y auditoría estricta. Una falla revierte todo, también la auditoría de la rotación.
- **Rotaciones concurrentes:** test real con hilos. Gana la primera; la segunda recibe `channel_changed_concurrently` y su token no se guarda.
- **Entrega al bot:** el GET HMAC existente (04C) entrega el token nuevo y su vencimiento sin cambios.

## 6. Tests

`apps/leads/tests/test_whatsapp_rotation_10c3a.py`: 17 tests.

- **Rotación:** válida; recuperación de inválida y de vencida; revocada sin llamar a Meta.
- **Autorización compartida:** 2 canales en 2 WABAs, 6 lecturas a Meta. Válido para un canal y no para otro, por número o por alcance: todo intacto.
- **Errores que conservan la credencial:** negativos, transitorio, otra app y permisos.
- **Aislamiento:** entre comercios y contra autorizaciones de plataforma o inexistentes.
- **Atención y canales:** atención habilitada bloquea incluso la recuperación; sin canales activos.
- **Acceso y body:** permisos, body estricto y token mal formado sin eco.
- **Secretos y entrega:** logs sin secretos; entrega por HMAC.
- **Atomicidad:** rollback ante falla de auditoría; cambio de canal y cambio de autorización durante la verificación; evidencia de canal inactivo invalidada.
- **Concurrencia:** rotaciones concurrentes.
- **Mutación de control:** sin la revalidación del conjunto de canales, el test de cambio de canal falla.

## 7. Riesgos

- **Token anterior vivo en Meta:** no se revoca allá. Queda documentado en la auditoría (`meta_revocation: not_performed`).
- **Canales inactivos sin verificar:** al reactivarse en el futuro necesitarían reverificación (10C2).
- **Sin validación real (sandbox 10E):** los mismos supuestos de 10B1 sobre `debug_token`.
- **Costo con muchos canales:** una autorización compartida por muchos canales hace 3 lecturas por canal. Queda acotado por el throttle; no hay caché por WABA, a propósito.

## 8. Regresiones y HEAD

- Concurrentes repetidos **3 veces OK**, 17 tests por corrida:
  - Rotación 10C3A.
  - Operaciones 10C2.
  - Autorización IA vs atención 10C1.1.
  - Vinculación vs atención 10C1.
  - Carreras de vinculación 10B2.
- `apps.leads` completo: **1087/1087 OK**. Incluye las autorizaciones 04B, la entrega 04C, las conexiones 08E1, el cliente Graph 10B1, la vinculación 10B2/10C1, la reverificación y suscripción 10C2, la configuración y la atención 09C1.
- `manage.py check`: sin problemas.
- `makemigrations --check`: sin cambios.
- HEAD final: el commit de este reporte en `origin/feat/recepcionista`.
