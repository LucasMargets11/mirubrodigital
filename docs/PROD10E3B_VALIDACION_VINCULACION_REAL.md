# PROD-10E3B — Validación de la vinculación real

Fecha: 2026-11-30. Rama `feat/recepcionista` (base `59a8d38`). Entorno aislado `mirubro-e3a`.

El administrador vinculó el número de prueba desde Platform Admin («Vincular número») al comercio 7, «Recepcionista Prueba E3A».

Esta validación fue **solo lectura**:
- Base de datos en una transacción `READ ONLY`.
- Un GET HMAC real al endpoint existente, que solo usa Redis para nonce y throttle.

No se modificaron código, credenciales ni Meta. No se suscribieron webhooks y no se activó el agente.

## 1. Método

- **Script temporal** (scratchpad, sin versionar) en un contenedor efímero de solo lectura, sobre la red `mirubro-e3a_default`. Reutiliza los servicios de dominio:
  - `channel_credential_problem`, `channel_meta_verification` y `admin_whatsapp_channel`;
  - `read_ai_usage_admission` y `resolve_ai_source`;
  - el contrato HMAC (`canonical_string`, `compute_signature`).
- **Comparación del token:** el token del comercio se comparó con el que ingresó el administrador (el del `.env` local) **solo como booleano**. La salida se bloquea si aparece el token, el App Secret, el secreto HMAC o los IDs de Meta.
- **Logs:** se revisaron los de `api`, `web` y `celery-worker` buscando el token y el App Secret, informando solo cantidades.

## 2. Resultados

| Verificación | Resultado |
|---|---|
| **Asociación exclusiva** | 1 solo canal con ese Phone Number ID en toda la base, del comercio **7**; 1 solo canal con esa WABA; el comercio 7 tiene 1 canal. Canal **activo**, WABA coincidente, instancia del agente habilitada e igual a `WHATSAPP_LINK_AGENT_INSTANCE_ID`. `channel_credential_problem = null`: entregaría su credencial |
| **Autorización** | Propia del comercio 7 (`owner_business`), `active`, no revocada y sin vencimiento informado (coherente con `expires_at=0` de Meta, que no se interpreta como ilimitado) |
| **Token cifrado** | El valor almacenado es Fernet (`gAAAAA…`), distinto del texto plano y no lo contiene. **Descifrado, coincide** con el token ingresado (booleano). Ninguna otra autorización de la base tiene el mismo token. 1 sola autorización del comercio |
| **Evidencia de Meta** | Vigente: versión 1, `result=verified`, `operation=link`, `platform_type=CLOUD_API`, `quality_rating=GREEN`. Ligada a la autorización actual (`authorization_id`). Platform Admin la muestra como `valid`. Incluye `app_subscribed` (la app central todavía no está suscrita, como se esperaba) |
| **Auditoría** | 3 eventos a la misma hora (01:25:05 UTC), todos del **superadmin** y con `business_id=7`: `WHATSAPP_AUTHORIZATION_CREATED`, `WHATSAPP_AUTHORIZATION_LINKED` y `WHATSAPP_CHANNEL_LINKED`. **Ningún detalle contiene el token**. El evento del canal registra `automatic_attention_enabled`, `scope_coverage`, `source` y `verified_at` |
| **Duplicados** | Ninguno: canal, WABA y autorización únicos |
| **Credencial vía HMAC** (`GET /api/v1/integrations/agent/channels/{pnid}/whatsapp-credential/`, firmado con la credencial del bot) | **200**, contrato v1, `business_id=7`, número y WABA coincidentes, **token entregado igual al ingresado** y `Cache-Control: no-store`. Con firma inválida: **401**, sin token en la respuesta |
| **Atención automática** | `automatic_attention_enabled=false`, configuración `ready` |
| **Cuota de IA** | Fuente `reception`: 300 incluidas, 0 usadas, 300 disponibles, `can_start_new_session=true`. Intacta |
| **Logs** | 0 apariciones del token y 0 del App Secret en los logs de API, web y worker |

**Nota de método:** el primer intento HMAC dio 401 `malformed_headers` porque el script duplicaba el prefijo `v1=` (ya lo agrega `compute_signature`). Se corrigió en el script; no es un hallazgo del producto.

## 3. Decisión

**PROD-10E3B cerrado.** La vinculación real cumple todo el contrato de 10B2/10C1:
- canal y autorización exclusivos del comercio;
- token cifrado y fiel al ingresado;
- evidencia de Meta `verified`/`CLOUD_API` ligada a la credencial;
- auditoría completa, sin secretos;
- entrega correcta de la credencial al bot por HMAC;
- atención apagada y cuota intacta.

## 4. Pendientes (no bloquean el cierre)

| Pendiente | Slice |
|---|---|
| Suscribir la app central a la WABA (10C2). Requiere el bot desde `de7e932` con su `.env`, las migraciones del bot y el túnel HTTPS al bot con el callback configurado en Meta (B-1…B-5) | Siguiente |
| Método de pago de la WABA (141006): bloquea la mensajería iniciada por el negocio | Administrador, en Meta |
| W1 (build de la imagen web de producción) y negocio auto-creado del superadmin | Aparte |
| Activar la atención automática y la prueba de mensajería | Después de la suscripción, autorizado aparte |

## 5. HEAD

HEAD final: el commit de este reporte en `origin/feat/recepcionista`.
