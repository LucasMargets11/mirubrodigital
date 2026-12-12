# PROD-10D3 — Revocación, desactivación y acceso de emergencia WhatsApp

Fecha: 2026-11-29. Rama `feat/recepcionista`, base `57523c7`. Bot sin cambios (`de7e932`).
Frontend, más un único ajuste backend de lectura. Sin modelos, migraciones ni dependencias, sin llamadas a Meta y sin despliegue.

## 1. Problema

- **Después de una cancelación de Recepcionista, no había cómo llegar a los recursos.**
  - Los endpoints restrictivos de 10C3B (revocar, desactivar) funcionan en ese caso, pero el GET de conexiones y la configuración admin responden 404 por `admin_reception_business`.
  - Además, el bloque de Recepcionista se oculta ante ese 404.
- **Resultado:** no había forma visual de revocar ni de desactivar en una emergencia.

## 2. Excepción de seguridad aplicada (backend, mínima)

Se modificó solo el GET existente, `GET …/clients/{id}/whatsapp-connections/`, en `whatsapp_connection_views.py`.

- **El gate normal no cambia:** si `admin_reception_business` resuelve el cliente, la respuesta es la misma de siempre, más `access_scope: "full"`.
- **El fallback de emergencia aplica solo si se cumplen todas estas condiciones:**
  - El gate normal falla.
  - El usuario es **superadmin**.
  - El cliente es HQ (`admin_restrictive_business`, el gate de 10C3B).
  - El cliente tiene al menos un canal registrado, activo o histórico.

  En ese caso responde el mismo contrato con `access_scope: "restrictive_only"`.
- **Sin canales registrados:** sigue siendo `404 client_not_found`, así que un cliente que nunca tuvo conexiones no muestra nada.
- **Sin cambios:**
  - Operations, otros roles internos y los usuarios del comercio siguen con 404 o 403.
  - Los gates de vincular, reverificar, suscribir, rotar, la configuración y la habilitación de la atención siguen con `admin_reception_business`.

`access_scope` es aditivo: los clientes que no lo leen se comportan igual que antes.

## 3. Implementación (frontend)

### 3.1 Acceso de emergencia

- **Montaje:** en la rama «sin Recepcionista» del bloque (`ReceptionistAdminCard`, el 404 de configuración), un superadmin ve, además del alta de 09E, la **misma** `AdminWhatsAppConnectionsSection` en modo `emergency`.
  - No se montan configuración, preparación, consumo ni métricas.
- **Qué muestra según el GET:**
  - Si el GET responde 404, no se muestra nada: el cliente nunca tuvo conexiones.
  - Cualquier otro error se muestra con el estado de error existente. Así un error de resolución comercial no se confunde con ausencia de suscripción.
- **Con `restrictive_only`:**
  - Aviso explícito: «Acceso de emergencia: … Solo se permiten operaciones restrictivas (desactivar canales y revocar autorizaciones)».
  - Sin «Vincular número».
  - Por canal, solo «Desactivar canal» y «Revocar autorización», también con la autorización inválida o vencida.
- **Operations y otros roles:** no se monta ni se consulta nada.

### 3.2 Revocar autorización

- **Disponible:** autorización propia del comercio no revocada. No para la de plataforma ni para una ya revocada.
- **Modal:**
  - Muestra comercio, id de la autorización y **todos** los canales que la usan, incluidos los desactivados.
  - Explica que es **terminal** (no se rota ni reactiva), **local** (no revoca el token en Meta) y que se conservan la autorización, los canales y el historial.
  - Motivo obligatorio, de 1 a 255 caracteres.
- **Llamada:** `POST …/authorizations/{id}/revoke/` con el body exacto `{reason}`.
- **Resultados:**
  - `revoked`: «Autorización revocada localmente: N canales dejan de recibir la credencial. El token sigue válido en Meta…».
  - `already_revoked`: «ya estaba revocada: no se cambió nada».
- **No exige pausa:** no muestra aviso de atención y nunca la toca.

### 3.3 Desactivar canal

- **Disponible:** canal activo, con cualquier autorización: propia, inválida, vencida, revocada o de plataforma.
- **Modal:**
  - Muestra comercio, Phone Number ID y WABA.
  - Explica que el canal deja de recibir la credencial y los demás no cambian.
  - Se conserva el historial y no se revoca la autorización compartida.
  - No desuscribe el webhook.
  - El número **no podrá volver a vincularse** con el alta normal.
- **Llamada:** `POST …/{channel_id}/deactivate/` con el body exacto `{reason}`.
- **Resultados:** `deactivated` y `already_inactive`.
- **No exige pausa.**

### 3.4 Consistencia

Se reutiliza todo lo de 10D2:

- Una operación a la vez en la sección; también bloquea vincular.
- `pendingRef` contra el doble envío.
- Sin estado optimista ni reintentos.
- Tras cualquier respuesta se invalida `adminWhatsAppConnectionsKey`, la misma query que el checklist cuando el bloque completo está montado.
- La tabla `whatsAppFailure` maneja los errores.
- El aislamiento entre clientes viene del `key={client.id}` existente del bloque.
- `automatic_attention_enabled` no se modifica nunca.

## 4. Componentes reutilizados

- **Sin cambios de diseño:**
  - `AdminWhatsAppConnectionsSection` (prop `emergency`, lectura de `access_scope`) y `AdminWhatsAppChannelActions` (prop `restrictiveOnly`, dos acciones nuevas).
  - `channelActions` extendido.
  - `Modal`, `Button`, `adminWhatsAppConnectionsKey`, `apiPost`, `whatsAppFailure`, `admin_restrictive_business` y `_service_error`.
- **Extraído de `CredentialFields`** (la duplicación ya era real): `ReasonField` y `validateReason`. Ahora los usan vincular, rotar, revocar y desactivar.
- **Nuevo:**
  - Dos funciones de API (`revokeAdminWhatsAppAuthorization`, `deactivateAdminWhatsAppChannel`) y dos tipos de respuesta.
  - `access_scope` en el tipo del GET.
  - El fallback de lectura y la función `_is_superadmin` en la vista.

## 5. Tests

### Backend

`apps/leads/tests/test_admin_whatsapp_emergency_10d3.py`: 8 tests.

- `full` con Recepcionista vigente, para superadmin y operations.
- `restrictive_only` con Recepcionista cancelada, sin secretos.
- Operations, support y comercio no se amplían.
- Clientes sin historia, sucursales e inexistentes dan 404.
- Alcanza con historia inactiva.
- Vincular, verificar, suscribir, rotar y la configuración siguen en 404, sin llamar a Meta.
- Revocar y desactivar funcionan sin tocar la atención.

Se ajustó un test de 10C3B que afirmaba que el GET era 404 tras cancelar. Ahora afirma `restrictive_only` para superadmin, 404 para operations y 404 para vincular.

### Frontend

- **`admin-whatsapp-restrictions.test.tsx`:** 15 tests.
  - **Emergencia:** solo acciones restrictivas, con aviso, sin vincular ni configuración, también con la autorización inválida. Operations no consulta. Sin conexiones no hay sección vacía. Un error 500 no se confunde con ausencia. Las operaciones funcionan y refrescan.
  - **Revocar:** autorización y todos los canales (sin los de otra autorización), terminal y local, validación del motivo, body exacto, `revoked` y `already_revoked`. Sin pausa ni PATCH. Plataforma y revocadas no la ofrecen. 4 errores con refresco y sin reintento.
  - **Desactivar:** comercio, número, WABA y efectos («no podrá volver a vincularse»), sin pausa, `deactivated` y `already_inactive`. Doble envío y bloqueo de la sección. Una respuesta tardía tras cambiar de cliente no lo afecta.
- **Ajuste en 10D2:** la matriz de disponibilidad suma las acciones restrictivas.
- **Mutaciones de control:**
  - Si se muestra la sección ante un 404, falla «sin conexiones históricas».
  - Si se ignora `restrictive_only`, falla el test de emergencia.

## 6. Regresiones

| Suite | Resultado |
|---|---|
| Backend: dirigidos 10D3 + 10C3B | 32/32 |
| Backend: `apps.leads` completo | 1119, con 1 falla que era el test de 10C3B ajustado arriba; corregido y verificado |
| `manage.py check` | Sin problemas |
| `makemigrations --check` | Sin cambios |
| Vitest admin + Recepcionista (`--maxWorkers=2`) | **306/308**. Las 2 fallas son las preexistentes de `notificaciones-content` |
| Vitest amplia de cierre de PROD-09 (`src/components`, `src/features` con Leads, `src/app`) | **1649/1661**. Las 12 fallas son **las mismas 12 del baseline `57523c7`**, verificado apartando los cambios (baseline: 1634/1646). Sin fallas nuevas |
| TypeScript | 0 errores |
| ESLint en los archivos tocados | Sin problemas |

## 7. Riesgos

- **Alcance del fallback:** un superadmin puede leer las conexiones de un HQ con historia de canales aunque no tenga Recepcionista. Es lectura de metadatos, sin tokens, y la UI solo ofrece operaciones restrictivas. El backend de esas operaciones ya aceptaba ese caso (10C3B).
- **El checklist no se monta en emergencia,** porque no hay configuración: no hay nada que actualizar ahí.
- **No verificado en un navegador real.**
- **Pendiente:** la recuperación explícita de números con historia, una reactivación o transferencia, sigue fuera de alcance.

## 8. HEAD

HEAD final: el commit de este reporte en `origin/feat/recepcionista`.
