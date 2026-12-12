"""
ADMIN-AUTH-01D — Renovación y revocación de sesiones de Platform Admin.

Sin persistencia nueva: una sesión es el conjunto de refresh tokens de admin
con el mismo claim `sid` (admin_tokens), registrados por SimpleJWT en
`OutstandingToken` y revocados con `BlacklistedToken`.

Exclusión mutua: renovar, cerrar sesión y resetear MFA toman primero el lock
de la fila `AccountProfile` del usuario (FOR NO KEY UPDATE). Así:

  - Dos renovaciones del mismo refresh: la segunda espera, ve el token ya
    revocado por la primera y es rechazada (sin tocar cookies).
  - Renovación vs. logout: si la renovación gana, el logout (que espera el
    lock) ve el refresh nuevo ya confirmado y lo revoca junto con el resto
    de la sesión; si gana el logout, la renovación encuentra su token
    revocado. Ninguna intercalación deja un refresh vivo de la sesión.
  - Reset de MFA y cambio de contraseña (01F.1): revocan todas las sesiones
    de admin del usuario bajo el mismo lock.

Sin vigencia residual (ADMIN-AUTH-01G): un access de admin vale solo si su
sesión sigue viva, es decir, si queda algún refresh de admin del mismo `sid`
sin revocar ni vencer (`admin_session_is_live`, leído en cada request por
IsPlatformStaff). Logout, reset de MFA y cambio de contraseña revocan los
refresh bajo el lock del perfil, así que los access emitidos dejan de valer
en el acto — también el de una renovación tardía que perdió contra el logout.
Además la huella `cfp` corta todo token emitido antes de un cambio de
contraseña o re-enrolamiento de MFA. Ningún token de una sesión cerrada puede
renovarse ni volver a valer.
"""
from __future__ import annotations

from dataclasses import dataclass

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from rest_framework_simplejwt.exceptions import TokenBackendError
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.state import token_backend
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from apps.accounts.admin_tokens import (
    SESSION_ID_CLAIM,
    TOKEN_SCOPE_CLAIM,
    TOKEN_SCOPE_PLATFORM_ADMIN,
    AdminIdentity,
    AdminTokenPair,
    issue_admin_tokens,
    read_admin_identity,
)
from apps.accounts.platform_permissions import ADMIN_SESSION_DEAD_REASONS, admin_session_problem

# Motivos de `admin_session_problem` que matan la sesión: se revoca entera y
# se limpian las cookies. El resto (token ajeno, rotado, bootstrap) se
# rechaza sin tocar nada: las cookies pueden ser de otra sesión válida o de
# la renovación concurrente que ganó.
SESSION_DEAD_REASONS = ADMIN_SESSION_DEAD_REASONS


class AdminRefreshRejected(Exception):
    def __init__(self, reason: str, *, session_dead: bool = False, user_id=None):
        super().__init__(reason)
        self.reason = reason
        self.session_dead = session_dead
        self.user_id = user_id


@dataclass(frozen=True)
class AdminRefreshResult:
    user: object
    tokens: AdminTokenPair
    identity: AdminIdentity


def _decode(raw: str, *, verify: bool) -> dict | None:
    """Firma y exp (verify=True) sin consultar la blacklist: el logout debe
    poder leer un refresh ya rotado para encontrar su sesión."""
    try:
        return token_backend.decode(raw, verify=verify)
    except TokenBackendError:
        return None


def _admin_payload(raw: str | None, token_type: str) -> tuple[dict, AdminIdentity] | None:
    if not raw:
        return None
    payload = _decode(raw, verify=True)
    if payload is None or payload.get(api_settings.TOKEN_TYPE_CLAIM) != token_type:
        return None
    identity = read_admin_identity(payload)
    if identity is None:
        return None
    return payload, identity


def admin_session_is_live(user_id, session_id: str | None) -> bool:
    """ADMIN-AUTH-01G — la sesión `sid` tiene al menos un refresh de admin sin
    revocar y sin vencer. Sin sid (token previo a 01D) no hay sesión viva.

    La rotación revoca el refresh viejo y registra el nuevo en la misma
    transacción, así que una sesión vigente nunca se ve vacía. Costo: una
    consulta por user_id (índice FK) sobre los refresh vivos del usuario
    (normalmente uno por sesión abierta)."""
    if not session_id:
        return False
    live = OutstandingToken.objects.filter(
        user_id=user_id, expires_at__gt=timezone.now(), blacklistedtoken__isnull=True,
    ).values_list('token', flat=True)
    for raw in live:
        payload = _decode(raw, verify=False) or {}
        if payload.get(TOKEN_SCOPE_CLAIM) == TOKEN_SCOPE_PLATFORM_ADMIN and payload.get(SESSION_ID_CLAIM) == session_id:
            return True
    return False


def lock_admin_profile(user_id):
    """Lock del perfil compartido por refresh, logout y reset de MFA."""
    from apps.accounts.models import AccountProfile
    return AccountProfile.objects.select_for_update(no_key=True).filter(user_id=user_id).first()


def _revoke_locked(user_id, session_id: str | None) -> int:
    """Revoca los refresh de admin vivos del usuario: los de `session_id`, o
    todos si es None. Requiere el lock del perfil (ver docstring del módulo)."""
    revoked = 0
    live = OutstandingToken.objects.filter(
        user_id=user_id, expires_at__gt=timezone.now(), blacklistedtoken__isnull=True,
    )
    for outstanding in live:
        payload = _decode(outstanding.token, verify=False) or {}
        if payload.get(TOKEN_SCOPE_CLAIM) != TOKEN_SCOPE_PLATFORM_ADMIN:
            continue
        if session_id is not None and payload.get(SESSION_ID_CLAIM) != session_id:
            continue
        _, created = BlacklistedToken.objects.get_or_create(token=outstanding)
        revoked += int(created)
    return revoked


def rotate_admin_refresh(raw_refresh: str | None) -> AdminRefreshResult:
    """Canjea un refresh de admin vigente por un par nuevo de la misma sesión
    (mismo sid, auth_time y método; mismo tope absoluto) y revoca el
    presentado, todo en una transacción bajo el lock del perfil.

    Lanza AdminRefreshRejected(reason, session_dead=...).
    """
    if not raw_refresh:
        raise AdminRefreshRejected('missing_cookie')
    decoded = _admin_payload(raw_refresh, 'refresh')
    if decoded is None:
        raise AdminRefreshRejected('invalid_token')
    payload, identity = decoded
    jti = payload.get(api_settings.JTI_CLAIM)
    if not identity.session_id or not jti:
        raise AdminRefreshRejected('invalid_token')
    if not identity.mfa:
        raise AdminRefreshRejected('mfa_incomplete', user_id=identity.user_id)

    User = get_user_model()
    dead_reason = None
    with transaction.atomic():
        profile = lock_admin_profile(identity.user_id)
        outstanding = OutstandingToken.objects.filter(jti=jti, user_id=identity.user_id).first()
        if outstanding is None:
            raise AdminRefreshRejected('unknown_token', user_id=identity.user_id)
        if BlacklistedToken.objects.filter(token=outstanding).exists():
            # Rotado (renovación concurrente perdedora / replay) o revocado.
            raise AdminRefreshRejected('revoked', user_id=identity.user_id)
        user = User.objects.filter(pk=identity.user_id).first()
        problem = admin_session_problem(user, identity, profile)
        tokens = None
        if problem is None:
            try:
                tokens = issue_admin_tokens(
                    user, auth_method=identity.auth_method,
                    auth_time=identity.auth_time, session_id=identity.session_id,
                )
            except ValueError:
                problem = 'session_expired'
        if problem is not None:
            if problem not in SESSION_DEAD_REASONS:
                raise AdminRefreshRejected(problem, user_id=identity.user_id)
            _revoke_locked(identity.user_id, identity.session_id)
            dead_reason = problem
        else:
            BlacklistedToken.objects.create(token=outstanding)
    if dead_reason is not None:
        # Fuera del atomic: la revocación de la sesión ya quedó confirmada.
        raise AdminRefreshRejected(dead_reason, session_dead=True, user_id=identity.user_id)
    return AdminRefreshResult(user=user, tokens=tokens, identity=identity)


def revoke_admin_session(raw_refresh: str | None, raw_access: str | None = None):
    """Logout: revoca la sesión del refresh presentado (aunque ya esté rotado)
    o, si no hay refresh legible, la del access. Idempotente.

    Devuelve (identity, revocados) o None si no hay sesión de admin legible.
    """
    decoded = _admin_payload(raw_refresh, 'refresh') or _admin_payload(raw_access, 'access')
    if decoded is None:
        return None
    payload, identity = decoded
    with transaction.atomic():
        lock_admin_profile(identity.user_id)
        if identity.session_id:
            revoked = _revoke_locked(identity.user_id, identity.session_id)
        else:
            # Token previo a 01D (sin sid): solo el refresh presentado.
            revoked = 0
            jti = payload.get(api_settings.JTI_CLAIM)
            if payload.get(api_settings.TOKEN_TYPE_CLAIM) == 'refresh' and jti:
                outstanding = OutstandingToken.objects.filter(jti=jti, user_id=identity.user_id).first()
                if outstanding is not None:
                    _, created = BlacklistedToken.objects.get_or_create(token=outstanding)
                    revoked = int(created)
    return identity, revoked


def revoke_all_admin_sessions_locked(user_id) -> int:
    """Revoca todas las sesiones de admin del usuario. El llamador debe estar
    dentro de transaction.atomic() con el perfil ya bloqueado
    (`lock_admin_profile`)."""
    return _revoke_locked(user_id, None)
