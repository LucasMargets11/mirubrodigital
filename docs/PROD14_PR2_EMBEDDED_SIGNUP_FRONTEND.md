# PROD-14 · PR 2: frontend de Embedded Signup de WhatsApp

El owner o admin de un comercio conecta su número de WhatsApp Business desde
**Recepcionista IA → Mi agente** (`/app/recepcionista/configuracion`), con el
flujo de Embedded Signup de Meta. Se apoya en el backend del PR 1
(`PROD14_PR1_EMBEDDED_SIGNUP_BACKEND.md`).

**Estado:** implementado y probado solo con el SDK de Meta y el backend
simulados. Las banderas están apagadas por defecto. Nunca se probó contra Meta:
Meta bloquea el registro de clientes (ver `PROD14_SPIKE0_EMBEDDED_SIGNUP.md`).

## Banderas

| Bandera | Dónde | Default | Efecto |
|---|---|---|---|
| `NEXT_PUBLIC_WHATSAPP_EMBEDDED_SIGNUP_ENABLED` | web (build) | sin definir = apagada | Apagada: la sección no se monta, no hay pedidos a la API ni se carga el SDK. «Mi agente» queda igual que antes. |
| `WHATSAPP_EMBEDDED_SIGNUP_ENABLED` | API | `false` | Apagada: la API responde 404 y la sección no se renderiza, aunque la bandera web esté encendida. |
| `WHATSAPP_COEXISTENCE_ENABLED` | API | `false` | Encendida: el backend agrega `featureType` a los extras y la pantalla ofrece conectar un número que ya usa la app WhatsApp Business. |

La bandera web solo controla el despliegue. No autoriza nada: el backend sigue
decidiendo disponibilidad, permisos y elegibilidad.

## Arquitectura

`apps/web/src/features/reception/whatsapp-signup/`:

| Archivo | Responsabilidad |
|---|---|
| `types.ts` | Contrato v1 de `/api/v1/whatsapp/embedded-signup/`. |
| `api.ts` | Cliente con `X-Business-Id` fijo en cada llamada. Separa un error normalizado de un 409/422 que trae el estado del intento. |
| `meta-sdk.ts` | Carga del SDK: una sola carga y una sola `FB.init` por página, con timeout y reintento. App ID y versión vienen del backend y se validan. |
| `meta-events.ts` | Valida el origen y la forma de los mensajes `WA_EMBEDDED_SIGNUP`. Lo que no cumple se ignora. |
| `signup-session.ts` | Coordina una apertura de la ventana de Meta: junta el `code` y el `FINISH` en cualquier orden y decide una sola vez. |
| `use-whatsapp-signup.ts` | Orquesta consulta, inicio, ventana, completar, cancelar, retomar y consulta periódica del estado. |
| `messages.ts` | Textos para el comercio, por código. Nunca muestra texto técnico del backend ni de Meta. |
| `flags.ts` | Bandera de despliegue del frontend. |
| `whatsapp-connection-section.tsx` | La sección visual. |

**Componentes reutilizados:**
- Estilos de tarjeta y botones de «Mi agente» (`CARD`, `PRIMARY`, `SECONDARY`): ahora se exportan desde `receptionist-config-form.tsx`, sin duplicarlos.
- La paleta de estados del panel.
- React Query, como el resto de Recepcionista IA.
- `ApiError` y `apiGet`/`apiPost`.

## Flujo

```
GET  embedded-signup/            disponibilidad, impedimentos, número conectado, alta en curso
     └─ can_connect → se carga el SDK (solo entonces)
clic «Conectar WhatsApp Business»   (una operación a la vez)
POST attempts/                   attempt_id + attempt_token (solo en memoria) + expires_at
FB.login(config_id, response_type=code, extras del backend + setup:{})
     ├─ callback: authResponse.code   ┐ en cualquier orden;
     └─ message WA_EMBEDDED_SIGNUP    ┘ se decide una sola vez
        FINISH + code  → POST attempts/<id>/complete/ → 201 completo · 202 parcial · 409/422 fallido
        CANCEL / ERROR → POST attempts/<id>/cancel/
        ventana cerrada sin datos → se puede reabrir con el MISMO intento mientras no venza
202 parcial → «Retomar» → POST attempts/<id>/resume/
exchanging  → GET attempts/<id>/ cada 3 s (hasta 1 min), después «Consultar estado»
```

Solo `completed` del servidor se muestra como éxito. `FINISH` de Meta no confirma nada.

## Estados de la interfaz

| Estado | Cuándo |
|---|---|
| (nada) | Bandera web apagada o API en 404 |
| Sin permiso | 403 de la API |
| Comercio no elegible / atención automática que debe pausarse / no configurado / agente no listo | `blockers` |
| Cargando configuración | Consulta inicial |
| Sin conexión | `can_connect`, sin número ni alta en curso |
| Preparando / error de carga del SDK | Carga del SDK (con reintento) |
| Iniciando autorización | `POST attempts/` |
| Esperando respuesta de Meta | Ventana abierta (con «Cancelar») |
| Verificando vinculación | `complete` o `resume` en curso |
| Procesamiento en curso | `exchanging` (consulta periódica) |
| Cuenta vinculada (alta recién terminada) | `completed` del intento |
| Acción adicional requerida | 202: «Retomar» si `retryable`, si no se deriva al equipo |
| Error recuperable | Ventana cerrada o bloqueada, datos incompletos, 429, impedimento al iniciar |
| Error definitivo | `failed` con su código |
| Cancelación | `CANCEL` / `ERROR` de Meta o «Cancelar» en el panel |
| Intento vencido | Vence `expires_at` o el servidor devuelve `attempt_expired` |
| Coexistence | El número se marca como compartido con la app WhatsApp Business, con aviso de que la atención automática no está disponible |
| Ventana anterior de Meta abierta | No se puede abrir otra (ver «Correlación») |

Cuando el número ya está vinculado no se ofrece conectar otro. Desconectar o
cambiar el número queda para el PR 3 (por ahora, el equipo de Mi Rubro).

### Estado de conexión: solo lo que entrega el backend

La interfaz **nunca presenta un número como operativo**. «Vinculada» describe lo
que Mi Rubro registró al vincular la cuenta, no una verificación en tiempo real
con Meta, y así se aclara en pantalla.

| Distintivo | Fuente | Significado |
|---|---|---|
| Cuenta vinculada | `connection.channels[].status = active` | Canal activo con credencial vigente según Mi Rubro. No verifica conectividad, envío ni recepción. |
| Requiere atención | `connection.channels[].status = attention_required` | Canal activo cuya credencial local no sirve hoy (revocada, vencida, inválida). |
| Vinculación pendiente | `active_attempt` | Alta en `exchanging` (procesándose) o en un paso reanudable. |
| Sin conectar | Ninguno de los anteriores | |
| Atención automática: Habilitada / Pausada / Estado desconocido | `automatic_attention_enabled` de `/api/v1/receptionist-config/`, la misma lectura que el formulario de «Mi agente» | Si el campo falta, «Estado desconocido», nunca habilitada. Si no se puede leer, no se muestra. |

Al terminar un alta, el panel dice «Cuenta vinculada» y aclara que vinculada no
significa que el agente ya esté respondiendo.

## Seguridad

- **Negocio activo:**
  - Cada llamada fija `X-Business-Id` con el negocio de la pantalla; el backend lo exige sin fallback.
  - La sección se monta con `key={businessId}`. Cambiar de negocio en la pestaña la desmonta: cierra el listener y la sesión, olvida el token y descarta toda respuesta tardía.
  - Si otra pestaña cambia el negocio activo, el intento igual se completa solo para el negocio que lo inició, que es el del header y el que tiene guardado el backend.
- **Secretos temporales:**
  - El `attempt_token` y el `code` viven solo en refs y clausuras. Nunca pasan por estado de React, `localStorage`, `sessionStorage`, URL, consola ni analytics.
  - Se descartan al usarse, al cancelar, al vencer y al desmontar.
  - El frontend nunca recibe App Secret, access tokens ni PIN.
- **Eventos de Meta:**
  - El origen tiene que ser `https` y `facebook.com` o un subdominio. Se compara el host exacto, no un sufijo de texto: `evilfacebook.com` no pasa.
  - Los ids se validan como numéricos y los textos se recortan.
  - Un `FINISH` con datos distintos de otro anterior invalida la apertura.
  - Después de decidir, todo se ignora: duplicados, eventos tardíos y respuestas de otra ventana.
- **Correlación de eventos con una apertura:** ver la sección siguiente.
- **Concurrencia:** una sola operación a la vez. Cada operación lleva una generación y sus resultados se descartan si cambió.
- **Fuente de verdad:** el backend. El frontend no repite autorización ni validación de negocio, salvo la forma mínima de los datos de Meta.

## Correlación de los eventos de Meta

**El problema.** Un mensaje `WA_EMBEDDED_SIGNUP` no trae nada que lo ate a una
ventana o a un intento: Embedded Signup no acepta `state`, y el SDK no expone la
ventana que abre. La generación interna del frontend solo dice qué apertura
está **activa**, no de qué ventana vino un mensaje: **no lo vincula, ni
criptográficamente ni de ningún otro modo**.

Antes de esta revisión, un `FINISH` tardío de la ventana 1 que llegaba con la
ventana 2 ya abierta (mismo intento) se habría aceptado y combinado con el
`code` de la ventana 2. Se corrigió.

**Lo que se garantiza y de qué depende:**

| Mecanismo | Qué evita | Depende de |
|---|---|---|
| El `code` llega por el callback de `FB.login`, atado por clausura a su apertura | Que un `code` de una ventana se use en otra | Solo del frontend. Garantizado. |
| **Una sola ventana de Meta a la vez.** No se abre otra, con el mismo intento o con uno nuevo, hasta que la anterior terminó: llegó su callback (de cualquier apertura), se la vio cerrada o pasaron 15 minutos. Mientras tanto, «Conectar» y «Volver a abrir» quedan deshabilitados con el aviso «La ventana anterior de Meta sigue abierta». | Que un evento de una ventana anterior llegue con otra abierta | De que el SDK llame al callback al cerrarse la ventana, como documenta Meta. Si nunca lo llama y no hay referencia a la ventana, se libera a los 15 minutos o al recargar. |
| **Origen por ventana.** Si el SDK abre la ventana con `window.open` dentro de `FB.login`, se guarda esa referencia y solo se aceptan mensajes cuyo `event.source` sea esa ventana o un frame suyo (`source.top`). «Cancelar» y salir de la pantalla cierran esa ventana. | Mensajes de cualquier otra ventana o pestaña, incluso con origen `facebook.com` | **Supuesto sobre el SDK, sin validar contra Meta:** que use `window.open` de forma síncrona y que el mensaje lo envíe la ventana o un frame suyo. Si no usa `window.open`, no hay referencia y queda solo la regla anterior. Si Meta enviara el mensaje desde otra ventana, se ignoraría y el alta quedaría en «No recibimos los datos de la cuenta»; ese sería el síntoma a vigilar al validar. |
| Espera de 2 s después de un callback sin `code` | Un `CANCEL` o `ERROR` en vuelo de la misma ventana | Del orden de entrega del navegador. |
| Verificación en el backend: el token del `code` tiene que cubrir la WABA declarada y el número tiene que pertenecer a ella | Que una mezcla igual vincule algo | Backend del PR 1. Una mezcla fallaría como `resource_scope_unverified` o `phone_number_not_in_waba` y gastaría el `code`, sin vincular nada. |

**Pruebas:** con un SDK simulado que abre ventanas reales (iframes de jsdom) con
`window.open`:
- un `FINISH` tardío de la ventana 1 durante la ventana 2 no se combina;
- tampoco se aceptan mensajes sin `source` ni de la propia página;
- un `CANCEL` de otra ventana no cancela la apertura actual;
- sin referencia a la ventana, no se abre otra hasta que la anterior termina;
- «Cancelar» y desmontar cierran la ventana identificada.

## Cambio aditivo en el backend (justificado)

**Defecto:** con el contrato del PR 1 el comercio no tenía cómo:
1. ver qué número tiene conectado, porque no había ningún endpoint del comercio para eso;
2. retomar un alta parcial después de recargar la página. El `attempt_id` solo se devolvía en `start`, y el PR 1 promete «reanudación en 24 h».

**Cambio:** `GET /api/v1/whatsapp/embedded-signup/` suma dos claves, solo con la bandera encendida. `contract_version` sigue en 1 porque el cambio es compatible.

- `connection: {channels: [{id, display_phone_number, verified_name, onboarding_mode, source, status}]}`
  - Son los canales activos del comercio, como máximo 5.
  - `status` es `active` o `attention_required`, según la credencial local; no mide conectividad real.
  - No incluye WABA, phone_number_id ni tokens.
- `active_attempt`: el alta más reciente en `exchanging`, `exchanged`, `registering`, `registered` o `linked`, serializada sin secretos.
  - Antes de exponerla se aplica el vencimiento perezoso existente.
  - Los intentos `started` no se exponen: sin su token, que solo está en la pestaña que los inició, no sirven.
  - Cualquier owner o admin puede retomarla, como ya permitía `resume`.

`POST attempts/` no calcula estas claves (`readiness(..., with_state=False)`).

**Pruebas** (`ReadinessStateTests`, 7):
- sin conexión;
- número conectado, sin ids ni secretos;
- alta parcial visible para retomar, también para otro admin;
- `started` oculto;
- ventana de 24 h vencida, que se cierra y se oculta;
- aislamiento entre comercios;
- `start` sin estas claves.

## Otros cambios

- `middleware.ts`: el CSP, que sigue en *report-only*, suma `https://connect.facebook.net` (script) y `https://www.facebook.com` y `https://web.facebook.com` (frame).
- `Dockerfile` de web: se declara `NEXT_PUBLIC_WHATSAPP_EMBEDDED_SIGNUP_ENABLED`, sin valor.

## Requisitos de Meta: confirmado y pendiente

Fuentes consultadas el 2026-12-21:
- developers.facebook.com, *Embedded Signup → Implementation*;
- *Onboarding WhatsApp Business app users*;
- *Embedded Signup versions*.

| Tema | Estado |
|---|---|
| SDK `connect.facebook.net/<locale>/sdk.js`, `FB.init({appId, version})`, `FB.login(cb, {config_id, response_type:'code', override_default_response_type:true, extras})` | Confirmado en la documentación. La ventana se abre con la config real (Spike 0) |
| `code` en `authResponse.code`, válido 5 minutos | Documentado; no verificado: Meta bloqueó la emisión |
| `message` con `JSON.parse(event.data)`, `type: 'WA_EMBEDDED_SIGNUP'` y eventos `FINISH`, `FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING`, `CANCEL` y `ERROR` | Documentado; no verificado |
| `FINISH`: `phone_number_id`, `waba_id`, `business_id` | Documentado; no verificado |
| **Coexistence: el ejemplo de Meta de `FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING` trae solo `waba_id`** | **Bloqueante para habilitar `WHATSAPP_COEXISTENCE_ENABLED`** (ver abajo). |
| Versión de Embedded Signup y `sessionInfoVersion` | Son cosas distintas (ver abajo). No se cambia nada sin validación real. |
| Orden entre el callback y el mensaje | No documentado. El frontend acepta cualquier orden: espera 10 s el evento después del `code` y 2 s un `CANCEL` o `ERROR` después de un callback sin `code`. |
| Cierre en la pantalla final, que envía la info de sesión sin `code` | Se trata como «Meta no entregó la autorización», sin completar. |
| Ventanas emergentes bloqueadas | No documentado. `FB.login` se llama en la misma tarea del clic, después del `POST attempts/`, así que la activación del usuario puede vencer en navegadores estrictos. Si la ventana no se abre, se ofrece «Volver a abrir la ventana de Meta» con el mismo intento, y ese segundo clic sí abre de forma síncrona. Hay que validarlo en Safari e iOS. |
| Dominio del panel en *Allowed domains* y *Valid OAuth redirect URIs*, solo HTTPS | Requisito de Meta. Hay que configurarlo en el PR 4 (producción). Sin eso, Meta no devuelve datos a la ventana. |
| `account_update` webhook | PR 3. |

### Bloqueante para habilitar Coexistence

`WHATSAPP_COEXISTENCE_ENABLED` sigue en `false` por defecto (lo verifica
`test_flags_default_to_disabled`) y **no debe encenderse** hasta resolver esto:

- El ejemplo de Meta del evento `FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING` trae
  solo `waba_id`, y el backend exige `phone_number_id` para completar.
- Hoy el frontend no inventa el dato: muestra «Meta no informó qué número
  elegiste» y no completa.
- **Cómo cerrarlo:** con una sesión real de Coexistence, registrar qué campos
  trae el evento. Si falta el número, cambiar el contrato del backend en su
  propio PR (por ejemplo, obtener el número desde la WABA verificada). No se
  cambia con solo un ejemplo sin validar.

### Versión de Embedded Signup y `sessionInfoVersion`

Son dos parámetros distintos, y **`sessionInfoVersion: '3'` no es Embedded Signup v3**.

| Parámetro | Qué es | Valor actual | Fuente |
|---|---|---|---|
| Versión de Embedded Signup (v2, v3, v4, v5…) | La versión del flujo. La define la configuración de Facebook Login for Business (elegir productos la lleva a v4) o `extras.version` (v5) | **v4**, según el enlace real de la config `1511215147599636` (Spike 0) | Configuración en Meta |
| `extras.sessionInfoVersion` | La versión del **formato** del mensaje de sesión (`WA_EMBEDDED_SIGNUP`) | `'3'`, que envía el backend (PR 1) | `readiness.meta.extras` |

**Lo que dice la documentación consultada el 2026-12-21, sin validar:**
- v2 y v3 del **flujo** quedaron obsoletas (15/10/2026) y esas sesiones corren
  como v4. No afecta a la config actual, que ya es v4.
- El ejemplo vigente de Coexistence usa `sessionInfoVersion: '3'`.
- En v5, `sessionInfoVersion` «no es un input».

**Decisión:** no se cambia ni la versión ni `sessionInfoVersion`. El frontend
envía los extras tal como los entrega el backend. Antes de producción, confirmar
en el Embedded Signup Builder la versión efectiva de la config y el formato real
del evento.

## Bloqueante para despliegue: build de producción

`next build --webpack` compila, pero falla en la verificación de tipos de rutas
de Next:

```
Type error: Type 'PageProps' does not satisfy the constraint ... app/app/gestion/ventas/[id]/page ...
  Types of property 'params' are incompatible.
```

- `apps/web/src/app/app/gestion/ventas/[id]/page.tsx` declara `params` síncrono
  y esta versión de Next lo espera como promesa. Viene del commit fiscal
  `0de026c`, ajeno al PR 2.
- **Se reproduce igual en la base del PR (`a7e0235`)** con el mismo
  procedimiento: un worktree limpio, los mismos `node_modules` y
  `next build --webpack`.
- Después de generar los tipos, `tsc` muestra lo mismo en otras tres páginas
  ajenas: `soporte/[ticketId]` (params síncrono), `onboarding/plan` y
  `settings/access` (exports que Next no admite en una página).
- **Bloquea el despliegue de develop.** Se corrige en su propio PR, no en esta
  rama.
- Turbopack, el build por defecto, no pudo correr en este entorno local porque
  `node_modules` es un enlace fuera del worktree. Es un tema del entorno, no
  del código.

## Pruebas

**Frontend** (Vitest + Testing Library), 97 pruebas nuevas en
`whatsapp-signup/__tests__/`:

| Archivo | Pruebas | Qué cubre |
|---|---|---|
| `meta-events.test.ts` | 28 | Orígenes válidos e inválidos y estructura de los mensajes |
| `signup-session.test.ts` | 12 | Orden, duplicados, tardíos, cancelación, error, ventana cerrada, Coexistence sin número, `dispose` |
| `meta-sdk.test.ts` | 11 | Una carga y una init, falla y reintento, timeout, configuración inválida, otra app, captura de la ventana |
| `whatsapp-connection-section.test.tsx` | 46 | Ver abajo |

La sección se prueba de punta a punta con el SDK y el backend simulados:
- banderas;
- 403, impedimentos y configuración incompleta;
- falla del SDK;
- `start` antes de `FB.login`;
- ambos órdenes de llegada;
- verificación sin éxito anticipado;
- múltiples clics y eventos duplicados;
- origen no autorizado;
- `CANCEL` y `ERROR`;
- ventana cerrada y reapertura con respuesta tardía de la primera ventana;
- cancelación desde el panel;
- vencimiento;
- cambio de comercio;
- Coexistence;
- resultados parciales, reanudación, fallos, `code_already_used` y `exchanging`;
- 429;
- número conectado y alta pendiente tras recargar;
- correlación de eventos con la ventana (ver «Correlación»);
- atención automática habilitada, pausada, desconocida e ilegible;
- ausencia del token y del `code` en storage, DOM y consola.

Las pruebas no dejan advertencias de `act()`: las esperas pasan por `act` y
por `findBy`/`waitFor`.

**Backend:** `test_whatsapp_embedded_signup_14`, 79 pruebas (72 + 7).
