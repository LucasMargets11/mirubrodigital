# PROD-10E2B — Diagnóstico del número de prueba de Meta

Fecha: 2026-11-30. Rama `feat/recepcionista`. Bot sin cambios (`de7e932`).
Solo lectura y documentación:
- no hay cambios de código funcional, credenciales ni `.env`;
- no se hizo ningún POST, no se registraron números, no se configuraron webhooks y no se enviaron mensajes;
- no hubo despliegue.

## 1. Contexto

Lo que reporta el administrador:
- Desde el panel de Meta, el envío de prueba falla con «Unsupported POST Request».
- WhatsApp Manager da error al abrir «Test Number», aunque su nombre visible figura como aprobado.

En 10E2A ya se habían confirmado tres cosas:
- token `SYSTEM_USER` válido de la app central, con los dos permisos de WhatsApp;
- número perteneciente a la WABA;
- `platform_type = NOT_APPLICABLE`.

## 2. Cómo se ejecutó

- **Diagnóstico:** el mismo script temporal de 10E2A, fuera del repositorio y sin versionar, con un modo de lectura adicional.
- **Credenciales:** las mismas seis claves del `.env` local, leídas programáticamente y en solo lectura. Se mantienen todas las protecciones de 10E2A:
  - contenedor de solo lectura, sin capacidades;
  - sin logging, sin `.env` adicional, sin secretos en URLs;
  - control de la salida antes de imprimir.
- **Solo GET a Graph v23.0:**
  - `/{PHONE_NUMBER_ID}` sin `fields`, para ver los campos por defecto;
  - `/{PHONE_NUMBER_ID}` y `/{WABA_ID}` con **un GET por campo**, para que un campo inexistente no oculte a los demás;
  - `/{WABA_ID}/subscribed_apps`, ahora mostrando el nombre y la categoría de la app suscrita.
- **Anonimización del texto de Meta:** se reemplazan las URLs y los números de 5 o más dígitos. Nunca se muestran IDs, número ni nombres propios.
- **Pruebas simuladas sin red:** 7/7, incluido el nuevo modo, sin fugas.

## 3. Resultado normalizado (anonimizado)

### 3.1 Número (`/{PHONE_NUMBER_ID}`)

Campos por defecto: `code_verification_status`, `display_phone_number`, `id`, `platform_type`, `quality_rating`, `throughput`, `verified_name` y `webhook_configuration`. El ID coincide.

| Campo | Valor |
|---|---|
| `status` | **`PENDING`** |
| `platform_type` | **`NOT_APPLICABLE`** |
| `host_platform` | **`NOT_APPLICABLE`** (mismo valor; confirma B1 de 10E2A) |
| `throughput.level` | `NOT_APPLICABLE` |
| `last_onboarded_time` | **ausente** |
| `code_verification_status` | `VERIFIED` |
| `name_status` / `new_name_status` | `AVAILABLE_WITHOUT_REVIEW` / `NONE` |
| `account_mode` | `LIVE` |
| `quality_rating` | `UNKNOWN` |
| `messaging_limit_tier` | no informado |
| `is_pin_enabled` | `false` (sin verificación en dos pasos) |
| `is_official_business_account` / `is_on_biz_app` | `false` / `false` |
| `search_visibility` / `eligibility_for_api_business_global_search` | `NON_VISIBLE` / `NON_ELIGIBLE_VERIFIED_LEVEL` |
| `webhook_configuration` | `application` presente (hay un callback configurado a nivel de app; URL no mostrada) |
| `display_phone_number` / `verified_name` | presentes |

### 3.2 `health_status` del número

El estado global es **`BLOCKED`**.

| Entidad | Estado | Código | Descripción de Meta (resumida) |
|---|---|---|---|
| PHONE_NUMBER | **BLOCKED** | **141000** | El número desde el que se intenta enviar no está vinculado a la cuenta de WhatsApp. Solución que indica Meta: registrar el número y completar el proceso de OTP |
| PHONE_NUMBER | — | 138024 | Llamadas por SIP no habilitadas. No afecta la mensajería |
| WABA | **BLOCKED** | **141006** | Error con el método de pago. Según Meta, bloquea las conversaciones **iniciadas por el negocio** |
| BUSINESS | LIMITED | 141010 | El negocio no pasó la verificación de empresa |
| APP | AVAILABLE | 138025 | SIP no configurado. No afecta la mensajería |

### 3.3 WABA (`/{WABA_ID}`)

| Campo | Valor |
|---|---|
| `status` | `ACTIVE` |
| `account_review_status` | `APPROVED` |
| `business_verification_status` | `not_verified` |
| `ownership_type` | `SELF` |
| `is_enabled_for_insights` | `false` |
| `health_status` | `BLOCKED`. WABA: 141006 (pago); BUSINESS: LIMITED, 141010; APP: AVAILABLE, sin errores |

### 3.4 App suscrita a la WABA

| App | Categoría | ¿Es la app central? | Callback alternativo |
|---|---|---|---|
| **«WA DevX Webhook Events 1P App»** | Negocios | No | ausente |

## 4. Documentación oficial consultada

- **Registro de números para Cloud API**
  ([registration](https://developers.facebook.com/documentation/business-messaging/whatsapp/business-phone-numbers/registration.md)):
  - Para usar un número con Cloud API hay que registrarlo, y solo se registra por API: `POST /{PHONE_NUMBER_ID}/register` con `messaging_product=whatsapp` y `pin` de 6 dígitos.
  - Si la verificación en dos pasos no está activa, el PIN enviado pasa a ser el nuevo.
  - Límite: 10 intentos por número cada 72 horas. Si se supera, Meta devuelve 133016 y bloquea el número durante 72 horas.
- **Números de negocio**
  ([phone-numbers](https://developers.facebook.com/documentation/business-messaging/whatsapp/business-phone-numbers/phone-numbers.md)):
  - Agregar el número y verificarlo por OTP **no** lo registra para Cloud API.
  - Para enviar y recibir, el número debe estar en estado `CONNECTED`.
  - El número de **prueba** que crea el «Get Started» de Meta se genera **y se registra automáticamente**.
- **Códigos de error**
  ([error-codes](https://developers.facebook.com/documentation/business-messaging/whatsapp/support/error-codes)):
  - 133010: número no registrado.
  - 131042: error del método de pago.
  - 141000, 141006 y 141010 **no figuran** en las páginas públicas. Su interpretación sale del texto que devuelve el propio `health_status`.

## 5. Diagnóstico

1. **El número no está registrado en Cloud API.** Los indicadores son concordantes:
   - `status = PENDING` y `platform_type`/`host_platform = NOT_APPLICABLE`;
   - `throughput = NOT_APPLICABLE` y sin `last_onboarded_time`;
   - `health_status` con 141000, que pide registrar el número y completar el OTP.

   Este es el bloqueante principal.
2. **No se comporta como un número de prueba sano.** La documentación dice que el número de prueba de «Get Started» se registra solo. Hay dos posibilidades:
   - es ese número y su registro automático no se completó;
   - es un número agregado a mano a la WABA de prueba.

   En ninguno de los dos casos la documentación indica un paso manual para números de prueba, así que **no se puede confirmar oficialmente que requiera registro manual**. Lo que sí está documentado es que cualquier número sin registrar no puede operar en Cloud API.
3. **«Unsupported POST Request» en el panel** es coherente con un número sin registrar: el panel no puede enviar desde ese número. Es una inferencia; el panel no muestra el detalle.
4. **El error de pago (141006) bloquea las conversaciones iniciadas por el negocio,** es decir, las plantillas como `hello_world` que usa el envío de prueba del panel.
   - Aunque se registre el número, el envío de prueba del panel puede seguir fallando hasta resolver el método de pago.
   - Según la descripción de Meta, las respuestas dentro de la ventana de 24 horas que abre el cliente no quedan bloqueadas.
5. **La falta de verificación de empresa (141010)** limita, pero no bloquea, las pruebas.
6. **La app suscrita es una app de Meta, no una integración ajena.** «WA DevX Webhook Events 1P App»: «1P» indica app de primera parte de Meta, y no hay callback alternativo.
   - Coincide con la herramienta de webhooks del panel de desarrolladores, aunque no se encontró documentación pública que lo confirme.
   - No bloquea a Mi Rubro: 10C2 la tolera porque no hay `override_callback_uri`.
   - La app central sigue **sin** estar suscrita.
7. **Mi Rubro se comporta correctamente.**
   - La vinculación rechazaría este número con `phone_platform_not_supported`, sin escribir nada.
   - No hacen falta cambios de código.

## 6. ¿Corresponde un envío de prueba directo por Graph API?

**No, por ahora.**
- Enviar es un `POST /{PHONE_NUMBER_ID}/messages`, fuera del alcance de solo lectura.
- Con el número en `BLOCKED` (141000), Meta lo rechazaría igual que el panel: el número no está registrado (133010).
- Aun con el número registrado, una plantilla iniciada por el negocio quedaría bloqueada por 141006 mientras no se resuelva el pago.

Un envío directo recién tiene sentido cuando el número esté en `CONNECTED` / `CLOUD_API`, y conviene empezar por un mensaje de respuesta dentro de la ventana de 24 horas iniciada desde un teléfono de prueba.

## 7. Procedimiento recomendado (requiere autorización explícita; no ejecutado)

**Opción A (recomendada), desde el panel de Meta, sin código:**
1. En la app central, ir a **WhatsApp › Configuración de la API**.
2. Revisar si el número de prueba muestra un aviso de registro pendiente o la opción de regenerarlo o volver a agregarlo.
3. Si el panel permite completar el registro o el OTP, hacerlo ahí.

**Opción B, registro por API:** sería un slice separado, PROD-10E2C, de **escritura autorizada**.
- Un único `POST /{PHONE_NUMBER_ID}/register` con `messaging_product=whatsapp` y un PIN de 6 dígitos elegido por el administrador.
- Como `is_pin_enabled` es `false`, ese PIN pasa a ser la verificación en dos pasos del número.
- Se ejecuta con entrada oculta, sin reintentos automáticos: el límite es 10 intentos cada 72 horas.
- Después, repetir este diagnóstico de lectura.

**Opción C:** si el número de prueba no se recupera, agregar a la WABA un número propio dedicado, verificarlo por OTP y registrarlo (Opción B).

**En paralelo, en Configuración del negocio:**
- **Corregir el método de pago** de la WABA (141006).
- Opcionalmente, iniciar la **verificación de empresa** (141010).

**Criterio de GO para la vinculación real (repetir 10E2A y 10E2B):**
- `status = CONNECTED`;
- `platform_type = CLOUD_API`, con lo que `link_rule_10c1_passes` pasa a `true`;
- `health_status` de PHONE_NUMBER distinto de `BLOCKED`.

Después de vincular, suscribir la app central con el flujo explícito de 10C2.

## 8. Decisión

**NO-GO** para la vinculación real y para el envío de prueba. El bloqueante es el registro del número en Cloud API; el pago de la WABA es un bloqueante secundario para las plantillas. Mi Rubro no requiere correcciones.

## 9. HEAD

HEAD final: el commit de este reporte en `origin/feat/recepcionista`.
