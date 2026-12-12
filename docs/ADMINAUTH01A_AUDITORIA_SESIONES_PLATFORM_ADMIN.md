# ADMIN-AUTH-01A — Auditoría de sesiones de Platform Admin

Fecha: 2026-12-03 · Rama: `feat/recepcionista` @ `8128fbe` · Solo auditoría: sin cambios de código, configuración, bases ni entornos.

## 1. Causa raíz

**La web nunca renueva la sesión.** Ningún archivo de `apps/web` llama a `/api/v1/auth/refresh/` y nunca lo hizo: `git log -S "auth/refresh" -- apps/web` no devuelve nada. Platform Admin tampoco tiene un endpoint de refresh propio. El access token dura 15 min, tanto en el JWT como en la cookie. Al vencer, el navegador descarta la cookie `access_token` y el siguiente render SSR de `/admin/*` termina en `redirect('/admin/login')`.

Cadena con evidencia:

| # | Hecho | Evidencia |
|---|---|---|
| 1 | El access de admin vence a los 15 min, cookie y JWT por igual | `platform_auth_views.py:63` `ADMIN_ACCESS_TOKEN_MINUTES=15`, `:192` `max_age`; `settings.py:221` `ACCESS_TOKEN_LIFETIME_MINUTES=15` (también en `.env.example` y en el `.env` local) |
| 2 | Las rutas de admin no incluyen refresh | `platform_admin_urls.py:86-92`: login, mfa-*, logout |
| 3 | El cliente web no maneja 401 ni renueva | `lib/api/client.ts` (`apiFetch` lanza `ApiError`), `lib/admin/client.ts`, `lib/api/server.ts` (`serverApiFetch` lanza) |
| 4 | El layout de admin redirige si `/auth/me/` falla | `app/admin/layout.tsx`: `getSession()` → `null` → `redirect('/admin/login')` |
| 5 | Con solo la cookie de refresh, `/platform-admin/me/` y `/auth/me/` devuelven 401 | R2 |
| 6 | Un POST de refresh recuperaría la sesión | R2c |

**Por qué se percibe como «10–15 min»:** el corte ocurre exactamente 15 min después del login, no por inactividad. El usuario lo nota en la siguiente navegación o `router.refresh()`. Entre el vencimiento y esa navegación, las llamadas del cliente devuelven 401 y se muestran como estados de error.

El panel comercial (`/app`) tiene el mismo hueco porque usa el mismo `getSession()` y no hay refresh. Queda fuera de alcance: no se toca Gestión Comercial.

## 2. Hallazgos adicionales (riesgos)

| ID | Severidad | Hallazgo | Evidencia |
|---|---|---|---|
| H1 | **Alta (seguridad)** | Un usuario staff con MFA activo puede entrar por el login comercial `/auth/login/` con contraseña sola. Ese token pasa `IsPlatformStaff`, así que el MFA de admin se puede saltear. | R5b; `platform_permissions.py:12-25` solo mira `is_platform_staff`; `views.py` LoginView no distingue staff |
| H2 | Alta (datos), es W2 | `GET /auth/me/` con un staff sin membership crea el negocio «<Nombre> HQ» (status onboarding) y su Membership owner. El layout de admin llama a `/auth/me/` en cada render. | R5; `views.py` `MeView` → `_ensure_membership` (`:106-135`); `app/admin/layout.tsx` |
| H3 | Media | El JWT de refresh de admin vale 7 días en el servidor; solo la cookie dice 4 h. Un refresh robado sirve 7 días. | R1: refresh `exp-iat = 604800`, cookie `max-age = 14400` |
| H4 | Media | Si el admin usara `/auth/refresh/` (comercial), su sesión pasaría a cookies de 7 días, perdiendo el tope de 4 h. | R2c: nueva `max-age = 604800` |
| H5 | Media | El logout de admin no revoca el refresh (el comercial sí). El token sigue sirviendo después del logout. | R4; `platform_auth_views.py:723-740` vs `views.py` `LogoutView` |
| H6 | Media (multi-pestaña) | Rotación + blacklist: si dos pestañas renuevan con el mismo refresh, la segunda recibe 401 **y borra las cookies**, incluidas las nuevas que acaba de guardar la primera (el cookie jar es compartido). Resultado: logout global. | R3; `views.py` `RefreshView` → `_clear_session_cookies` en `invalid_token` |
| H7 | Baja | Los tokens de admin no registran que se completó MFA ni el momento del login. No hay tope absoluto de sesión: cada rotación arranca de cero. | `RefreshToken.for_user(user)` sin claims (`:376`, `:481`, `:559`) |
| H8 | Baja | `MFA_BOOTSTRAP_ENABLED` vale `'true'` por defecto en `settings.py:701`. Si falta en el env, el bootstrap queda activo. El `.env` local lo pone en `false`. | settings |

## 3. Pruebas reproducibles

Archivo: [`docs/ADMINAUTH01A_REPRO_TESTS.py`](ADMINAUTH01A_REPRO_TESTS.py). Los asserts describen el comportamiento **actual**. Se ejecutó copiándolo a `apps/accounts/tests/` dentro de un contenedor con `postgres:16-alpine` (tmpfs) y `redis:7-alpine` descartables: 8/8 OK.

```
[R1]  access cookie max-age = 900 | access JWT exp-iat = 900 | refresh cookie max-age = 14400 | refresh JWT exp-iat = 604800
[R2]  solo refresh cookie -> platform-admin/me 401 | auth/me 401
[R2b] access vencido -> platform-admin/me 401
[R2c] tras POST auth/refresh -> platform-admin/me 200 | refresh cookie max-age nueva = 604800
[R3]  refresh concurrente: pestaña1 200 | pestaña2 401 | pestaña2 borra cookies: True
[R4]  refresh tras logout admin -> 200
[R5]  auth/me con staff sin membership -> 200 | negocios creados: 1 [('Ana Admin HQ', 'onboarding')]
[R5b] staff con MFA: login admin pide MFA = True | login comercial -> 200 | platform-admin/me -> 200
```

## 4. Propuesta: corrección mínima en slices

Principios:
- No se alargan los tokens: 15 min de access y tope absoluto de 4 h, que ya es la política documentada en `ADMIN_LOGIN_HARDENING.md`.
- No se toca MFA.
- Se reutilizan `_set_admin_auth_cookies`, `RefreshToken` + blacklist, `RefreshTokenThrottle`, `_audit` y `AccessAuditLog`.

**A1 — Claims de sesión admin (backend).** En los tres puntos donde se emite el token de admin (login bootstrap, mfa-verify, mfa-recovery), un helper agrega `adm=True`, `amr` (`pwd`+`otp`/`recovery`/`bootstrap`) y `auth_time`. Además alinea el JWT de refresh a `ADMIN_REFRESH_TOKEN_HOURS` con `set_exp`. Cierra H3 y sienta la base de H7. Tests: lifetimes y claims.

**A2 — `POST /platform-admin/auth/refresh/` (backend).**
- Lee la cookie y exige `adm`.
- Revalida `is_active` + `is_platform_staff`, y que `mfa_enabled` siga vigente salvo bootstrap.
- Respeta un tope absoluto: `auth_time + ADMIN_REFRESH_TOKEN_HOURS`.
- Blacklistea el token anterior y emite uno nuevo copiando `adm/amr/auth_time`, con `_set_admin_auth_cookies` y auditoría.
- **Si recibe un token ya blacklisteado, devuelve 401 sin borrar cookies** (cierra H6).
- Throttle: reusar `RefreshTokenThrottle` o un scope `admin_refresh`.
- Tests: rotación, reuso, tope absoluto, staff revocado, token comercial rechazado.

**A3 — Logout de admin revoca (backend).** Blacklistea el refresh antes de borrar las cookies, igual que `LogoutView`. Cierra H5.

**A4 — Separación comercial/admin (backend, cierra H1/H4).**
- `IsPlatformStaff` exige además el claim `adm`, así un token del login comercial no abre la API de admin.
- `/auth/refresh/` comercial rechaza tokens con `adm`, para que una sesión admin no salte a 7 días.
- Compatibilidad: las sesiones de admin vivas al deploy pasan a 403 y requieren un re-login. Es un efecto de una sola vez.

**A5 — W2: el admin deja de usar `/auth/me/` (web + backend, cierra H2).**
- `app/admin/layout.tsx` usa solo `getAdminSession()`: un 401 redirige a `/admin/login?next=…` y un 403 muestra `AdminForbidden`.
- `MeView` no llama a `_ensure_membership` para staff sin membership (responde 403 `platform_staff_no_business`).
- Consulta de solo lectura antes del deploy: negocios `* HQ` en `onboarding` cuya única membership es de staff. La limpieza queda como slice aparte y con aprobación.

**A6 — Renovación en el cliente de admin (web, cierra la causa raíz).**
- Un `AdminSessionKeeper` dentro de `AdminShell` renueva ~2 min antes del vencimiento. También renueva al volver el foco o la visibilidad si quedó vencido.
- Single-flight entre pestañas con Web Locks (`navigator.locks.request('mirubro-admin-refresh')`). Dentro del lock primero comprueba `/platform-admin/me/`; si da 200, otra pestaña ya renovó.
- En `/admin/login?next=` se hace un intento silencioso de refresh antes de mostrar el formulario. Esto cubre la pestaña dormida que llega por el redirect SSR.
- Un 401 en las mutaciones de admin hace un refresh y reintenta una sola vez.
- Tests: vitest con fake timers + lock mock.

Orden: A1 → A2 → A3 → A6 resuelven el síntoma. A4 y A5 son seguridad y datos y se pueden desplegar juntos o antes. A4 depende de A1 (claims).

## 5. Decisiones pendientes

- **D1 — Política de inactividad.** ¿El keeper renueva mientras la pestaña esté abierta (sesión de 4 h fijas) o solo si hubo actividad en los últimos N min (inactividad efectiva de 15 min + N)?
- **D2 — Staff en el login comercial.** ¿Se bloquea o se permite sin alcance admin (A4)?
- **D3 — Negocios «HQ» de staff.** ¿Qué se hace con los que ya existen en producción?
