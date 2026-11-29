# PROD-10D1 — Integración visual de estados y vinculación WhatsApp

Fecha: 2026-11-29. Rama `feat/recepcionista`, base `fbac815`. Bot sin cambios (`de7e932`).
Solo frontend de Mi Rubro. Sin endpoints, modelos, migraciones ni dependencias nuevas, sin llamadas reales a Meta y sin despliegue.

## 1. Implementación

Todo ocurre dentro de la sección existente «Conexiones WhatsApp» (`AdminWhatsAppConnectionsSection`), en el detalle del cliente de Platform Admin. No hay otra pantalla, wizard, Provider ni QueryClient.

### 1.1 Estados de conexión

Se conservan los datos de cada canal (08E2): activo o desactivado, estado local de autorización (`local_status`), instancia, tipo, estado y vencimiento de la autorización.

Cada canal suma un bloque de **evidencia de Meta**, leído de `meta_verification` del GET (10C1/10C2):

| `status` | Badge | Detalle |
|---|---|---|
| `valid` | «Recursos verificados en Meta» | «Observado el …» y datos disponibles del número: visible, nombre verificado, plataforma y calidad. Muestra también la app de Mi Rubro en la WABA («Suscripta / No suscripta (observado)») y el callback alternativo («Configurado / No configurado (observado)») |
| `invalidated` | «Verificación anterior ya no vigente» | — |
| `rejected` | «Meta rechazó la última verificación» | Fecha y código |
| `missing`, o ausente (canal legacy o contrato anterior) | «Sin verificación en Meta» | — |
| Desconocido | «Verificación no reconocida» | Neutral, nunca positivo |

- **Sin conectividad afirmada:** todos los canales muestran «Funcionamiento real sin comprobar: no confirma mensajes recibidos, webhook activo ni respuestas del agente.» Una evidencia válida es una observación histórica, no conectividad actual.
- **Sin falsos positivos:** un valor `null` se muestra como «Sin dato», nunca como «no».

### 1.2 Vinculación

- **Botón «Vincular número»:** solo con `canLinkWhatsApp`, que se calcula en `page.tsx` como `internal_role === 'superadmin'`. Es el mismo patrón que 09D2 y 09E. Operations ve la sección sin el botón, y el backend vuelve a exigir superadmin.
- **Modal (el `Modal` existente):**
  - Muestra el comercio afectado («Nombre (ID n)»).
  - Campos: WABA ID, Phone Number ID, token de acceso (`password`) y motivo obligatorio, de 1 a 255 caracteres.
  - No pide instancia, Business ID, origen ni vencimiento.
- **Llamada:** `POST /api/v1/platform-admin/clients/{id}/whatsapp-connections/` con el body exacto `{waba_id, phone_number_id, access_token, reason}` (`linkAdminWhatsAppChannel`).
- **Validación local:** IDs con solo dígitos (1 a 32); token de 20 a 4096 caracteres visibles, sin espacios; motivo. El backend conserva la autoridad final.
- **Atención automática:** se lee de la configuración ya cargada por el bloque (`attentionStateOf`).
  - Si está habilitada, el modal explica que hay que pausarla desde «Preparación del agente», y que Mi Rubro rechaza la vinculación mientras siga así.
  - No se bloquea el envío: una repetición equivalente es válida con la atención habilitada.
  - Nunca se pausa ni se habilita automáticamente.

### 1.3 Guardado y errores

- **Sin estado optimista y sin reintentos automáticos.** El doble envío se evita con `pendingRef`, el botón deshabilitado («Vinculando…») y el fieldset deshabilitado.
- **`linked` (201):** «Número … vinculado. Sigue sin comprobarse que funcione.»
- **`already_linked` (200):** «… ya estaba vinculado con esta credencial: se registró una nueva verificación.»
- **Tras el éxito:** se invalida `adminWhatsAppConnectionsKey(businessId)`, la misma key que lee el checklist de «Preparación del agente», así que se actualizan los dos.
- **Errores (tabla `linkFailure`):**
  - Los de 10C1: atención habilitada, número no disponible (sin revelar el otro comercio), WABA, instancia o credencial en conflicto, cambio concurrente, Cloud API.
  - Los de Meta: token, permisos, alcance, número fuera de la WABA, indisponible, límites.
  - Los de configuración e instancia.
  - Por estado HTTP: 403 (solo superadmin), 404, 429 («esperá un minuto»), 5xx y 400 con `field`.
  - Nunca se muestra texto del backend para códigos de Meta.

## 2. Componentes reutilizados

- **Sección y carga de datos:** `AdminWhatsAppConnectionsSection`, `useAdminWhatsAppConnections` (su key se extrajo a `adminWhatsAppConnectionsKey`, el mismo valor), `SectionCard`, `StatusBadge`, `Modal`, `Button`.
- **Cliente API:** `ApiError` y `apiPost`.
- **Del formulario de configuración:** `errorCode`, `attentionStateOf` y `AttentionState`.
- **Ya existentes:** el `Providers` del bloque (un solo QueryClient) y el patrón de permisos y de modal de 09D2/09E.
- **Nuevos:**
  - `components/admin/admin-whatsapp-link.tsx`.
  - Los tipos `WhatsAppMetaVerification`, `AdminWhatsAppLinkBody` y `AdminWhatsAppLinkResponse`.
  - La función de API, la prop `canLinkWhatsApp`, el bloque de evidencia y el test.

## 3. Seguridad del formulario

- **El token vive solo en el estado local del componente:**
  - No usa `useMutation`, así que no llega a la mutation cache, y no entra en ninguna query.
  - No va en la URL ni en storage. No se renderiza: es un campo `password` con `autoComplete="new-password"` y `spellCheck` desactivado.
- **Se borra:**
  - Al cerrar el modal.
  - Ante cualquier respuesta del servidor, éxito o error: hay que volver a pegarlo para reintentar.
  - Al cambiar de cliente: el componente tiene `key={businessId}` y un efecto que limpia todo.
- **Errores y logs:** el cliente API existente no registra requests ni payloads. El `ApiError` guarda solo la respuesta del backend, que nunca incluye el token. Ningún `console.*` recibe el token; un test lo comprueba.

## 4. Tests

`components/admin/__tests__/admin-whatsapp-link.test.tsx`: 22 tests.

- **Estados:** `valid`, `invalidated`, `rejected`, `missing`, legacy sin campo y desconocido. «Sin dato» para `null`, y ninguna etiqueta positiva de conectividad.
- **Permisos:** sin `canLinkWhatsApp` (operations) no hay botón; con superadmin sí.
- **Formulario:**
  - Validaciones sin llamar al backend.
  - Body exacto, con exactamente esas 4 claves y valores recortados.
  - Alta nueva con refetch de la query compartida; repetición equivalente con su propio mensaje.
  - Doble envío (una sola llamada); atención habilitada (aviso y error, sin PATCH).
- **Errores:** 400, 403, 404, 409 (×2), 422 (×3), 429, 502 y 503 (×2), sin reintentos y con el token borrado tras la respuesta.
- **Seguridad:** el token no aparece en storage, URL, consola ni DOM, ni en query o mutation cache de ningún QueryClient. Cambiar de cliente descarta el formulario y el token.

**Regresiones:**

| Chequeo | Resultado |
|---|---|
| Vitest `src/components/admin`, `src/features/reception`, `src/app/admin` | **263/265** |
| TypeScript | **0 errores**, igual que el baseline |
| ESLint en los archivos tocados | 0 errores. 6 warnings preexistentes (imports sin uso en `cliente-detail-content.tsx`), los mismos que el baseline |

- **Las 2 fallas de Vitest** son `notificaciones-content` (mark-read y archive), que **ya fallan en el baseline `fbac815`**. Lo verifiqué apartando los cambios.
- **Fallas solo bajo carga:** con más workers en paralelo hubo timeouts intermitentes en otras suites (readiness, notificaciones, 08E2). Pasan aisladas, dos veces seguidas, y con `--maxWorkers=2`.
- **Ajuste para no tocar tests existentes:** la primera redacción de la aclaración («…ni agente online») activaba los tests de 08E2, 09C3 y 09B que buscan palabras de conectividad. Se reformuló en lugar de modificar esos tests.

## 5. Riesgos

- **El token queda en memoria del navegador** mientras el modal está abierto: es inherente a un formulario. Se limpia en cada salida, pero el portapapeles del superadmin queda fuera del alcance de la app.
- **No verificado en un navegador real:** solo Vitest y jsdom.
- **La atención mostrada es la de la última lectura** de la configuración. El backend la vuelve a comprobar bajo lock.
- **Fuera de alcance (10D2):** reverificación, suscripción del webhook, rotación, revocación y desactivación todavía no tienen UI, aunque el backend existe.

## 6. HEAD

HEAD final: el commit de este reporte en `origin/feat/recepcionista`.
