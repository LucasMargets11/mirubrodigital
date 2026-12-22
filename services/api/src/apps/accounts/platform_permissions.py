"""
Platform Admin permissions for internal backoffice access.

These permission classes protect /api/v1/platform-admin/ endpoints.
They verify that the user is authenticated AND has is_platform_staff=True
on their AccountProfile, optionally restricting by internal_role.
"""
import time

from django.utils.crypto import constant_time_compare
from rest_framework import exceptions
from rest_framework.permissions import BasePermission
from rest_framework.request import Request

from apps.accounts.admin_tokens import (
    AUTH_METHOD_BOOTSTRAP,
    AdminIdentity,
    credential_fingerprint,
    read_admin_identity,
)


def _current_profile(user):
    """Perfil leído de la base en cada request: el rol, el flag de staff y el
    estado de MFA son los vigentes, no los cacheados en la instancia del
    usuario (el post_save que crea el perfil deja una copia vieja cacheada)."""
    from apps.accounts.models import AccountProfile
    return AccountProfile.objects.filter(user_id=user.pk).first()


def admin_session_problem(user, identity: AdminIdentity | None, profile, *,
                          allow_bootstrap_enrollment: bool = False) -> str | None:
    """ADMIN-AUTH-01C/01D — reglas de una sesión de Platform Admin vigente.

    Fuente única para la API de admin (`platform_admin_identity`, access
    token) y para la renovación (`admin_sessions.rotate_admin_refresh`,
    refresh token). Devuelve None si la sesión es válida o el motivo:

      inactive_user     usuario inexistente o inactivo.
      not_admin_token   token sin claims de admin válidos o de otro usuario.
      session_expired   superó el tope absoluto (auth_time + 4 h).
      role_revoked      perfil sin staff o con rol interno desconocido.
      credentials_changed  (01F.1/01G) la contraseña o el enrolamiento de
                        MFA cambiaron después de emitirse el token (o token
                        previo a 01F.1, sin huella `cfp`).
      mfa_reset         token con MFA pero el perfil ya no tiene MFA activo.
      mfa_incomplete    token de bootstrap fuera del enrolamiento.
      bootstrap_closed  token de bootstrap con el bootstrap ya cerrado.
    """
    if user is None or not getattr(user, 'is_active', False) or getattr(user, 'pk', None) is None:
        return 'inactive_user'
    if identity is None or str(identity.user_id) != str(user.pk):
        return 'not_admin_token'
    if time.time() >= identity.absolute_expiry:
        return 'session_expired'
    if profile is None or not profile.is_platform_staff:
        return 'role_revoked'
    if profile.internal_role not in INTERNAL_ROLE_SECTIONS:
        return 'role_revoked'
    if identity.credential_fp is None or not constant_time_compare(
        identity.credential_fp, credential_fingerprint(user, profile),
    ):
        return 'credentials_changed'
    if identity.mfa:
        if not profile.mfa_enabled:
            return 'mfa_reset'
        return None
    if not (
        allow_bootstrap_enrollment
        and identity.auth_method == AUTH_METHOD_BOOTSTRAP
        and not profile.mfa_enabled
    ):
        return 'mfa_incomplete'
    from apps.accounts.admin_mfa import is_mfa_bootstrap_open
    if not is_mfa_bootstrap_open():
        return 'bootstrap_closed'
    return None


# Motivos que matan la sesión (01D/01G): la renovación la revoca entera.
ADMIN_SESSION_DEAD_REASONS = frozenset({
    'inactive_user', 'role_revoked', 'mfa_reset', 'session_expired', 'credentials_changed',
})
# 01G: la API de admin responde 401 (el panel vuelve al login, nunca a
# "acceso restringido") cuando la sesión terminó. Perder el rol de staff
# sigue siendo 403 (es autorización); token comercial o bootstrap, 403.
ADMIN_SESSION_ENDED_REASONS = (ADMIN_SESSION_DEAD_REASONS - {'role_revoked'}) | {'session_revoked'}


def _admin_identity_or_problem(request: Request, allow_bootstrap_enrollment: bool):
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated or not getattr(user, 'is_active', False):
        return None, 'inactive_user'
    if getattr(user, 'pk', None) is None:
        return None, 'not_admin_token'
    identity: AdminIdentity | None = read_admin_identity(request.auth) if request.auth is not None else None
    if identity is None or str(identity.user_id) != str(user.pk):
        return None, 'not_admin_token'
    profile = _current_profile(user)
    problem = admin_session_problem(user, identity, profile, allow_bootstrap_enrollment=allow_bootstrap_enrollment)
    if problem:
        return None, problem
    # ADMIN-AUTH-01G: el access vale solo mientras su sesión (sid) siga viva:
    # logout, reset de MFA y cambio de contraseña lo cortan en el acto.
    from apps.accounts.admin_sessions import admin_session_is_live
    if not admin_session_is_live(identity.user_id, identity.session_id):
        return None, 'session_revoked'
    return (identity, profile), None


def platform_admin_identity(request: Request, *, allow_bootstrap_enrollment: bool = False):
    """ADMIN-AUTH-01C — identidad de Platform Admin de la request, o None.

    Exige, sin excepciones: usuario autenticado y activo; perfil vigente con
    `is_platform_staff` y un rol interno conocido; un access token emitido
    por el login de admin (`read_admin_identity`: claims firmados y
    consistentes) del mismo usuario; sesión dentro del límite absoluto; MFA
    completado con el MFA todavía activo en el perfil; credenciales sin
    cambios (`cfp`) (`admin_session_problem`); y (01G) la sesión `sid` viva.

    `allow_bootstrap_enrollment` admite además un token de bootstrap (sin
    MFA) solo para completar el enrolamiento: el perfil aún sin MFA y el
    bootstrap todavía abierto (`is_mfa_bootstrap_open`).

    Tokens comerciales, tokens de admin legacy (sin claims), sesiones de
    Django y `force_authenticate` sin token no tienen identidad: None.
    Devuelve (identity, profile).
    """
    result, _ = _admin_identity_or_problem(request, allow_bootstrap_enrollment)
    return result


def _check_platform_admin(request: Request, allow_bootstrap_enrollment: bool) -> bool:
    if not admin_request_origin_allowed(request):
        return False
    result, problem = _admin_identity_or_problem(request, allow_bootstrap_enrollment)
    if result is not None:
        return True
    if problem in ADMIN_SESSION_ENDED_REASONS and getattr(request, 'auth', None) is not None:
        # 401: la sesión de admin terminó (no es falta de permisos).
        raise exceptions.AuthenticationFailed(
            'Sesión de administración inválida o vencida.', code='admin_session_ended',
        )
    return False


# ── Origen de requests con cookies (ADMIN-AUTH-01G, CSRF) ────────────────────

_SAFE_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS', 'TRACE'})


def _allowed_origins() -> set[str]:
    from django.conf import settings
    origins = list(getattr(settings, 'CORS_ALLOWED_ORIGINS', []) or [])
    origins += list(getattr(settings, 'CSRF_TRUSTED_ORIGINS', []) or [])
    return {o.rstrip('/').lower() for o in origins if o}


def admin_request_origin_allowed(request) -> bool:
    """ADMIN-AUTH-01G — defensa CSRF de la autenticación admin por cookies.

    Las cookies de admin son SameSite=Lax y CookieJWTAuthentication no exige
    token CSRF. Un sitio del mismo "site" (otro subdominio) podría disparar
    un POST con las cookies del navegador. Para métodos no seguros, si el
    navegador informa el origen (`Origin`, o `Referer` como respaldo) debe
    ser uno de CORS_ALLOWED_ORIGINS / CSRF_TRUSTED_ORIGINS — los mismos que
    ya habilitan al panel. Sin ninguno de los dos encabezados (clientes no
    navegador, SSR) se acepta: un ataque CSRF siempre viene de un navegador,
    que los envía en POST. `Origin: null` se rechaza.
    """
    if request.method in _SAFE_METHODS:
        return True
    meta = request.META
    origin = (meta.get('HTTP_ORIGIN') or '').strip()
    if not origin:
        referer = (meta.get('HTTP_REFERER') or '').strip()
        if not referer:
            return True
        from urllib.parse import urlsplit
        parts = urlsplit(referer)
        if not parts.scheme or not parts.netloc:
            return False
        origin = f'{parts.scheme}://{parts.netloc}'
    return origin.rstrip('/').lower() in _allowed_origins()


class AdminRequestOrigin(BasePermission):
    """Para las vistas de auth admin sin identidad (login, MFA, refresh,
    logout): mismo control de origen que IsPlatformStaff."""
    message = 'Origen de la solicitud no permitido.'

    def has_permission(self, request: Request, view) -> bool:
        return admin_request_origin_allowed(request)


class IsPlatformStaff(BasePermission):
    """
    Platform staff con identidad administrativa válida y MFA completado
    (ver `platform_admin_identity`). Los permisos de rol (HasInternalRole,
    allowed_internal_roles, chequeos de cada vista) siguen aplicando aparte.
    """
    message = 'Acceso restringido a personal interno de Mi Rubro.'

    def has_permission(self, request: Request, view) -> bool:
        return _check_platform_admin(request, allow_bootstrap_enrollment=False)


class IsPlatformStaffMFAEnrollment(BasePermission):
    """
    Solo para iniciar/confirmar el enrolamiento de MFA: acepta lo mismo que
    IsPlatformStaff y además el token de bootstrap mientras el perfil no
    tenga MFA y el bootstrap siga abierto.
    """
    message = IsPlatformStaff.message

    def has_permission(self, request: Request, view) -> bool:
        return _check_platform_admin(request, allow_bootstrap_enrollment=True)


def view_requires_platform_admin(view) -> bool:
    """ADMIN-AUTH-01E — la vista exige identidad de Platform Admin
    (IsPlatformStaff o IsPlatformStaffMFAEnrollment en permission_classes).
    CookieJWTAuthentication acepta tokens de admin solo en estas vistas."""
    for permission in getattr(view, 'permission_classes', None) or ():
        if isinstance(permission, type) and issubclass(
            permission, (IsPlatformStaff, IsPlatformStaffMFAEnrollment),
        ):
            return True
    return False


class HasInternalRole(BasePermission):
    """
    Restricts access to users with specific internal roles.

    Usage on a view::

        allowed_internal_roles = ['superadmin', 'operations']
        permission_classes = [IsPlatformStaff, HasInternalRole]
    """
    message = 'No tenés permisos para acceder a esta sección.'

    def has_permission(self, request: Request, view) -> bool:
        allowed = getattr(view, 'allowed_internal_roles', None)
        if not allowed:
            return True  # No role restriction specified → pass
        user = getattr(request, 'user', None)
        if not user or not getattr(user, 'pk', None):
            return False
        profile = _current_profile(user)
        if profile is None:
            return False
        return profile.internal_role in allowed


# ── Role → authorized admin sections mapping ─────────────────────────────────
# Used by AdminNavigationView to return only the sections a user can access.

INTERNAL_ROLE_SECTIONS = {
    'superadmin': [
        'dashboard', 'clientes', 'suscripciones', 'soporte',
        'blog', 'reportes', 'configuracion', 'promociones', 'notificaciones',
        # PROD-14 PR 4.1: operación centralizada de WhatsApp.
        'whatsapp',
    ],
    'operations': [
        'dashboard', 'clientes', 'suscripciones', 'reportes', 'notificaciones', 'whatsapp',
    ],
    'support_agent': [
        'dashboard', 'soporte', 'notificaciones',
    ],
    'content_admin': [
        'dashboard', 'blog',
    ],
}


def get_authorized_sections(internal_role: str) -> list[str]:
    """Return the admin sections a given internal role can access."""
    return INTERNAL_ROLE_SECTIONS.get(internal_role, [])
