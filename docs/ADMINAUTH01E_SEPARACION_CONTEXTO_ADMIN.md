# ADMIN-AUTH-01E — Separación del contexto administrativo (W2)

- **Fecha:** 2026-12-03
- **Rama:** `feat/recepcionista`
- **Base:** ADMIN-AUTH-01D (`f20d640`)
- **Fuera de alcance:** la renovación automática en el frontend (A6) no se implementa en este slice.

## Auditoría

| Punto | Hallazgo | Acción |
|---|---|---|
| `app/admin/layout.tsx` | Llamaba a `getSession()`, que usa el endpoint comercial `/api/v1/auth/me/`, antes de `getAdminSession()`. Para un usuario staff sin membresía, `_ensure_membership` creaba un negocio "&lt;nombre&gt; HQ" y su membresía. Ese es el problema W2. | Ahora usa solo `resolveAdminSession()`, que consulta `/api/v1/platform-admin/me/`. |
| `getAdminSession()` | Descartaba cualquier error, así que no distinguía una sesión ausente (401) de una sesión sin identidad de admin (403). | Se agregó `resolveAdminSession()`: 401 → login, 403 → pantalla de acceso prohibido. `getAdminSession()` conserva su contrato. |
| `serverApiFetch` | Lanzaba un `Error` sin el status HTTP. | Lanza el `ApiError` ya existente, que también extiende `Error` y conserva el mismo mensaje. Ningún consumidor depende del tipo del error. |
| `CookieJWTAuthentication` | Un token de admin autenticaba en **cualquier** endpoint, incluidos `/auth/me/`, `/auth/switch-business/`, `/auth/change-password/` y toda la API comercial. | Un token con `token_scope` solo autentica en vistas cuyos `permission_classes` incluyen `IsPlatformStaff` o `IsPlatformStaffMFAEnrollment` (`view_requires_platform_admin`). En cualquier otra vista se ignora y la request queda anónima. No se usa `AuthenticationFailed`, para que los endpoints públicos sigan funcionando. |
| `MeView`, `SwitchBusinessView`, `_ensure_membership` | Creaban o devolvían negocios para staff cuando la autenticación era otra, por ejemplo una sesión de Django. | Responden 403 `platform_staff` (`PlatformStaffCommercialSession`). No crean ni tocan negocios, membresías, suscripciones ni cookies. |
| Componentes del panel | Usan los helpers HTTP genéricos (`apiGet`, `apiPost`, `apiPatch`, `ApiError`) solo contra `/platform-admin/*`. No hay refresh comercial ni `useSession`. El logout ya era el de admin. | Sin cambios. |

Cambio de comportamiento: el staff ya no puede usar `/auth/change-password/` con su token de admin. El panel no lo usaba. No existe un endpoint de cambio de contraseña dentro de Platform Admin; queda como gap a decidir.

## Negocios HQ existentes (solo lectura)

No se eliminó, modificó ni reasignó ningún negocio. Para identificarlos más adelante:

```
python manage.py audit_staff_hq_businesses [--json]
```

El comando lista cada membresía de staff junto con:

- el negocio, su estado y su fecha de creación;
- la cantidad de otros miembros y sucursales;
- si tiene suscripción legacy y cuántas suscripciones V2;
- la marca `looks_auto_hq`: el nombre coincide con el que arma `_ensure_membership` y el negocio no tiene otros miembros.

Corre dentro de una transacción `READ ONLY` de PostgreSQL y además hace rollback. La decisión sobre cada negocio queda para un paso manual posterior.

## Tests

**Backend**

- `test_admin_context_01e`: 13 tests.
  - Staff sin membresía: el panel funciona y no se crea ningún `Business`, `Membership` ni `Subscription`.
  - Staff con membresías preexistentes: sus datos no cambian.
  - El token de admin se ignora fuera del panel, tanto en cookie como en `Bearer`.
  - Bootstrap sigue llegando al enrolamiento de MFA.
  - Usuarios comerciales y owners sin cambios.
  - El comando de auditoría no escribe.
- Con el `authentication.py` anterior, 5 de los 13 tests fallan.
- `test_admin_identity_01c`: se actualizó el test de change-password, que ahora espera 401 y contraseña sin cambiar.
- Regresión: 44 módulos de admin y auth, 984 tests, todos OK.

**Web**

- 8 tests nuevos para el resolver y el gate del layout.
- `vitest` sobre `src/app/admin`, `src/components/admin` y `src/lib`: 375 OK. Fallan los 2 tests de `notificaciones-content`, que ya fallaban antes.
- `tsc`: solo los 4 errores previos de `google-place-autocomplete`.
- `eslint` sobre los archivos tocados: limpio.
