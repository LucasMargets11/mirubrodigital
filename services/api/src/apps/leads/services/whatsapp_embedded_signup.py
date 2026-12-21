"""Embedded Signup de WhatsApp iniciado por el comercio — PROD-14 (PR 1).

Orquesta, alrededor de las piezas existentes y sin duplicarlas:

    start → complete (canje del `code`) → verificación → reserva → [registro]
          → `link_whatsapp_channel(source='embedded_signup')`
          → `subscribe_whatsapp_webhook(source='embedded_signup')`

Garantías y límites (ver docs/PROD14_PR1_EMBEDDED_SIGNUP_BACKEND.md):

- Correlación: el intento nace en el servidor atado a Business, usuario y
  membership, con un token de intento de un solo uso (solo se guarda su HMAC;
  se devuelve UNA vez, en `start`). Protege contra CSRF y contra completar un
  intento ajeno. NO vincula criptográficamente el `code` de Meta con la
  ventana que lo generó (Embedded Signup no acepta `state`). Nada del navegador
  se usa sin verificarlo en Meta: el evento `FINISH` no prueba nada.
- Un `code` se canjea una sola vez (`code_digest` único). Un canje con
  resultado incierto no se reintenta: el código ya no sirve.
- Titularidad: cada paso corre bajo un lease con número de generación. Toda
  escritura local lleva `lease_generation` y `lease_until` en el WHERE; si no
  actualiza ninguna fila el trabajador abandona. Antes de cada llamada externa
  se revalida la titularidad. Una llamada que ya salió no puede deshacerse: al
  retomar se relee el estado en Meta antes de repetir nada.
- Registro de números: solo con un estado de la lista confirmada, que está
  VACÍA hasta tener evidencia real (ningún número se registra en el PR 1). En
  coexistencia y con números ya conectados nunca se registra.
- Secretos: el business token vive cifrado solo entre el canje y la
  vinculación (constraint), el PIN cifrado solo si el registro se intentó. El
  `code` y el token de intento nunca se guardan ni se loguean.
- Banderas: `WHATSAPP_EMBEDDED_SIGNUP_ENABLED` y
  `WHATSAPP_COEXISTENCE_ENABLED`, ambas apagadas por defecto.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import logging
import re
import secrets
from dataclasses import dataclass

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.accounts.platform_audit import record_platform_action
from apps.business.models import Business

from ..crypto import AgentSecretEncryptionError, decrypt_agent_secret, encrypt_agent_secret
from ..models import PHONE_NUMBER_ID_REGEX, WABA_ID_REGEX, AgentChannel, WhatsAppEmbeddedSignup
from . import meta_graph as mg
from . import whatsapp_authorizations as wa
from . import whatsapp_link as wl
from . import whatsapp_verification as wv
from .receptionist_config import admin_reception_business

logger = logging.getLogger('apps.leads.embedded_signup')

Status = WhatsAppEmbeddedSignup.Status
Mode = WhatsAppEmbeddedSignup.OnboardingMode
Registration = WhatsAppEmbeddedSignup.Registration

CONTRACT_VERSION = 1
ATTEMPT_TTL = dt.timedelta(minutes=15)
RESUME_WINDOW = dt.timedelta(hours=24)
LEASE_TTL = dt.timedelta(minutes=2)
MAX_REGISTRATION_ATTEMPTS = 2
LINK_REASON = 'Embedded Signup completado por el comercio'

EVENT_FINISH = 'FINISH'
EVENT_FINISH_COEXISTENCE = 'FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING'
ACCEPTED_EVENTS = frozenset({EVENT_FINISH, EVENT_FINISH_COEXISTENCE})
CANCEL_EVENTS = frozenset({'CANCEL', 'ERROR'})

PHONE_CONNECTED = 'CONNECTED'
# Estados de un número nuevo de Embedded Signup que habilitan registrarlo
# automáticamente. VACÍO a propósito: la documentación oficial no publica el
# estado previo al registro y no hay evidencia de sandbox todavía. Con la
# lista vacía ningún número se registra: el alta queda en `action_required`
# (`registration_state_unknown`) sin escribir en Meta.
REGISTRATION_ALLOWED_STATUSES: frozenset[str] = frozenset()

_WABA_RE = re.compile(WABA_ID_REGEX)
_PHONE_RE = re.compile(PHONE_NUMBER_ID_REGEX)
_META_BUSINESS_RE = re.compile(r'^[0-9]{1,32}$')
_SHORT_TEXT_RE = re.compile(r'^[\x20-\x7e]{0,128}$')
_TOKEN_BYTES = 32

# Errores de la vinculación / suscripción que deben reintentarse más tarde (el
# intento conserva token y reserva) frente a los definitivos (se cierra).
_RETRYABLE_LINK = frozenset({
    'automatic_attention_must_be_paused', 'agent_instance_not_configured', 'agent_instance_unavailable',
    'agent_instance_disabled', 'channel_changed_concurrently', 'signup_in_progress', 'whatsapp_credential_unreadable',
    'webhook_subscription_unconfirmed',
})
# HTTP de los códigos de error (lo que no figura es 422).
_CONFLICT_CODES = frozenset({
    'phone_number_unavailable', 'waba_shared_with_other_client', 'signup_in_progress', 'channel_credential_conflict',
    'coexistence_disabled', 'automatic_attention_must_be_paused', 'code_already_used', 'attempt_already_used',
    'attempt_expired', 'attempt_not_resumable', 'channel_waba_mismatch', 'channel_agent_instance_mismatch',
    'phone_number_in_progress',
})


class EmbeddedSignupError(Exception):
    """Error antes de tocar Meta o de reservar el intento. Mensaje fijo, sin secretos."""

    def __init__(self, code: str, detail: str, *, status: int = 422, field: str | None = None,
                 retryable: bool = False, **extra):
        super().__init__(code)
        self.code, self.detail, self.status, self.field, self.retryable, self.extra = (
            code, detail, status, field, retryable, extra,
        )

    def as_body(self) -> dict:
        return {'code': self.code, 'detail': self.detail, 'field': self.field, 'retryable': self.retryable,
                **self.extra}


class _LeaseLost(Exception):
    """Otro trabajador tomó el intento: este abandona sin escribir nada más."""


# ── Configuración y elegibilidad ────────────────────────────────────────────

def embedded_signup_enabled() -> bool:
    return getattr(settings, 'WHATSAPP_EMBEDDED_SIGNUP_ENABLED', False) is True


def coexistence_enabled() -> bool:
    return getattr(settings, 'WHATSAPP_COEXISTENCE_ENABLED', False) is True


def _config_id() -> str:
    value = getattr(settings, 'WHATSAPP_EMBEDDED_SIGNUP_CONFIG_ID', '') or ''
    return value if re.fullmatch(r'[0-9]{1,32}', value) else ''


def _require_enabled() -> None:
    if not embedded_signup_enabled():
        raise EmbeddedSignupError('embedded_signup_disabled', 'Embedded Signup no está habilitado.', status=404)


def _meta_configured() -> bool:
    try:
        mg._config()
    except mg.MetaGraphError:
        return False
    return bool(_config_id())


def blockers(business: Business | None) -> list[str]:
    """Lo que impide conectar ahora, sin llamar a Meta (el frontend lo consulta
    antes de abrir la ventana: el `code` vale 5 minutos y es de un solo uso)."""
    found = []
    if not _meta_configured():
        found.append('not_configured')
    eligible = admin_reception_business(getattr(business, 'pk', None)) if business is not None else None
    if eligible is None:
        found.append('client_not_eligible')
        return found
    try:
        instance = wl._shared_instance()
        wl._require_serves(instance, eligible)
    except wa.WhatsAppAuthorizationError:
        found.append('agent_instance_unavailable')
    if wl._attention_enabled(eligible):
        found.append('automatic_attention_must_be_paused')
    return found


def readiness(business: Business | None, *, with_state: bool = True) -> dict:
    enabled = embedded_signup_enabled()
    found = blockers(business) if enabled else ['embedded_signup_disabled']
    extras = {'sessionInfoVersion': '3'}
    if coexistence_enabled():
        extras['featureType'] = 'whatsapp_business_app_onboarding'
    body = {
        'contract_version': CONTRACT_VERSION,
        'enabled': enabled,
        'coexistence_enabled': coexistence_enabled(),
        'can_connect': enabled and not found,
        'blockers': found,
        # Valores públicos por diseño (los necesita FB.init / FB.login).
        'meta': {
            'app_id': getattr(settings, 'WHATSAPP_APP_ID', '') or None,
            'config_id': _config_id() or None,
            'graph_version': getattr(settings, 'WHATSAPP_GRAPH_VERSION', '') or None,
            'extras': extras,
        } if enabled else None,
    }
    if with_state:
        # PR 2 (aditivo): el comercio no tenía otra forma de ver su número
        # conectado ni de recuperar, tras recargar la página, un alta que quedó
        # esperando una acción (el `attempt_id` solo se devolvía en `start`).
        body['connection'] = connection_summary(business) if enabled else None
        body['active_attempt'] = active_attempt(business) if enabled else None
        # PR 3 (aditivo): la desconexión más reciente que importa mostrar.
        from .whatsapp_disconnection import latest_disconnection

        body['disconnection'] = latest_disconnection(business) if enabled else None
    return body


def connection_summary(business: Business | None) -> dict:
    """Números activos del comercio según lo registrado en Mi Rubro. Solo
    lectura, sin Meta ni descifrado; sin tokens, ids de WABA ni de número.
    `status` es el estado local de la credencial, no conectividad real."""
    if business is None:
        return {'channels': []}
    now = _now()
    channels = (
        AgentChannel.objects.filter(business_id=business.pk, is_active=True)
        .select_related('whatsapp_authorization').order_by('-created_at', 'id')[:5]
    )
    items = []
    for channel in channels:
        evidence = channel.meta_verification if isinstance(channel.meta_verification, dict) else {}
        phone = evidence.get('phone') if isinstance(evidence.get('phone'), dict) else {}
        mode = evidence.get('onboarding_mode')
        items.append({
            'id': str(channel.pk),
            'display_phone_number': phone.get('display_phone_number') or None,
            'verified_name': phone.get('verified_name') or None,
            'onboarding_mode': mode if mode in (Mode.CLOUD_API, Mode.COEXISTENCE) else None,
            'source': 'embedded_signup' if evidence.get('source') == wl.SOURCE_EMBEDDED_SIGNUP else 'assisted',
            'status': _channel_status(wa.channel_credential_problem(channel, now)),
        })
    return {'channels': items}


# PR 3: `authorization_revoked` = Meta rechazó o retiró el acceso (o se revocó
# localmente); el resto de los problemas locales siguen como `attention_required`.
_REVOKED_PROBLEMS = frozenset({'whatsapp_authorization_invalid', 'whatsapp_authorization_revoked'})


def _channel_status(problem: str | None) -> str:
    if problem is None:
        return 'active'
    return 'authorization_revoked' if problem in _REVOKED_PROBLEMS else 'attention_required'


ACTIVE_ATTEMPT_STATUSES = (Status.EXCHANGING, Status.EXCHANGED, Status.REGISTERING, Status.REGISTERED,
                           Status.LINKED)


def active_attempt(business: Business | None) -> dict | None:
    """El alta en curso más reciente del comercio (procesándose o esperando
    retomarse), o `None`. Los intentos `started` no se exponen: sin su token
    de un solo uso, que vive solo en la pestaña que lo inició, no sirven."""
    if business is None:
        return None
    signup = (
        WhatsAppEmbeddedSignup.objects.select_related('channel')
        .filter(business_id=business.pk, status__in=ACTIVE_ATTEMPT_STATUSES).order_by('-created_at').first()
    )
    if signup is None:
        return None
    signup = _expire_if_due(signup)
    if signup.status not in ACTIVE_ATTEMPT_STATUSES:
        return None
    return serialize(signup)


# ── Utilidades ──────────────────────────────────────────────────────────────

def _digest(kind: str, value: str) -> str:
    key = settings.SECRET_KEY.encode()
    return hmac.new(key, f'wa-es-{kind}:{value}'.encode(), hashlib.sha256).hexdigest()


def _iso(value):
    return value.isoformat() if value else None


def _now():
    return timezone.now()


def _audit(action: str, *, actor, signup: WhatsAppEmbeddedSignup, **details) -> None:
    record_platform_action(
        action=action, actor=actor, business=signup.business, entity_type='whatsapp_embedded_signup',
        entity_id=str(signup.pk),
        details={'source': wl.SOURCE_EMBEDDED_SIGNUP, 'status': signup.status, **details},
    )


def _guarded(signup_id, generation: int, **fields) -> None:
    """Escritura solo si este trabajador sigue siendo titular; renueva el lease."""
    now = _now()
    fields.setdefault('lease_until', now + LEASE_TTL)
    updated = WhatsAppEmbeddedSignup.objects.filter(
        pk=signup_id, lease_generation=generation, lease_until__gt=now,
    ).update(updated_at=now, **fields)
    if updated != 1:
        raise _LeaseLost()


def _require_lease(signup_id, generation: int) -> None:
    """Antes de cada llamada externa: titularidad vigente y renovada."""
    _guarded(signup_id, generation)


def _release(signup_id, generation: int) -> None:
    WhatsAppEmbeddedSignup.objects.filter(pk=signup_id, lease_generation=generation).update(lease_until=None)


def _terminal_fields(status: str, *, code: str = '', step: str = '', keep_pin: bool = False) -> dict:
    fields = {
        'status': status, 'encrypted_access_token': '', 'failure_code': code, 'failed_step': step,
        'retryable': False, 'lease_until': None, 'completed_at': _now(),
    }
    if not keep_pin:
        fields['encrypted_registration_pin'] = ''
    return fields


def _load(business: Business, attempt_id) -> WhatsAppEmbeddedSignup:
    signup = (
        WhatsAppEmbeddedSignup.objects.select_related('business', 'channel')
        .filter(pk=attempt_id, business_id=getattr(business, 'pk', None)).first()
    )
    if signup is None:
        raise EmbeddedSignupError('attempt_not_found', 'Intento inexistente para este comercio.', status=404)
    return _expire_if_due(signup)


def _expire_if_due(signup: WhatsAppEmbeddedSignup) -> WhatsAppEmbeddedSignup:
    """Limpieza perezosa: cualquier lectura de un intento vencido lo cierra."""
    now = _now()
    lease_free = Q(lease_until__isnull=True) | Q(lease_until__lte=now)
    base = WhatsAppEmbeddedSignup.objects.filter(pk=signup.pk).filter(lease_free)
    changed = 0
    if signup.status == Status.STARTED and signup.expires_at <= now:
        changed = base.filter(status=Status.STARTED).update(
            updated_at=now, **_terminal_fields(Status.EXPIRED, code='attempt_expired'),
        )
    elif signup.status == Status.EXCHANGING and (signup.lease_until is None or signup.lease_until <= now):
        # Canje interrumpido: el resultado es incierto y el código ya no sirve.
        changed = base.filter(status=Status.EXCHANGING).update(
            updated_at=now, **_terminal_fields(Status.FAILED, code='exchange_outcome_unknown', step='exchange'),
        )
    elif (
        signup.status not in WhatsAppEmbeddedSignup.TERMINAL and signup.status != Status.STARTED
        and signup.resume_deadline is not None and signup.resume_deadline <= now
    ):
        changed = base.exclude(status__in=WhatsAppEmbeddedSignup.TERMINAL).update(
            updated_at=now,
            **_terminal_fields(Status.EXPIRED, code='resume_window_expired',
                               keep_pin=signup.registration_attempts > 0),
        )
    if changed:
        signup.refresh_from_db()
    return signup


# ── Serialización ───────────────────────────────────────────────────────────

def serialize(signup: WhatsAppEmbeddedSignup) -> dict:
    """Estado sin secretos ni digests."""
    error = None
    if signup.failure_code:
        error = {'code': signup.failure_code, 'retryable': signup.retryable, 'step': signup.failed_step or None}
    channel = None
    if signup.channel_id:
        ch = signup.channel
        phone = (ch.meta_verification or {}).get('phone') or {} if isinstance(ch.meta_verification, dict) else {}
        channel = {
            'id': str(ch.pk), 'phone_number_id': ch.phone_number_id, 'waba_id': ch.waba_id,
            'display_phone_number': phone.get('display_phone_number'), 'verified_name': phone.get('verified_name'),
        }
    return {
        'contract_version': CONTRACT_VERSION,
        'attempt_id': str(signup.pk),
        'status': signup.status,
        'onboarding_mode': signup.onboarding_mode or None,
        'error': error,
        'channel': channel,
        'steps': {
            'registration': signup.registration or None,
            'webhook': (signup.result or {}).get('webhook'),
        },
        'expires_at': _iso(signup.expires_at),
        'resume_deadline': _iso(signup.resume_deadline),
    }


def http_status(signup: WhatsAppEmbeddedSignup, *, replay: bool = False) -> int:
    if signup.status == Status.COMPLETED:
        return 200 if replay else 201
    if signup.status in (Status.FAILED, Status.EXPIRED, Status.CANCELED):
        return 409 if signup.failure_code in _CONFLICT_CODES else 422
    return 202


# ── Inicio y cancelación ────────────────────────────────────────────────────

@dataclass(frozen=True)
class StartedAttempt:
    signup: WhatsAppEmbeddedSignup
    attempt_token: str  # única exposición: la respuesta de `start`


def start_attempt(*, business: Business, actor) -> StartedAttempt:
    _require_enabled()
    _require_actor(actor, business)
    found = blockers(business)
    if found:
        raise EmbeddedSignupError(
            'embedded_signup_not_ready', 'El comercio todavía no puede conectar WhatsApp.', status=409,
            blockers=found,
        )
    from apps.accounts.models import Membership

    membership_id = (
        Membership.objects.filter(user=actor, business_id=business.pk, status=Membership.Status.ACTIVE)
        .values_list('pk', flat=True).first()
    )
    token = secrets.token_urlsafe(_TOKEN_BYTES)
    signup = WhatsAppEmbeddedSignup.objects.create(
        business_id=business.pk, actor=actor, membership_id_at_start=membership_id,
        attempt_token_digest=_digest('attempt', token), expires_at=_now() + ATTEMPT_TTL,
    )
    logger.info('embedded_signup start business_id=%s attempt=%s', business.pk, signup.pk)
    return StartedAttempt(signup=signup, attempt_token=token)


def _require_actor(actor, business) -> None:
    try:
        wl.require_business_link_actor(actor, business)
    except wa.WhatsAppAuthorizationError:
        raise EmbeddedSignupError('actor_not_authorized', 'Solo owner o admin del comercio puede conectar WhatsApp.',
                                  status=403) from None


def _require_attempt_token(signup: WhatsAppEmbeddedSignup, token) -> None:
    if not isinstance(token, str) or not token or len(token) > 128 or not hmac.compare_digest(
        _digest('attempt', token), signup.attempt_token_digest,
    ):
        raise EmbeddedSignupError('attempt_token_invalid', 'Token de intento inválido.', status=403,
                                  field='attempt_token')


def _require_owner(signup: WhatsAppEmbeddedSignup, actor) -> None:
    if signup.actor_id is None or signup.actor_id != getattr(actor, 'pk', None):
        raise EmbeddedSignupError('attempt_token_invalid', 'El intento lo inició otro usuario.', status=403)


def cancel_attempt(*, business: Business, actor, attempt_id, data: dict) -> WhatsAppEmbeddedSignup:
    """La ventana de Meta informó CANCEL o ERROR: se guarda para soporte y se cierra."""
    _require_enabled()
    _require_actor(actor, business)
    signup = _load(business, attempt_id)
    _require_owner(signup, actor)
    _require_attempt_token(signup, data.get('attempt_token'))
    event = data.get('event')
    if event not in CANCEL_EVENTS:
        raise EmbeddedSignupError('invalid_input', 'event debe ser CANCEL o ERROR.', status=400, field='event')
    fields = {}
    for name, column, limit in (('current_step', 'cancel_step', 64), ('error_code', 'meta_error_code', 32),
                                ('meta_session_id', 'meta_session_id', 128)):
        value = data.get(name)
        if value is None:
            continue
        value = str(value) if isinstance(value, int) and not isinstance(value, bool) else value
        if not isinstance(value, str) or len(value) > limit or not _SHORT_TEXT_RE.fullmatch(value):
            raise EmbeddedSignupError('invalid_input', f'{name} inválido.', status=400, field=name)
        fields[column] = value
    now = _now()
    updated = WhatsAppEmbeddedSignup.objects.filter(pk=signup.pk, status=Status.STARTED).update(
        updated_at=now, declared_event=event, **fields,
        **_terminal_fields(Status.CANCELED, code='signup_canceled' if event == 'CANCEL' else 'signup_error'),
    )
    if not updated:
        raise EmbeddedSignupError('attempt_already_used', 'El intento ya no puede cancelarse.', status=409)
    signup.refresh_from_db()
    return signup


# ── Completar ───────────────────────────────────────────────────────────────

def _clean_complete(data: dict) -> dict:
    code = data.get('code')
    if not isinstance(code, str) or not (mg.CODE_MIN_LENGTH <= len(code) <= mg.CODE_MAX_LENGTH) \
            or not mg._TOKEN_RE.fullmatch(code):
        raise EmbeddedSignupError('invalid_input', 'code inválido.', status=400, field='code')
    event = data.get('event')
    if event not in ACCEPTED_EVENTS:
        raise EmbeddedSignupError('invalid_input', 'event no admitido.', status=400, field='event')
    waba_id, phone = data.get('waba_id'), data.get('phone_number_id')
    if not isinstance(waba_id, str) or not _WABA_RE.fullmatch(waba_id):
        raise EmbeddedSignupError('invalid_input', 'waba_id inválido.', status=400, field='waba_id')
    if not isinstance(phone, str) or not _PHONE_RE.fullmatch(phone):
        raise EmbeddedSignupError('invalid_input', 'phone_number_id inválido.', status=400, field='phone_number_id')
    meta_business = data.get('meta_business_id', '')
    if meta_business is None:
        meta_business = ''
    if not isinstance(meta_business, str) or (meta_business and not _META_BUSINESS_RE.fullmatch(meta_business)):
        raise EmbeddedSignupError('invalid_input', 'meta_business_id inválido.', status=400, field='meta_business_id')
    return {'code': code, 'event': event, 'waba_id': waba_id, 'phone_number_id': phone,
            'meta_business_id': meta_business}


@dataclass(frozen=True)
class SignupOutcome:
    signup: WhatsAppEmbeddedSignup
    replay: bool = False


def complete_attempt(*, business: Business, actor, attempt_id, data: dict, session=None) -> SignupOutcome:
    _require_enabled()
    _require_actor(actor, business)
    signup = _load(business, attempt_id)
    _require_owner(signup, actor)
    _require_attempt_token(signup, data.get('attempt_token'))
    clean = _clean_complete(data)
    code_digest = _digest('code', clean['code'])

    other = WhatsAppEmbeddedSignup.objects.filter(code_digest=code_digest).only('pk', 'business_id').first()
    if other is not None:
        if other.pk == signup.pk:
            signup.refresh_from_db()  # estado actual, sin volver a Meta
            return SignupOutcome(signup=signup, replay=True)
        raise EmbeddedSignupError('code_already_used', 'El código de autorización ya fue usado.', status=409)
    if signup.status != Status.STARTED:
        if signup.status == Status.EXPIRED and signup.failure_code == 'attempt_expired':
            raise EmbeddedSignupError('attempt_expired', 'El intento venció; volvé a empezar.', status=409)
        raise EmbeddedSignupError('attempt_already_used', 'El intento ya se usó.', status=409)
    if clean['event'] == EVENT_FINISH_COEXISTENCE and not coexistence_enabled():
        _close_started(signup, Status.FAILED, 'coexistence_disabled', clean)
        raise EmbeddedSignupError('coexistence_disabled', 'La coexistencia con la app WhatsApp Business no está '
                                  'habilitada.', status=409)
    found = blockers(business)
    if found:
        # El intento sigue abierto: el comercio puede resolverlo y repetir el alta.
        raise EmbeddedSignupError('embedded_signup_not_ready', 'El comercio todavía no puede conectar WhatsApp.',
                                  status=409, blockers=found)

    # Reserva del intento y del código ANTES de llamar a Meta.
    now = _now()
    try:
        with transaction.atomic():
            claimed = WhatsAppEmbeddedSignup.objects.filter(
                pk=signup.pk, status=Status.STARTED, expires_at__gt=now,
            ).update(
                status=Status.EXCHANGING, code_digest=code_digest, declared_event=clean['event'],
                claimed_waba_id=clean['waba_id'], claimed_phone_number_id=clean['phone_number_id'],
                meta_business_id=clean['meta_business_id'], lease_generation=F('lease_generation') + 1,
                lease_until=now + LEASE_TTL, updated_at=now,
            )
    except IntegrityError:
        raise EmbeddedSignupError('code_already_used', 'El código de autorización ya fue usado.', status=409) from None
    if not claimed:
        signup = _expire_if_due(WhatsAppEmbeddedSignup.objects.get(pk=signup.pk))
        if signup.code_digest == code_digest:
            return SignupOutcome(signup=signup, replay=True)
        raise EmbeddedSignupError('attempt_already_used', 'El intento ya se usó o venció.', status=409)
    signup.refresh_from_db()
    generation = signup.lease_generation

    try:
        _exchange(signup, generation, clean['code'], actor=actor, session=session)
        del clean
        _advance(signup.pk, generation, actor=actor, session=session)
    except _LeaseLost:
        logger.warning('embedded_signup lease lost attempt=%s', signup.pk)
    signup.refresh_from_db()
    return SignupOutcome(signup=signup)


def _close_started(signup, status, code, clean) -> None:
    WhatsAppEmbeddedSignup.objects.filter(pk=signup.pk, status=Status.STARTED).update(
        updated_at=_now(), declared_event=clean['event'], claimed_waba_id=clean['waba_id'],
        claimed_phone_number_id=clean['phone_number_id'], **_terminal_fields(status, code=code),
    )


def _exchange(signup, generation: int, code: str, *, actor, session) -> None:
    try:
        token = mg.MetaGraphClient(session=session).exchange_code(code)
    except mg.MetaGraphError as exc:
        # Definitivo o incierto: el código es de un solo uso, no se reintenta.
        failure = exc.code if exc.code in (mg.CODE_INVALID, mg.NOT_CONFIGURED) else 'exchange_outcome_unknown'
        _guarded(signup.pk, generation, **_terminal_fields(Status.FAILED, code=failure, step='exchange'))
        _audit_failure(signup, actor, failure, 'exchange')
        return
    try:
        encrypted = encrypt_agent_secret(token)
    except AgentSecretEncryptionError:
        del token
        _guarded(signup.pk, generation, **_terminal_fields(Status.FAILED, code='credential_storage_unavailable',
                                                           step='exchange'))
        _audit_failure(signup, actor, 'credential_storage_unavailable', 'exchange')
        return
    del token
    _guarded(signup.pk, generation, status=Status.EXCHANGED, encrypted_access_token=encrypted,
             resume_deadline=_now() + RESUME_WINDOW)


def _audit_failure(signup, actor, code: str, step: str) -> None:
    try:
        with transaction.atomic():
            signup.refresh_from_db()
            _audit('WHATSAPP_EMBEDDED_SIGNUP_FAILED', actor=actor, signup=signup, failure_code=code, step=step,
                   waba_id=signup.verified_waba_id or signup.claimed_waba_id,
                   phone_number_id=signup.verified_phone_number_id or signup.claimed_phone_number_id)
    except Exception:  # noqa: BLE001 — la auditoría de una falla no debe tapar la falla
        logger.exception('embedded_signup audit failed attempt=%s', signup.pk)


# ── Retomar ─────────────────────────────────────────────────────────────────

RESUMABLE = (Status.EXCHANGED, Status.REGISTERING, Status.REGISTERED, Status.LINKED)


def resume_attempt(*, business: Business, actor, attempt_id, session=None) -> SignupOutcome:
    """Continúa desde el último paso confirmado con la credencial guardada. Lo
    puede retomar cualquier owner/admin del comercio (queda auditado)."""
    _require_enabled()
    _require_actor(actor, business)
    signup = _load(business, attempt_id)
    if signup.status in WhatsAppEmbeddedSignup.TERMINAL:
        return SignupOutcome(signup=signup, replay=True)
    if signup.status not in RESUMABLE:
        raise EmbeddedSignupError('attempt_not_resumable', 'El intento no puede retomarse.', status=409)
    now = _now()
    taken = WhatsAppEmbeddedSignup.objects.filter(
        Q(lease_until__isnull=True) | Q(lease_until__lte=now), pk=signup.pk, status__in=RESUMABLE,
    ).update(lease_generation=F('lease_generation') + 1, lease_until=now + LEASE_TTL, updated_at=now)
    if not taken:
        raise EmbeddedSignupError('signup_in_progress', 'El alta se está procesando; reintentar luego.', status=409,
                                  retryable=True)
    signup.refresh_from_db()
    generation = signup.lease_generation
    try:
        _guarded(signup.pk, generation, failure_code='', failed_step='', retryable=False)
        _advance(signup.pk, generation, actor=actor, session=session)
    except _LeaseLost:
        logger.warning('embedded_signup lease lost attempt=%s', signup.pk)
    signup.refresh_from_db()
    return SignupOutcome(signup=signup)


def get_attempt(*, business: Business, actor, attempt_id) -> WhatsAppEmbeddedSignup:
    _require_enabled()
    _require_actor(actor, business)
    return _load(business, attempt_id)


# ── Máquina de estados ──────────────────────────────────────────────────────

def _advance(signup_id, generation: int, *, actor, session) -> None:
    """Avanza paso a paso hasta terminar o quedar esperando. Cada paso relee la fila."""
    for _ in range(6):
        signup = WhatsAppEmbeddedSignup.objects.select_related('business').get(pk=signup_id)
        if signup.lease_generation != generation:
            raise _LeaseLost()
        step = {
            Status.EXCHANGED: _step_verify,
            Status.REGISTERING: _step_register,
            Status.REGISTERED: _step_link,
            Status.LINKED: _step_subscribe,
        }.get(signup.status)
        if step is None:
            break
        if not step(signup, generation, actor=actor, session=session):
            break
    _release(signup_id, generation)


def _token(signup: WhatsAppEmbeddedSignup) -> str:
    return decrypt_agent_secret(signup.encrypted_access_token)


def _pending(signup, generation, code: str, step: str, *, retryable: bool = True) -> bool:
    """El intento queda abierto (conserva token y reserva) a la espera de `resume`."""
    _guarded(signup.pk, generation, failure_code=code, failed_step=step, retryable=retryable)
    return False


def _fail(signup, generation, code: str, step: str, *, actor, keep_pin: bool = False) -> bool:
    _guarded(signup.pk, generation, **_terminal_fields(Status.FAILED, code=code, step=step, keep_pin=keep_pin))
    _audit_failure(signup, actor, code, step)
    return False


def _meta_failure(signup, generation, exc: mg.MetaGraphError, step: str, *, actor, keep_pin=False) -> bool:
    if exc.transient or exc.code in (mg.INVALID_RESPONSE, mg.NOT_CONFIGURED):
        return _pending(signup, generation, exc.code, step)
    return _fail(signup, generation, exc.code, step, actor=actor, keep_pin=keep_pin)


def _decide_mode(signup, state: mg.PhoneNumberState) -> str | None:
    if signup.declared_event == EVENT_FINISH_COEXISTENCE:
        return Mode.COEXISTENCE if state.is_on_biz_app is True else None
    return Mode.CLOUD_API if state.is_on_biz_app is not True else None


def _step_verify(signup, generation, *, actor, session) -> bool:
    try:
        token = _token(signup)
    except AgentSecretEncryptionError:
        return _pending(signup, generation, 'whatsapp_credential_unreadable', 'verify')
    _require_lease(signup.pk, generation)
    try:
        verification = mg.verify_whatsapp_resources(
            token=token, waba_id=signup.claimed_waba_id, phone_number_id=signup.claimed_phone_number_id,
            session=session, require_explicit_scope=True,
        )
        state = mg.MetaGraphClient(session=session).phone_number_state(signup.claimed_phone_number_id, token)
    except mg.MetaGraphError as exc:
        return _meta_failure(signup, generation, exc, 'verify', actor=actor)
    finally:
        del token
    snapshot = state.as_dict()
    mode = _decide_mode(signup, state)
    if mode is None:
        _guarded(signup.pk, generation, phone_state_before=snapshot)
        return _fail(signup, generation, 'onboarding_mode_mismatch', 'verify', actor=actor)
    if mode == Mode.COEXISTENCE and not coexistence_enabled():
        _guarded(signup.pk, generation, phone_state_before=snapshot)
        return _fail(signup, generation, 'coexistence_disabled', 'verify', actor=actor)
    waba_id, phone_id = verification.waba_id, verification.phone_number.phone_number_id
    reach = {phone_id, *verification.waba_phone_number_ids}

    registration, status, pin = _registration_plan(mode, state)
    fields = {
        'verified_waba_id': waba_id, 'verified_phone_number_id': phone_id, 'onboarding_mode': mode,
        'phone_state_before': snapshot,
    }
    if registration is None:
        # Estado no confirmado: no se escribe en Meta. Queda la reserva y el
        # token (dentro de la ventana) por si la lista se completa con evidencia.
        fields.update(failure_code='registration_state_unknown', failed_step='register', retryable=False)
    else:
        fields.update(registration=registration, status=status)
        if pin is not None:
            fields['encrypted_registration_pin'] = encrypt_agent_secret(pin)
            del pin
    try:
        with transaction.atomic():
            # Aislamiento y reserva atómicos bajo el lock de la WABA (el mismo
            # que toman la vinculación asistida y `associate_channel`); se
            # repite estricto al vincular.
            wl.lock_waba(waba_id)
            wl.require_waba_isolation(signup.business, waba_id, reach)
            _guarded(signup.pk, generation, **fields)
    except wa.WhatsAppAuthorizationError as exc:
        _guarded(signup.pk, generation, phone_state_before=snapshot)
        return _fail(signup, generation, exc.code, 'verify', actor=actor)
    except IntegrityError:
        # Otra alta en curso (de cualquier comercio) reservó este número o esta WABA.
        return _fail(signup, generation, 'signup_in_progress', 'verify', actor=actor)
    return registration is not None


def _registration_plan(mode: str, state: mg.PhoneNumberState):
    """(registration, próximo estado, PIN nuevo) o (None, None, None) si el
    estado no está confirmado. Nunca registra coexistencia ni números conectados."""
    status = (state.status or '').upper()
    if mode == Mode.COEXISTENCE:
        if state.platform_type == wl.REQUIRED_PLATFORM_TYPE:
            return Registration.NOT_REQUIRED, Status.REGISTERED, None
        return None, None, None
    if status == PHONE_CONNECTED and state.platform_type == wl.REQUIRED_PLATFORM_TYPE:
        return Registration.NOT_REQUIRED, Status.REGISTERED, None
    if (
        state.is_on_biz_app is not True and (state.code_verification_status or '').upper() == 'VERIFIED'
        and status in REGISTRATION_ALLOWED_STATUSES
    ):
        return Registration.PENDING, Status.REGISTERING, f'{secrets.randbelow(10 ** 6):06d}'
    return None, None, None


def _step_register(signup, generation, *, actor, session) -> bool:
    try:
        token, pin = _token(signup), decrypt_agent_secret(signup.encrypted_registration_pin)
    except AgentSecretEncryptionError:
        return _pending(signup, generation, 'whatsapp_credential_unreadable', 'register')
    client = mg.MetaGraphClient(session=session)
    phone_id = signup.verified_phone_number_id
    try:
        if signup.registration_attempts > 0:
            # Hubo una llamada con resultado incierto: primero se relee el estado.
            _require_lease(signup.pk, generation)
            state = client.phone_number_state(phone_id, token)
            if (state.status or '').upper() == PHONE_CONNECTED and state.platform_type == wl.REQUIRED_PLATFORM_TYPE:
                _guarded(signup.pk, generation, status=Status.REGISTERED, registration=Registration.PERFORMED,
                         phone_state_after=state.as_dict())
                return True
            if signup.registration_attempts >= MAX_REGISTRATION_ATTEMPTS:
                return _fail(signup, generation, 'registration_attempts_exhausted', 'register', actor=actor,
                             keep_pin=True)
            if (state.status or '').upper() not in REGISTRATION_ALLOWED_STATUSES or state.is_on_biz_app is True:
                _guarded(signup.pk, generation, phone_state_after=state.as_dict())
                return _pending(signup, generation, 'registration_state_unknown', 'register', retryable=False)
        # El intento se cuenta ANTES de la llamada externa (límite de Meta: 10/72 h).
        _guarded(signup.pk, generation, registration_attempts=F('registration_attempts') + 1)
        accepted = client.register_phone(phone_id, token, pin)
    except mg.MetaGraphError as exc:
        return _meta_failure(signup, generation, exc, 'register', actor=actor, keep_pin=True)
    finally:
        del pin
    _audit_register(signup, actor, accepted)
    if not accepted:
        del token
        return _fail(signup, generation, 'phone_registration_rejected', 'register', actor=actor, keep_pin=True)
    try:
        _require_lease(signup.pk, generation)
        state = client.phone_number_state(phone_id, token)
    except mg.MetaGraphError:
        return _pending(signup, generation, 'registration_unconfirmed', 'register')
    finally:
        del token
    if state.platform_type != wl.REQUIRED_PLATFORM_TYPE:
        _guarded(signup.pk, generation, phone_state_after=state.as_dict())
        return _pending(signup, generation, 'registration_unconfirmed', 'register')
    _guarded(signup.pk, generation, status=Status.REGISTERED, registration=Registration.PERFORMED,
             phone_state_after=state.as_dict())
    return True


def _audit_register(signup, actor, accepted: bool) -> None:
    with transaction.atomic():
        signup.refresh_from_db()
        _audit('WHATSAPP_PHONE_REGISTRATION_REQUESTED', actor=actor, signup=signup,
               waba_id=signup.verified_waba_id, phone_number_id=signup.verified_phone_number_id,
               meta_accepted=accepted, attempts=signup.registration_attempts)


def _step_link(signup, generation, *, actor, session) -> bool:
    try:
        token = _token(signup)
    except AgentSecretEncryptionError:
        return _pending(signup, generation, 'whatsapp_credential_unreadable', 'link')
    _require_lease(signup.pk, generation)
    try:
        link = wl.link_whatsapp_channel(
            business=signup.business, waba_id=signup.verified_waba_id,
            phone_number_id=signup.verified_phone_number_id, token=token, actor=actor, reason=LINK_REASON,
            source=wl.SOURCE_EMBEDDED_SIGNUP, session=session, onboarding_mode=signup.onboarding_mode,
        )
    except wa.WhatsAppAuthorizationError as exc:
        if exc.code in _RETRYABLE_LINK:
            return _pending(signup, generation, exc.code, 'link')
        return _fail(signup, generation, exc.code, 'link', actor=actor, keep_pin=signup.registration_attempts > 0)
    except mg.MetaGraphError as exc:
        return _meta_failure(signup, generation, exc, 'link', actor=actor, keep_pin=signup.registration_attempts > 0)
    finally:
        del token
    # Si un corte deja el canal vinculado sin este registro, el próximo `resume`
    # recibe `already_linked` (idempotencia local de link_whatsapp_channel).
    _guarded(signup.pk, generation, status=Status.LINKED, channel_id=link.channel.pk, encrypted_access_token='',
             failure_code='', failed_step='', retryable=False)
    return True


def _step_subscribe(signup, generation, *, actor, session) -> bool:
    if signup.channel_id is None:
        return _pending(signup, generation, 'channel_missing', 'subscribe', retryable=False)
    _require_lease(signup.pk, generation)
    try:
        operation = wv.subscribe_whatsapp_webhook(
            business=signup.business, channel_id=signup.channel_id, actor=actor, session=session,
            source=wl.SOURCE_EMBEDDED_SIGNUP,
        )
    except wa.WhatsAppAuthorizationError as exc:
        # El canal ya existe: nunca se marca como fallido el alta; queda para
        # retomar o para la suscripción del superadmin (endpoint existente).
        return _pending(signup, generation, exc.code, 'subscribe', retryable=exc.code in _RETRYABLE_LINK)
    except mg.MetaGraphError as exc:
        return _pending(signup, generation, exc.code, 'subscribe', retryable=exc.transient)
    webhook = 'already_subscribed' if operation.outcome == wv.OUTCOME_ALREADY_SUBSCRIBED else 'subscribed'
    fields = _terminal_fields(Status.COMPLETED, keep_pin=signup.registration == Registration.PERFORMED)
    fields['lease_until'] = _now() + LEASE_TTL  # se libera al final de _advance
    _guarded(signup.pk, generation, result={'webhook': webhook}, **fields)
    with transaction.atomic():
        signup.refresh_from_db()
        _audit('WHATSAPP_EMBEDDED_SIGNUP_COMPLETED', actor=actor, signup=signup, waba_id=signup.verified_waba_id,
               phone_number_id=signup.verified_phone_number_id, channel_id=str(signup.channel_id),
               onboarding_mode=signup.onboarding_mode, registration=signup.registration, webhook=webhook)
    return False


# ── Limpieza programada ─────────────────────────────────────────────────────

def purge_expired_signups(now: dt.datetime | None = None) -> dict:
    """Cierra intentos vencidos y borra sus secretos temporales. Idempotente;
    no toca intentos con lease vigente. Lo corre Celery beat y el comando
    `purge_whatsapp_signup_secrets`."""
    now = now or _now()
    lease_free = Q(lease_until__isnull=True) | Q(lease_until__lte=now)
    qs = WhatsAppEmbeddedSignup.objects.filter(lease_free)
    counts = {
        'expired_started': qs.filter(status=Status.STARTED, expires_at__lte=now).update(
            updated_at=now, **_terminal_fields(Status.EXPIRED, code='attempt_expired'),
        ),
        'failed_exchanging': qs.filter(status=Status.EXCHANGING).update(
            updated_at=now, **_terminal_fields(Status.FAILED, code='exchange_outcome_unknown', step='exchange'),
        ),
    }
    window = qs.filter(status__in=RESUMABLE, resume_deadline__lte=now)
    counts['expired_resumable'] = (
        window.filter(registration_attempts=0).update(
            updated_at=now, **_terminal_fields(Status.EXPIRED, code='resume_window_expired'),
        )
        + window.filter(registration_attempts__gt=0).update(
            updated_at=now, **_terminal_fields(Status.EXPIRED, code='resume_window_expired', keep_pin=True),
        )
    )
    # Defensa: ningún estado terminal con token (la constraint ya lo impide) ni
    # PIN de un registro que nunca se intentó.
    counts['pins_cleared'] = WhatsAppEmbeddedSignup.objects.filter(
        status__in=WhatsAppEmbeddedSignup.TERMINAL, registration_attempts=0,
    ).exclude(encrypted_registration_pin='').update(encrypted_registration_pin='', updated_at=now)
    if any(counts.values()):
        logger.info('embedded_signup purge %s', ' '.join(f'{k}={v}' for k, v in sorted(counts.items())))
    return counts
