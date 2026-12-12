# ADMIN-AUTH-01D — Refresh y revocación de sesiones de Platform Admin

Fecha: 2026-12-03 · Rama: `feat/recepcionista` · Base: ADMIN-AUTH-01C (`eeefdc3`)

Alcance: solo backend. No incluye la renovación en el frontend (A6) ni W2.

## Persistencia

No hay tablas ni migraciones nuevas. Se reutilizan dos piezas de SimpleJWT:

- `OutstandingToken` registra cada refresh token.
- `BlacklistedToken` registra la revocación.

Hay un nuevo claim firmado, `sid`. Es el id de la sesión y vale el `jti` del refresh emitido en el login. Se conserva en cada rotación y en `mfa-confirm`, y el access token lo copia.

`issue_admin_tokens` ahora guarda en `OutstandingToken.token` el token final. Antes guardaba la versión previa a los claims de admin. Esto permite encontrar todos los tokens de una sesión.

Los tokens emitidos antes de 01D no traen `sid` y no se renuevan. Duran como máximo 4 h, así que en ese plazo dejan de existir.

## `POST /api/v1/platform-admin/auth/refresh/`

Lee el refresh token de la cookie `refresh_token`. Si es válido, devuelve 200 con:

```json
{"status": "refreshed", "access_expires_at": <epoch>, "session_expires_at": <epoch>}
```

y emite cookies nuevas con:

- el mismo `sid`, `auth_time` y `auth_method` que la sesión original;
- un refresh token cuyo vencimiento es `auth_time + 4 h` (tope absoluto, no se extiende);
- un access token de 15 min como máximo, nunca más allá de ese tope.

El refresh token presentado queda revocado en la misma transacción.

Las reglas de validez son las mismas que en la API de admin. Salen de `admin_session_problem`, una función compartida con `IsPlatformStaff`.

Todos los errores son 401 con `{"detail", "code"}`. Se dividen en dos grupos.

**Sin tocar las cookies ni revocar nada.** Las cookies pueden pertenecer a otra sesión válida o a la renovación concurrente que ganó.

| `code` | Cuándo ocurre |
|---|---|
| `missing_cookie` | No hay cookie `refresh_token` |
| `invalid_token` | Firma o vencimiento inválidos, token comercial, token legacy, token sin `sid`, o un access token usado como refresh |
| `mfa_incomplete` | Token de bootstrap |
| `unknown_token` | El token no figura en `OutstandingToken` |
| `revoked` | Token ya rotado (por replay o por perder una carrera) o sesión cerrada |

**Sesión muerta.** Se revoca la sesión entera y se limpian las cookies.

| `code` | Cuándo ocurre |
|---|---|
| `inactive_user` | Usuario inexistente o inactivo |
| `role_revoked` | Perfil sin staff o con rol interno desconocido |
| `mfa_reset` | El perfil ya no tiene MFA activo |
| `session_expired` | Se superó el tope absoluto |

Un cambio de rol entre roles internos válidos no corta la sesión. Los permisos se releen del perfil en cada request.

## `POST /api/v1/platform-admin/auth/logout/`

- Toma la sesión del refresh token, aunque ya esté rotado. Si no hay refresh legible, usa el access token.
- Revoca todos los refresh tokens vivos de esa sesión, incluido uno recién emitido por una renovación concurrente.
- Limpia las cookies.
- Siempre responde 200 y es idempotente.
- No toca otras sesiones del mismo usuario ni tokens comerciales.

## Reset de MFA (`mfa-disable`)

Revoca todas las sesiones de admin del usuario y limpia las cookies. Volver a enrolar el MFA no revive esas sesiones.

## Concurrencia

Refresh, logout y reset de MFA toman primero el lock de la fila `AccountProfile` del usuario (`FOR NO KEY UPDATE`) y hacen todo en una transacción. Las intercalaciones posibles se resuelven así:

| Carrera | Resultado |
|---|---|
| Refresh contra refresh con el mismo token | Gana uno. Los demás reciben `revoked` y no tocan las cookies de la ganadora. |
| Refresh gana y luego llega el logout | El logout espera el lock, ve el refresh nuevo ya confirmado y lo revoca. |
| Logout gana y luego llega el refresh | El refresh encuentra su token revocado. |

Ninguna intercalación deja vivo un refresh de una sesión cerrada.

Los tests con hilos sobre PostgreSQL real lo verifican. Si se quita el lock, los 5 tests de concurrencia fallan: aparece un blacklist duplicado y un refresh sobrevive al logout.

## Vigencia residual del access token

Los access tokens no tienen estado en el servidor. Uno ya emitido sigue siendo aceptado hasta su `exp`: 15 min como máximo y nunca más allá del tope absoluto, aunque se haya hecho logout. Esto incluye el caso en que la respuesta de una renovación concurrente llega al navegador después de la del logout.

En cambio, `IsPlatformStaff` relee el usuario, el rol y el MFA en cada request. Si cualquiera de los tres deja de ser válido, el access token se rechaza de inmediato.

Ningún token de una sesión cerrada puede renovarse. El frontend (A6) debería serializar el refresh y el logout entre pestañas, por ejemplo con Web Locks.

## Tests

`apps.accounts.tests.test_admin_session_01d` tiene 31 tests y cubre:

- rotación;
- replay;
- tope absoluto, también cuando `exp` es largo;
- separación de tokens comerciales, legacy, bootstrap y sin `sid`;
- cambio de rol;
- usuario inactivo;
- reset de MFA y re-enrolamiento;
- logout: idempotencia, con un token ya rotado, solo con el access token, y acceso residual;
- 5 tests de concurrencia real sobre PostgreSQL.

Regresión: 35 módulos de admin y auth, 829 tests OK.
