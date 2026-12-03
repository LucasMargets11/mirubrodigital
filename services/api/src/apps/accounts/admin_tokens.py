"""
ADMIN-AUTH-01B — Identidad y vigencia de los tokens de Platform Admin.

Los tokens que emite el login de Platform Admin (bootstrap, MFA TOTP o código
de recuperación) llevan claims firmados que los distinguen de los tokens
comerciales (`/api/v1/auth/login/`), que no se modifican y no llevan ninguno
de estos claims:

  token_scope           'platform_admin' — ausente en tokens comerciales.
  admin_claims_version  versión de este contrato (hoy 1).
  auth_time             epoch (int) del login original; se conserva en las
                        rotaciones del siguiente slice.
  auth_method           'totp' | 'recovery_code' | 'bootstrap'.
  mfa                   True solo si el segundo factor se verificó
                        (totp / recovery_code). Bootstrap → False.
  amr                   métodos usados: ['pwd', 'otp'] | ['pwd', 'recovery'] | ['pwd'].
  sid                   (01D) id de la sesión = jti del refresh emitido en el
                        login; se conserva en cada rotación y agrupa todos los
                        tokens de la sesión para revocarlos juntos
                        (apps.accounts.admin_sessions). Tokens previos a 01D
                        no lo traen: no se renuevan.
  cfp                   (01F.1/01G) huella de las credenciales: HMAC
                        (SECRET_KEY) del hash de contraseña y del instante de
                        enrolamiento de MFA vigentes al emitir. Cambiar la
                        contraseña o re-enrolar MFA invalida TODOS los tokens
                        de admin del usuario, access incluidos
                        (admin_session_problem → 'credentials_changed').
                        Nunca expone el hash.

Vigencia (servidor y cookies coherentes):
  - access: ADMIN_ACCESS_TOKEN_MINUTES (15), nunca más allá del tope absoluto.
  - refresh: expiración ABSOLUTA auth_time + ADMIN_REFRESH_TOKEN_HOURS (4 h);
    una rotación futura no la extiende.

El enforcement (exigir estos claims en la API de admin, refresh de admin,
rechazo en el refresh comercial) es del siguiente slice: aquí solo se emiten
y se ofrece `read_admin_identity` para leerlos de forma estricta.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone

from django.conf import settings
from django.utils.crypto import salted_hmac
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken, Token

TOKEN_SCOPE_CLAIM = 'token_scope'
TOKEN_SCOPE_PLATFORM_ADMIN = 'platform_admin'
CLAIMS_VERSION_CLAIM = 'admin_claims_version'
CLAIMS_VERSION = 1
AUTH_TIME_CLAIM = 'auth_time'
AUTH_METHOD_CLAIM = 'auth_method'
MFA_CLAIM = 'mfa'
AMR_CLAIM = 'amr'
SESSION_ID_CLAIM = 'sid'
CREDENTIAL_CLAIM = 'cfp'
_CREDENTIAL_SALT = 'apps.accounts.admin_tokens.credential_fingerprint'

AUTH_METHOD_TOTP = 'totp'
AUTH_METHOD_RECOVERY_CODE = 'recovery_code'
AUTH_METHOD_BOOTSTRAP = 'bootstrap'

# Método → (mfa verificado, amr). Bootstrap NUNCA cuenta como MFA.
_METHODS: dict[str, tuple[bool, tuple[str, ...]]] = {
    AUTH_METHOD_TOTP: (True, ('pwd', 'otp')),
    AUTH_METHOD_RECOVERY_CODE: (True, ('pwd', 'recovery')),
    AUTH_METHOD_BOOTSTRAP: (False, ('pwd',)),
}


def admin_access_lifetime() -> timedelta:
    return timedelta(minutes=int(getattr(settings, 'ADMIN_ACCESS_TOKEN_MINUTES', 15)))


def admin_session_max_age() -> timedelta:
    return timedelta(hours=int(getattr(settings, 'ADMIN_REFRESH_TOKEN_HOURS', 4)))


@dataclass(frozen=True)
class AdminTokenPair:
    refresh: RefreshToken
    access: AccessToken

    def refresh_max_age(self, now: datetime | None = None) -> int:
        return _seconds_until(self.refresh['exp'], now)

    def access_max_age(self, now: datetime | None = None) -> int:
        return _seconds_until(self.access['exp'], now)


@dataclass(frozen=True)
class AdminIdentity:
    user_id: int
    auth_time: int
    auth_method: str
    mfa: bool
    amr: tuple[str, ...]
    claims_version: int
    session_id: str | None = None
    credential_fp: str | None = None

    @property
    def absolute_expiry(self) -> int:
        return self.auth_time + int(admin_session_max_age().total_seconds())


def credential_fingerprint(user, profile=None) -> str:
    """ADMIN-AUTH-01F.1/01G — huella de las credenciales vigentes: hash de la
    contraseña (mismo patrón que `get_session_auth_hash` de Django) y el
    instante de enrolamiento del MFA. Cambia con cada `set_password` y con
    cada (re)enrolamiento de MFA, aunque se haga fuera de las vistas (shell,
    Django admin): un token emitido antes deja de valer.

    `profile` = AccountProfile ya leído; si falta se lee de la base."""
    if profile is None:
        from apps.accounts.models import AccountProfile
        profile = AccountProfile.objects.filter(user_id=user.pk).only('mfa_enrolled_at').first()
    enrolled_at = getattr(profile, 'mfa_enrolled_at', None)
    material = f"{user.password or ''}|{enrolled_at.isoformat() if enrolled_at else ''}"
    return salted_hmac(_CREDENTIAL_SALT, material, algorithm='sha256').hexdigest()[:32]


def _seconds_until(exp: int, now: datetime | None = None) -> int:
    now = now or datetime.now(tz=dt_timezone.utc)
    return max(0, int(exp - now.timestamp()))


def _sync_outstanding(refresh: RefreshToken) -> None:
    """`for_user` registra el OutstandingToken antes de agregar los claims de
    admin y con el exp por defecto (7 d): se guarda el token final (con
    token_scope y sid, que usa la revocación por sesión de 01D) y el exp
    absoluto, para que blacklist/flush vean la vigencia real."""
    if 'rest_framework_simplejwt.token_blacklist' not in settings.INSTALLED_APPS:
        return
    from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
    from rest_framework_simplejwt.utils import datetime_from_epoch

    OutstandingToken.objects.filter(jti=refresh['jti']).update(
        token=str(refresh),
        expires_at=datetime_from_epoch(refresh['exp']),
    )


def issue_admin_tokens(
    user, *, auth_method: str, auth_time: int | None = None, session_id: str | None = None,
) -> AdminTokenPair:
    """Emite el par refresh/access de Platform Admin con claims de identidad.

    `auth_time` es el instante del login original (epoch). Si no se pasa, el
    login ocurre ahora. `session_id` es el `sid` de la sesión que se renueva;
    si no se pasa, la sesión es nueva y su id es el jti de este refresh.
    Lanza ValueError ante un método desconocido o una sesión ya vencida
    (auth_time + tope absoluto en el pasado).
    """
    if auth_method not in _METHODS:
        raise ValueError(f'auth_method desconocido: {auth_method!r}')
    mfa, amr = _METHODS[auth_method]

    refresh = RefreshToken.for_user(user)
    now = refresh.current_time
    if auth_time is None:
        auth_time = int(now.timestamp())
    absolute_exp = auth_time + int(admin_session_max_age().total_seconds())
    if absolute_exp <= int(now.timestamp()):
        raise ValueError('La sesión de Platform Admin superó su vigencia absoluta.')

    refresh[TOKEN_SCOPE_CLAIM] = TOKEN_SCOPE_PLATFORM_ADMIN
    refresh[CLAIMS_VERSION_CLAIM] = CLAIMS_VERSION
    refresh[AUTH_TIME_CLAIM] = int(auth_time)
    refresh[AUTH_METHOD_CLAIM] = auth_method
    refresh[MFA_CLAIM] = mfa
    refresh[AMR_CLAIM] = list(amr)
    refresh[SESSION_ID_CLAIM] = session_id or refresh['jti']
    refresh[CREDENTIAL_CLAIM] = credential_fingerprint(user)
    refresh['exp'] = absolute_exp
    _sync_outstanding(refresh)

    # El access copia los claims de identidad (SimpleJWT no copia exp/jti/iat).
    access = refresh.access_token
    access.set_exp(from_time=now, lifetime=admin_access_lifetime())
    if access['exp'] > absolute_exp:
        access['exp'] = absolute_exp
    return AdminTokenPair(refresh=refresh, access=access)


def read_admin_identity(token: Token | dict) -> AdminIdentity | None:
    """Claims de Platform Admin validados de forma estricta, o None.

    None = token comercial (sin `token_scope`) o claims mal formados. No
    verifica firma ni exp: recibe un token ya validado por SimpleJWT.
    """
    payload = token.payload if isinstance(token, Token) else token
    if payload.get(TOKEN_SCOPE_CLAIM) != TOKEN_SCOPE_PLATFORM_ADMIN:
        return None
    version = payload.get(CLAIMS_VERSION_CLAIM)
    auth_time = payload.get(AUTH_TIME_CLAIM)
    method = payload.get(AUTH_METHOD_CLAIM)
    mfa = payload.get(MFA_CLAIM)
    amr = payload.get(AMR_CLAIM)
    user_id = payload.get(getattr(settings, 'SIMPLE_JWT', {}).get('USER_ID_CLAIM', 'user_id'))
    session_id = payload.get(SESSION_ID_CLAIM)
    if session_id is not None and (type(session_id) is not str or not session_id):
        return None
    credential_fp = payload.get(CREDENTIAL_CLAIM)
    if credential_fp is not None and (type(credential_fp) is not str or not credential_fp):
        return None
    if version != CLAIMS_VERSION or type(auth_time) is not int or method not in _METHODS:
        return None
    if type(mfa) is not bool or not isinstance(amr, list) or user_id is None:
        return None
    expected_mfa, expected_amr = _METHODS[method]
    if mfa != expected_mfa or tuple(amr) != expected_amr:
        return None
    return AdminIdentity(
        user_id=user_id, auth_time=auth_time, auth_method=method, mfa=mfa,
        amr=tuple(amr), claims_version=version, session_id=session_id,
        credential_fp=credential_fp,
    )


def admin_session_timing(token) -> dict | None:
    """ADMIN-AUTH-01F — vencimientos (epoch) para que el panel programe la
    renovación sin leer cookies: exp del access, tope absoluto de la sesión y
    hora del servidor (corrige el desfase del reloj del navegador). Ningún
    token viaja en la respuesta."""
    import time

    identity = read_admin_identity(token) if token is not None else None
    if identity is None:
        return None
    payload = token.payload if isinstance(token, Token) else token
    return {
        'access_expires_at': int(payload.get('exp', 0)),
        'session_expires_at': int(identity.absolute_expiry),
        'server_time': int(time.time()),
    }
