# PROD-10E2C — Registro controlado del número de prueba (procedimiento)

Fecha: 2026-11-30. Rama `feat/recepcionista`. Bot sin cambios (`de7e932`).

**Estado: preparado, NO ejecutado.** Se ejecutaron solo lecturas: verificaciones previas con GET. El `POST /register` espera la autorización explícita del administrador.

No se modificaron:
- código funcional, `.env` ni credenciales;
- métodos de pago, webhooks ni otros activos de Meta.

## 1. Herramienta

Script temporal `register_10e2c.py` (scratchpad, no versionado) y sus pruebas simuladas `test_register_10e2c.py`.

**Por qué un script aparte:** en 10E2A la entrada oculta dentro de Docker falló en PowerShell. Este corre con el Python del equipo, solo con la biblioteca estándar y con `getpass` nativo de la consola de Windows.

**Reutiliza las reglas del diagnóstico de 10E2A y 10E2B:**
- Lee solo seis claves del `.env`, en solo lectura y sin pasar nada a `os.environ`.
- El token va solo en el header `Authorization`. La única excepción es el `input_token` de `debug_token`, documentada en 10B1.
- Sin redirecciones y con respuestas de 1 MiB como máximo.
- Las excepciones se informan sin mensaje.
- El texto de Meta se filtra: sin URLs ni números largos.
- La salida se bloquea si contiene algún valor leído o el PIN.

**Modos:**

| Modo | Qué hace |
|---|---|
| Sin `--ejecutar` (por defecto) | **Solo lectura**: verificaciones previas y termina |
| `--ejecutar` | Repite las verificaciones. **Solo si todas pasan**, pide el PIN (oculto, dos veces, exactamente 6 dígitos y coincidentes) y una confirmación escrita (`REGISTRAR`). Después hace **un único** `POST /{PHONE_NUMBER_ID}/register` y una lectura posterior del estado |

**Detalles del POST:**
- Body JSON exacto: `{"messaging_product": "whatsapp", "pin": "<PIN>"}`.
- No incluye `data_localization_region`: el almacenamiento queda por defecto.
- El PIN nunca va en la URL.

**Reintentos:**
- **No hay reintentos automáticos.**
- Un timeout o un error de red se informa como **resultado incierto**, con la instrucción de no reintentar y verificar por lectura.
- Si el registro funciona, una segunda ejecución se bloquea sola: el estado deja de ser `PENDING`.

### Pruebas simuladas (sin red): 9/9

| Escenario | Resultado esperado y obtenido |
|---|---|
| Modo lectura | 0 POST |
| Ejecución válida | 1 POST, body exacto, Bearer, `Content-Type: application/json` |
| Número ya registrado (`CONNECTED`) | Bloquea, 0 POST |
| Otro número | Bloquea, 0 POST |
| PIN que no coincide | Bloquea, 0 POST |
| PIN de 5 dígitos | Bloquea, 0 POST |
| Confirmación distinta de `REGISTRAR` | Bloquea, 0 POST |
| Timeout del POST | 1 POST, sin reintento, «incierto» |
| Error de Meta con IDs y URL en el mensaje | 1 POST, sin reintento, mensaje anonimizado |

En todos los escenarios la salida sin fugas incluye el PIN.

## 2. Verificaciones previas reales (solo GET, Graph v23.0)

| Verificación | Resultado |
|---|---|
| Token `SYSTEM_USER` válido de la app central | ✅ |
| Permisos `whatsapp_business_management` y `whatsapp_business_messaging` | ✅ |
| El Phone Number ID pertenece a la WABA de prueba | ✅ (1 número en la WABA) |
| El número esperado (+1 555-···-9440) corresponde **solo** a ese Phone Number ID | ✅ (1 coincidencia, el mismo ID) |
| `display_phone_number` del nodo igual al número esperado | ✅ |
| `status = PENDING` | ✅ |
| Sin registro previo: `platform_type = NOT_APPLICABLE` y sin `last_onboarded_time` | ✅ |
| `code_verification_status` | `VERIFIED` |
| Verificación en dos pasos (`is_pin_enabled`) | `false`: el PIN que se envíe pasa a ser el nuevo PIN |
| Códigos de salud del número | 141000 («registrar y completar OTP») y 138024 (SIP; no afecta la mensajería) |
| El nodo es un WhatsApp Business Phone Number | ✅ (ver la nota) |
| **`ready_to_register`** | **`true`** |

**Nota sobre la aplicabilidad de `/register`:**
- Graph no devuelve `metadata` para este nodo: se comprobó con un GET.
- La aplicabilidad se establece por dos vías:
  - el nodo responde con campos propios de un número de WhatsApp Business (`platform_type`, `code_verification_status`) y figura en `/{WABA}/phone_numbers`;
  - la documentación oficial (sección 3).

## 3. Respaldo documental

- **Registro**
  ([registration](https://developers.facebook.com/documentation/business-messaging/whatsapp/business-phone-numbers/registration.md),
  [register API](https://developers.facebook.com/documentation/business-messaging/whatsapp/reference/whatsapp-business-phone-number/register-api)):
  - `POST /{Phone-Number-ID}/register`, con body JSON, `messaging_product: "whatsapp"` y `pin` de 6 dígitos.
  - Si la verificación en dos pasos no está activa, el PIN enviado pasa a ser el nuevo.
  - Solo se registra por API.
  - Requiere `whatsapp_business_management` y `whatsapp_business_messaging`.
  - Límite: 10 intentos por número cada 72 horas. Si se supera, Meta devuelve 133016 y bloquea el número durante 72 horas.
- **El propio `health_status` del número** (141000) indica registrar el número y completar el OTP.

**Limitación documental:**
- La documentación dice que el número de prueba de «Get Started» se **registra automáticamente**, y no menciona un registro manual para números de prueba.
- Registrar uno manualmente es razonable porque el estado observado es de un número no registrado, pero **no está documentado de forma explícita** para números de prueba. Meta podría rechazarlo con un error propio.

## 4. Riesgos

- **Consume 1 de los 10 intentos** de la ventana de 72 horas.
- **El PIN queda como verificación en dos pasos del número.** Hay que guardarlo en el gestor de contraseñas del equipo: se necesita para futuros registros y para migraciones.
- **Puede no habilitar los envíos de plantillas.** Aun con el registro exitoso, la WABA tiene el error de pago 141006, que bloquea las conversaciones iniciadas por el negocio.
- **Si el número pasa a `CONNECTED`,** Meta empezará a entregar eventos a las apps suscritas a la WABA. Hoy la única suscrita es la app de primera parte de Meta; la app central no está suscrita.

## 5. Procedimiento (para el administrador, una vez autorizado)

1. **Opcional, para revisar sin escribir nada:** ejecutar en PowerShell:
   ```powershell
   python -I "C:\Users\Usuario\AppData\Local\Temp\claude\13c6ae5cb989c5f7\b094420a-3b21-46d4-a3c1-f4666fb663ae\scratchpad\register_10e2c.py"
   ```
2. **Registrar,** con una única ejecución:
   ```powershell
   python -I "C:\Users\Usuario\AppData\Local\Temp\claude\13c6ae5cb989c5f7\b094420a-3b21-46d4-a3c1-f4666fb663ae\scratchpad\register_10e2c.py" --ejecutar
   ```
   - El script vuelve a verificar todo.
   - Pide el PIN dos veces (oculto) y la palabra `REGISTRAR`.
   - Hace un solo POST.
3. **Pegar solo los bloques JSON** que imprime. No contienen secretos ni IDs.
4. **Si el resultado es incierto o hay un error,** no volver a ejecutar sin revisar antes el estado con la lectura del paso 1.
5. **Con el registro exitoso,** repetir los diagnósticos de lectura de 10E2A y 10E2B.

**Criterio de GO para la vinculación real:**
- `status = CONNECTED`;
- `platform_type = CLOUD_API`, con lo que `link_rule_10c1_passes` pasa a `true`;
- `health_status` de PHONE_NUMBER distinto de `BLOCKED`.

## 6. HEAD

HEAD final: el commit de este reporte en `origin/feat/recepcionista`.
