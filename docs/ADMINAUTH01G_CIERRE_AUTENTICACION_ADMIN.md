# ADMIN-AUTH-01G — Cierre de la autenticación de Platform Admin

Rama `feat/recepcionista`, sobre 01F.1 (`bb8e808`). Sin tablas nuevas ni servicios nuevos.

## Cambios de seguridad

| Tema | Antes | 01G |
|---|---|---|
| Access después de logout / reset de MFA / cambio de contraseña | Seguía valiendo hasta su `exp` (≤ 15 min) | Muere en el acto: `IsPlatformStaff` exige que el `sid` del access tenga un refresh de admin vivo (`admin_sessions.admin_session_is_live`, sobre `OutstandingToken`/`BlacklistedToken` de SimpleJWT) |
| Re-enrolar MFA | El access con `mfa=True` volvía a valer al reactivarse el MFA | La revocación ya lo mató. Además, la huella `cfp` incluye `mfa_enrolled_at`: un reset o re-enrolamiento hecho por fuera de las vistas (shell, Django admin) también invalida todos los tokens previos |
| Renovación tardía (la respuesta del refresh llega después del logout) | El access entregado valía 15 min | El logout ya revocó el refresh emitido, así que el access entregado no vale |
| Respuesta a una sesión muerta | 403: el panel mostraba «Acceso restringido» con un link a `/app` | 401 (`AuthenticationFailed`), así que el panel renueva o vuelve a `/admin/login`. Rol de staff revocado, token comercial o de bootstrap fuera del enrolamiento: sigue en 403 |
| CSRF (cookies `SameSite=Lax`, sin token CSRF) | Un POST desde otro subdominio del mismo site viajaba con las cookies | En los métodos no seguros de la API admin y en login/MFA/refresh/logout: si llega `Origin` (o `Referer`), debe estar en `CORS_ALLOWED_ORIGINS`/`CSRF_TRUSTED_ORIGINS`; si no, 403. `Origin: null` se rechaza. Una request sin ninguno de los dos se acepta (cliente no navegador) |
| `MFA_BOOTSTRAP_ENABLED` | Default `true` | Default = `DEBUG` (fail-closed en producción) + check de deploy `accounts.W001` |

Los motivos de sesión muerta salen de una sola fuente, `platform_permissions.ADMIN_SESSION_DEAD_REASONS`, compartida por la API de admin y la renovación. El subconjunto que responde 401 es `ADMIN_SESSION_ENDED_REASONS`.

## Carreras verificadas (PostgreSQL real, con hilos)

Todas toman el mismo lock: `AccountProfile` `FOR NO KEY UPDATE`.

- refresh contra refresh
- refresh contra logout
- logout contra cambio de contraseña
- reset de MFA contra cambio de contraseña
- refresh contra reset de MFA
- renovación tardía contra logout

En todos los casos ninguna intercalación deja una sesión viva ni un access usable.

## Enrolamiento inicial (procedimiento seguro)

1. Crear el usuario staff como hoy (shell o Django admin; `is_platform_staff` + rol interno).
2. En el entorno, con la API detenida: `MFA_BOOTSTRAP_ENABLED=true`. `check --deploy` muestra `accounts.W001` mientras esté así.
3. El primer superadmin entra por `/admin/login` y completa el enrolamiento en `/admin/mfa-setup`. El token de bootstrap solo sirve para enrolar.
4. Apenas un staff tiene MFA, el bootstrap queda cerrado aunque la variable siga en `true` (`is_mfa_bootstrap_open`).
5. Confirmar con `python manage.py check_mfa_bootstrap`, volver a poner `MFA_BOOTSTRAP_ENABLED=false` (o quitar la variable) y recrear la API. El bootstrap se reabriría si todos los staff perdieran el MFA.

## Atributos de cookies

- `access_token` / `refresh_token`: `HttpOnly`, `Secure` (default `not DEBUG`), `SameSite=Lax` (`COOKIE_SAMESITE`), `path=/`.
- El `max_age` de cada cookie es igual al `exp` de su token (access ≤ 15 min, refresh ≤ tope absoluto de 4 h).
- Ningún token se guarda en web storage.

## Riesgos residuales

- **Primer deploy de 01F.1/01G:** las sesiones abiertas no tienen `cfp`, así que todos los admins re-loguean una vez.
- **Origen permitido en producción:** `CORS_ALLOWED_ORIGINS` (o `CSRF_TRUSTED_ORIGINS`) tiene que incluir el origen exacto del panel. Si falta, el panel ya no funcionaría hoy por CORS con credenciales; con 01G, además, los POST de admin dan 403.
- **Costo de la validación:** cada request admin hace una consulta extra (refresh vivos del usuario, índice por `user_id`). Depende de que Celery Beat corra `accounts.flush_expired_tokens` (ya programado).
- **Fetch interrumpido:** si un refresh se aborta en el cliente (timeout de 15 s) después de que el servidor rotó, la pestaña conserva un refresh ya revocado y termina en el login. Es seguro, pero obliga a re-loguear.
- **Pantallas que no cargan:** `cancel-subscription-modal` y la creación de notas de suscripción usan `fetch('/api/v1/...')` relativo, que apunta al origen de Next y no a la API. Es un defecto funcional previo, fuera de alcance.
- **Rate limiting:** depende de la caché (Redis). Si Redis se vacía, se reinician los contadores de lockout.

## Validación (2026-12-03)

- **Backend completo** (`apps.accounts` + `apps.billing` + `apps.leads`): 3298 tests.
  - Las fallas restantes (25 fallas + 59 errores en 24 módulos: POS/empleados, MercadoPago V2, cancelaciones, backfills, migraciones) son idénticas sobre `bb8e808`: preexistentes.
  - `test_effective_expiry_is_brought_forward_never_extended` falló una vez por 1 s y pasó 3/3: intermitente.
- **Suites admin/auth** 01B–01G: OK.
- **Web**:
  - vitest admin: 361/363. Las 2 fallas de `notificaciones-content` ya existen en `8128fbe`, antes de 01A.
  - `tsc --noEmit --incremental false`: OK.
  - eslint: solo el error preexistente de `inbox-poll.test.tsx`.
  - Build Docker `runner` (pnpm `--frozen-lockfile` + `next build`): OK al segundo intento. El primero falló por la descarga de Google Fonts, el fallo intermitente conocido.
