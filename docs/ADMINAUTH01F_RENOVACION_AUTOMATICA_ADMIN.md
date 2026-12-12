# ADMIN-AUTH-01F — Renovación automática de sesiones de Platform Admin

- **Fecha:** 2026-12-03
- **Rama:** `feat/recepcionista`
- **Base:** ADMIN-AUTH-01E (`961d039`)

## Contrato (solo endpoints de admin)

- `GET /api/v1/platform-admin/me/` agrega el campo `auth` con `{access_expires_at, session_expires_at, server_time}` en epoch. Para tokens que no son de admin vale `null`.
- `POST /api/v1/platform-admin/auth/refresh/` agrega `server_time` a su respuesta.

Ninguna de las dos respuestas incluye un token. Los tokens siguen únicamente en cookies HttpOnly.

No se tocaron los endpoints ni la autenticación comercial.

## Frontend

### `lib/admin/session-coordination.ts`

Lógica pura con dependencias inyectadas. Contiene el lock, el estado compartido, el coordinador y el keeper.

**Lock**

- Usa Web Locks con el nombre `mirubro-admin-session`.
- Sin Web Locks, serializa las llamadas dentro de la pestaña. En ese caso el backend resuelve la carrera entre pestañas: la que pierde recibe `revoked` y verifica con `/me/`.

**Estado compartido**

Se guarda en `localStorage` y solo contiene vencimientos (`accessExpiresAt`, `sessionExpiresAt`, `updatedAt`) y la marca de logout. Nunca tokens. Hay un test que lo verifica.

**Renovación**

- Se renueva 120 s antes del vencimiento del access.
- El desfase de reloj del navegador se corrige con `server_time`.
- Dentro del lock se relee el estado compartido. Si otra pestaña ya renovó, se adopta su vencimiento sin llamar al backend, porque las cookies son las mismas.

**Tope absoluto (4 h)**

- En la última ventana el access ya vence junto con la sesión. Ahí no se renueva: al llegar al tope, la sesión termina y se va al login.
- El código `session_expired` del backend se trata igual.

**Carreras**

- Un refresh que recibe `401 revoked` no cierra la sesión. Primero consulta `/platform-admin/me/` con las cookies actuales:
  - 200: otra pestaña ganó la carrera; se adoptan sus vencimientos.
  - 401: la sesión terminó.
  - 403: es un problema de permisos, no de expiración.
- El logout:
  1. Marca `mirubro.admin.logout.v1`. Las demás pestañas reciben un evento `storage`, dejan de renovar y van al login.
  2. Espera el lock (como máximo 5 s) para no superponerse con un refresh en curso.
  3. Llama al endpoint de logout de admin, que revoca toda la sesión aunque haya un refresh en curso (01D).
- Un refresh que termina después de un logout se descarta (`logged_out`).
- Una marca de logout anterior a la carga de la pestaña no afecta a un login nuevo.

**Pestañas suspendidas**

`visibilitychange` (pestaña visible), `focus`, `pageshow` y `online` revalidan la sesión. Solo se renueva si hace falta.

**Red**

- Los errores de red, timeout (15 s), 429 y 5xx se reintentan con backoff de 5, 15, 30 y 60 s, hasta 6 reintentos.
- Después de eso se espera a `online` o a que la pestaña vuelva a estar visible. Nunca se cierra la sesión por un error de red.

**Sin bucles**

- Las llamadas concurrentes en la misma pestaña comparten una sola promesa.
- Entre una programación y la siguiente pasa como mínimo 1 s.
- La sesión termina una sola vez.

### Componentes

**`AdminSessionKeeper`** se monta en `AdminShell` y usa `session.auth`:

- si la sesión terminó, va al login;
- si la respuesta es 403, recarga la página y el layout muestra la pantalla de acceso restringido.

**`AdminSessionRecovery`** es lo que muestra el layout cuando `/me/` devuelve 401 y existe la cookie `refresh_token`. Cubre la recarga de página, la vuelta a una pestaña suspendida y la navegación con el access vencido.

- Intenta una renovación silenciosa y, si funciona, recarga la página una sola vez.
- Si vuelve a dar 401 dentro de los 30 s siguientes, va al login (corta el bucle).
- Si la sesión venció o fue revocada, va al login.
- Ante un error de red muestra "Tu sesión no se cerró" con un botón para reintentar, y reintenta solo al volver la conexión.

Sin la cookie `refresh_token`, el layout redirige al login como antes. Con 403 muestra la pantalla de acceso restringido y nunca intenta renovar.

Se reutilizaron:

- `request` de `lib/admin/client.ts` (ahora acepta `init`);
- `resolveAdminSession` y `ApiError` en el layout;
- `adminLogout`, ampliado con la coordinación.

## Tests

**Web**

| Archivo | Tests |
|---|---|
| `session-coordination` | 27 |
| `session-client` | 6 |
| `admin-session-recovery` | 5 |
| layout | 6 |

Cubren expiración, renovación, múltiples pestañas, concurrencia, logout, pestañas suspendidas, navegación, errores de red, límite absoluto y 403.

En el alcance `src/app/admin`, `src/components/admin` y `src/lib` pasan 415 tests. Fallan 2 en `notificaciones-content`, que ya fallaban antes de este cambio. `tsc` solo muestra los 4 errores previos de `google-place-autocomplete` y `eslint` está limpio.

**Backend**

`test_admin_session_timing_01f` tiene 3 tests. La regresión de 45 módulos de admin y auth da 988 tests, todos OK.

No incluye: cambio de contraseña, ni verificación manual en un navegador real.
