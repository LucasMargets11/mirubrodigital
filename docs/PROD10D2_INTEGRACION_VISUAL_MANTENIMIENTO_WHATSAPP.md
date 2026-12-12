# PROD-10D2 — Integración visual de reverificación, webhook y rotación WhatsApp

Fecha: 2026-11-29. Rama `feat/recepcionista`, base `1c05582`. Bot sin cambios (`de7e932`).
Solo frontend de Mi Rubro. Consume únicamente los endpoints de 10C2 y 10C3A. Sin endpoints, modelos, migraciones ni dependencias nuevas, sin llamadas reales a Meta y sin despliegue.

## 1. Implementación

Todo está dentro de la sección existente «Conexiones WhatsApp». Cada canal suma una fila de acciones (`AdminWhatsAppChannelActions`), visible solo para superadmin: es el mismo `canLinkWhatsApp` de 10D1, que se calcula en `page.tsx`. No hay pantallas, Providers ni QueryClients nuevos.

**Disponibilidad:** es una guía visual; el backend decide.

| Canal | Acciones |
|---|---|
| Activo, autorización propia activa y vigente | Verificar en Meta · Suscribir webhook (si la instancia está habilitada) · Rotar credencial |
| Activo, autorización propia inválida o vencida | Rotar credencial, con la aclaración «rotala para recuperarla» |
| Autorización revocada | Ninguna |
| Autorización de plataforma | Ninguna (con aclaración) |
| Canal desactivado | Ninguna |

### 1.1 Verificar en Meta

- Envía `POST …/whatsapp-connections/{channel_id}/verify/` con body `{}`, sin pedir token.
- Mientras procesa, el botón muestra «Verificando…» y queda deshabilitado.
- **Éxito:** «Recursos verificados en Meta el … No confirma que el número reciba mensajes ni que el agente responda.»
- **Errores:** autorización vencida, inválida o revocada, cambio concurrente, Meta, 403 y 429.

### 1.2 Suscribir webhook

- Se confirma en el `Modal` existente, que muestra comercio, Phone Number ID y WABA, y explica que la suscripción afecta a **toda la WABA**, que no se sobrescriben callbacks ajenos y que no habilita la atención ni confirma mensajes.
- **Atención habilitada:** el modal avisa que hay que pausarla desde «Preparación del agente». Nunca se toca el interruptor.
- **Llamada:** `POST …/{channel_id}/subscribe-webhook/` con body `{}`.
- **Resultados:**
  - `subscribed`: «quedó suscripta a la WABA (confirmado con una lectura posterior)».
  - `already_subscribed`: «ya estaba suscripta: no se hizo ningún cambio en Meta».
- **Errores:**
  - Override existente, WABA compartida con otro cliente, atención habilitada, Meta transitorio.
  - `webhook_subscription_unconfirmed` y `webhook_subscribed_not_recorded`: explican que el resultado en Meta puede haber cambiado y piden «Verificar en Meta» antes de reintentar.

### 1.3 Rotar credencial

- **El modal muestra:** la autorización (id) y **todos los canales** del cliente que la comparten, incluidos los desactivados, marcados «no se verifica».
- **Aclara que:**
  - Se reemplaza la credencial **compartida**, no solo la del número.
  - Mi Rubro verifica el token nuevo para cada canal activo.
  - El token anterior **no se revoca en Meta**.
  - Ante una falla, la credencial anterior queda intacta.
- **Campos:** token y motivo, con los mismos `CredentialFields` que vincular.
- **Llamada:** `POST …/authorizations/{authorization_id}/rotate/` con el body exacto `{access_token, reason}`.
- **Éxito:** «Credencial reemplazada y verificada para N canales. El token anterior no se revocó en Meta…»
- **Recuperación:** se ofrece para autorizaciones inválidas o vencidas. Las revocadas y las de plataforma no se ofrecen.
- **Atención:** se avisa si está habilitada; el backend la exige pausada.

### 1.4 Consistencia y actualización

- **Refresco tras cualquier respuesta, también un error:** se invalida `adminWhatsAppConnectionsKey(businessId)`, la misma query que lee el checklist. Una negativa de Meta puede haber invalidado la autorización o la evidencia local (10C2), y también hay que reflejar las fallas parciales de la suscripción.
- **Sin cambios optimistas ni reintentos automáticos.**
- **Una operación a la vez en toda la sección:** mientras una request está en curso se deshabilitan las demás acciones, incluido «Vincular número». Cada operación también se protege del doble envío (`pendingRef`).
- **Cambio de cliente:** el detalle ya monta el bloque con `key={client.id}` (08C), así que la sección, sus estados y su QueryClient se rehacen. Una respuesta tardía del cliente anterior no modifica nada visible.
  - El test lo verifica también al volver a un cliente con configuración en caché.
  - Una mutación de control lo confirma: sin esa `key`, el test falla. Al principio había agregado otra `key` en la sección, pero era redundante y la quité.
- **No se toca la configuración del agente.**

## 2. Componentes reutilizados y extraídos

- **Reutilizados:**
  - `AdminWhatsAppConnectionsSection`, `adminWhatsAppConnectionsKey` y `Modal`, `Button`, `StatusBadge`.
  - `apiPost` / `ApiError`, `errorCode`, `attentionStateOf`.
  - El patrón de secretos de 10D1.
- **Extraído porque había duplicación real:** `components/admin/whatsapp-admin-shared.tsx`.
  - La tabla de errores `whatsAppFailure`, que antes era la de vincular y ahora suma los códigos de 10C2 y 10C3A.
  - `validateCredential`.
  - Los campos de token y motivo (`CredentialFields`) y las clases de los inputs.
  - Vincular (10D1) se reescribió sobre esas piezas, con el mismo comportamiento y los mismos textos: sus 22 tests pasan sin cambios.
- **Nuevos:**
  - `components/admin/admin-whatsapp-channel-actions.tsx`.
  - Tres funciones de API (`verifyAdminWhatsAppChannel`, `subscribeAdminWhatsAppWebhook`, `rotateAdminWhatsAppAuthorization`).
  - Dos tipos de respuesta y el body de rotación.

## 3. Contratos

| Operación | Request | Respuesta usada |
|---|---|---|
| Verificar | `POST …/whatsapp-connections/{channel_id}/verify/` `{}` | `channel.meta_verification.verified_at` |
| Suscribir | `POST …/{channel_id}/subscribe-webhook/` `{}` | `outcome`: `subscribed` \| `already_subscribed` |
| Rotar | `POST …/authorizations/{authorization_id}/rotate/` `{access_token, reason}` | `channels.length` |

Los errores siempre son `{code, detail, field, retryable}`, y se muestran con textos propios, nunca con el `detail` del backend para los códigos de Meta.

## 4. Seguridad

- **El token de la rotación vive solo en el estado local del componente:**
  - No usa `useMutation`, así que no llega a la mutation cache, y no entra en ninguna query.
  - No va en la URL ni en storage. Es un campo `password` con `autoComplete="new-password"`.
- **Se borra:** al cerrar, ante cualquier respuesta (éxito o error, conservando el motivo) y al cambiar de cliente, porque el bloque se remonta.
- **Comprobado por tests:** el token no aparece en storage, URL, consola, DOM ni en las caches de query o mutation de ningún QueryClient.
- **Verificar y suscribir** no envían ningún secreto.

## 5. Tests

`components/admin/__tests__/admin-whatsapp-channel-actions.test.tsx`: 28 tests.

- **Disponibilidad:** operations sin acciones; matriz por estado: vigente, vencida, inválida, revocada, plataforma, desactivado, instancia deshabilitada.
- **Verificar:**
  - Body `{}` y ruta exacta.
  - «Verificando…», bloqueo de las otras acciones y de vincular, una sola llamada.
  - Éxito sin afirmar funcionamiento; refresco tras éxito y tras negativa.
  - 7 errores.
- **Suscribir:**
  - El modal muestra comercio, número, WABA y el alcance «toda la WABA»; nada se envía sin confirmar.
  - `subscribed` y `already_subscribed`.
  - Atención habilitada, sin PATCH.
  - 5 errores, incluidos override, WABA compartida y las 2 fallas parciales, con refresco.
- **Rotar:**
  - Autorización y canales compartidos (incluido el desactivado, excluida otra autorización).
  - Body exacto y aviso de no revocación en Meta.
  - Recuperación de una inválida.
  - Validación, doble envío y token borrado tras la respuesta.
  - 5 errores que conservan la credencial; cierre limpio y ausencia de secretos.
- **Cambio de cliente:** una respuesta tardía no afecta al cliente actual, también con configuración en caché.

**Regresiones:**

| Chequeo | Resultado |
|---|---|
| 10D1 (`admin-whatsapp-link.test.tsx`) | 22/22, sin cambios |
| Vitest `src/components/admin`, `src/features/reception`, `src/app/admin` (`--maxWorkers=2`) | **291/293** |
| TypeScript | **0 errores**, igual que el baseline |
| ESLint sobre los archivos nuevos y modificados | Sin problemas |

Las 2 fallas de Vitest son `notificaciones-content` (mark-read y archive), las mismas que ya fallaban en el baseline (registrado en 10D1).

## 6. Riesgos

- **No verificado en un navegador real:** solo Vitest y jsdom.
- **La disponibilidad de acciones se basa en la última lectura.** Un estado que cambió en el medio lo resuelve el backend, con un error y el refresco posterior.
- **Token anterior vivo en Meta:** la rotación no lo revoca allá. La UI lo avisa, pero depende del operador.
- **Fuera de alcance (10D3):** revocación local y desactivación de canales todavía no tienen UI.

## 7. HEAD

HEAD final: el commit de este reporte en `origin/feat/recepcionista`.
