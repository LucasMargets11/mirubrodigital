"""
Helpers de tests para Platform Admin (ADMIN-AUTH-01C).

Desde 01C las vistas de admin exigen un access token emitido por el login de
admin con MFA completado (`IsPlatformStaff`). `force_authenticate(user=...)`
sin token ya no alcanza: estos helpers emiten un token real con
`issue_admin_tokens` (mismos claims y firma que producción) y marcan el MFA
del staff como activo, que es el estado de cualquier admin que pasó el login.
Solo para tests: no se importa desde código de producción.
"""
from __future__ import annotations

from apps.accounts.admin_tokens import AUTH_METHOD_TOTP, issue_admin_tokens


def enroll_admin_mfa(user) -> None:
    """Deja el MFA del staff como activo (sin tocar usuarios no staff)."""
    from apps.accounts.models import AccountProfile

    AccountProfile.objects.filter(
        user_id=user.pk, is_platform_staff=True, mfa_enabled=False,
    ).update(mfa_enabled=True)


def admin_access_token(user, *, auth_method: str = AUTH_METHOD_TOTP):
    if auth_method == AUTH_METHOD_TOTP:
        enroll_admin_mfa(user)
    return issue_admin_tokens(user, auth_method=auth_method).access


def force_admin_authenticate(client, user, *, auth_method: str = AUTH_METHOD_TOTP) -> None:
    """`client.force_authenticate` con un token de admin real (None = logout)."""
    if user is None:
        client.force_authenticate(user=None)
        return
    token = admin_access_token(user, auth_method=auth_method)
    # Instancia recién leída: la que crea el post_save cachea un perfil viejo
    # que las vistas (request.user.account_profile) leerían.
    fresh = type(user).objects.get(pk=user.pk)
    client.force_authenticate(user=fresh, token=token)
