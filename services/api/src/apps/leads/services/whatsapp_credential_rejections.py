"""Rechazos de credencial que Meta le dio al agente — PROD-14 PR 3.1.

`POST /api/v1/integrations/agent/whatsapp/credential-rejections/` (HMAC). El
agente informa que Meta rechazó la credencial de un canal al enviar; solo
códigos, nunca el token ni el cuerpo de Meta.

Códigos (documentación de Meta verificada 2026-12-21: Graph API «Handling
errors» y Cloud API «Error codes», tabla «Authorization errors»):
- 190 «access token has expired» / OAuthException (subcódigos 458, 459, 460,
  463, 464, 467, 492), 102 (sesión de la API), 0 (no se pudo autenticar al
  usuario de la app) → categoría `token`;
- 10, 3 y 200-299 (permiso no otorgado o quitado, capacidad) → `permission`.

Ninguno invalida nada por sí solo (puede ser un error de Meta, de otra
conexión o transitorio):
- `token`: se CONFIRMA con `GET /debug_token` (token de app). Solo
  `is_valid=false` marca la autorización `invalid` (mismo estado y bloqueo
  que `account_update`: el agente deja de recibir la credencial). Válido → no
  confirmado; error transitorio → reintento acotado; resto → para el equipo.
- `permission`: queda registrado para el equipo (Platform Admin).
- Autorización de plataforma (compartida por varios comercios): nunca se
  invalida por esta vía; queda registrada.
- `connection_ref` distinto de la conexión vigente del número: es de una
  conexión anterior y no toca la actual.
"""
from __future__ import annotations

import datetime as dt
import logging
import re

from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.accounts.models import AccessAuditLog
from apps.business.models import Business
from apps.notifications.business_notifications import on_commit_safely

from .. import errors
from ..crypto import AgentSecretEncryptionError
from ..models import AgentChannel, AgentInstance, WhatsAppAuthorization, WhatsAppCredentialRejection
from . import meta_graph as mg
from .whatsapp_authorizations import connection_ref as current_connection_ref

logger = logging.getLogger('apps.leads.whatsapp_credential_rejections')

CONTRACT_VERSION = 1
Category = WhatsAppCredentialRejection.Category
Status = WhatsAppCredentialRejection.Status

TOKEN_CODES = frozenset({0, 102, 190})
PERMISSION_CODES = frozenset({3, 10, *range(200, 300)})
_PNID_RE = re.compile(r'^[0-9]{1,32}$')
_REF_RE = re.compile(r'^[0-9a-f]{64}$')
_FIELDS = {'contract_version', 'phone_number_id', 'connection_ref', 'meta_code', 'meta_subcode'}
LEASE_TTL = dt.timedelta(minutes=2)
RETRY_BASE = dt.timedelta(minutes=2)
MAX_ATTEMPTS = 5


def _int_or_none(value, *, required: bool) -> int | None:
    if value is None and not required:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or not (0 <= value < 2 ** 31):
        raise errors.invalid_request('Código de Meta inválido.')
    return value


def _parse(payload) -> dict:
    if not isinstance(payload, dict) or set(payload) - _FIELDS or payload.get('contract_version') != CONTRACT_VERSION:
        raise errors.invalid_request('Contrato inválido.')
    pnid, ref = payload.get('phone_number_id'), payload.get('connection_ref')
    if not isinstance(pnid, str) or not _PNID_RE.fullmatch(pnid):
        raise errors.invalid_request('phone_number_id inválido.')
    if not isinstance(ref, str) or not _REF_RE.fullmatch(ref):
        raise errors.invalid_request('connection_ref inválido.')
    code = _int_or_none(payload.get('meta_code'), required=True)
    subcode = _int_or_none(payload.get('meta_subcode'), required=False)
    if code in TOKEN_CODES:
        category = Category.TOKEN
    elif code in PERMISSION_CODES:
        category = Category.PERMISSION
    else:
        raise errors.invalid_request('meta_code no es un rechazo de credencial.')
    return {'phone_number_id': pnid, 'connection_ref': ref, 'meta_code': code, 'meta_subcode': subcode,
            'category': category}


def _audit(rejection: WhatsAppCredentialRejection, action: str, **details) -> None:
    AccessAuditLog.objects.create(
        action=action, actor=None, actor_type=AccessAuditLog.ActorType.SYSTEM, business_id=rejection.business_id,
        entity_type='whatsapp_credential_rejection', entity_id=str(rejection.pk),
        details={
            'source': 'agent', 'channel_id': str(rejection.channel_id),
            'authorization_id': str(rejection.authorization_id) if rejection.authorization_id else None,
            'category': rejection.category, 'meta_code': rejection.meta_code, 'meta_subcode': rejection.meta_subcode,
            'status': rejection.status, **details,
        },
    )


def _schedule(rejection_id) -> None:
    def _enqueue():
        from ..tasks import confirm_whatsapp_credential_rejection

        confirm_whatsapp_credential_rejection.delay(str(rejection_id))

    on_commit_safely(_enqueue, description=f'credential_rejection confirm id={rejection_id}')


def receive_credential_rejection(agent_instance: AgentInstance, payload) -> dict:
    data = _parse(payload)
    channel = (
        AgentChannel.objects.select_related('whatsapp_authorization')
        .filter(provider=AgentChannel.Provider.WHATSAPP_CLOUD, phone_number_id=data['phone_number_id'],
                is_active=True, agent_instance=agent_instance)
        .first()
    )
    result = _record(channel, data)
    logger.info(
        'whatsapp_credential_rejection agent=%s pnid=%s code=%s subcode=%s result=%s',
        agent_instance.external_id, data['phone_number_id'], data['meta_code'], data['meta_subcode'], result,
    )
    return {'ok': True, 'contract_version': CONTRACT_VERSION, 'result': result}


def _record(channel: AgentChannel | None, data: dict) -> str:
    if channel is None:
        return 'ignored_channel_inactive'
    if current_connection_ref(channel) != data['connection_ref']:
        return 'ignored_previous_connection'
    authorization = channel.whatsapp_authorization
    if authorization.status != WhatsAppAuthorization.Status.ACTIVE:
        return 'ignored_authorization_not_active'
    platform = authorization.is_platform
    status = Status.PENDING if data['category'] == Category.TOKEN and not platform else Status.RECORDED
    now = timezone.now()
    for _ in range(2):
        open_row = WhatsAppCredentialRejection.objects.filter(
            connection_ref=data['connection_ref'], category=data['category'], status=Status.PENDING,
        ).first()
        if open_row is not None:
            WhatsAppCredentialRejection.objects.filter(pk=open_row.pk).update(
                reports_count=F('reports_count') + 1, updated_at=now,
            )
            return 'merged'
        try:
            with transaction.atomic():
                rejection = WhatsAppCredentialRejection.objects.create(
                    business_id=channel.business_id, channel=channel, authorization=authorization,
                    connection_ref=data['connection_ref'], category=data['category'], meta_code=data['meta_code'],
                    meta_subcode=data['meta_subcode'], status=status,
                    next_check_at=now if status == Status.PENDING else None,
                    resolved_at=None if status == Status.PENDING else now,
                )
                _audit(rejection, 'WHATSAPP_CREDENTIAL_REJECTED_BY_META',
                       scope='platform' if platform else 'business')
                if status == Status.PENDING:
                    _schedule(rejection.pk)
            return 'confirmation_scheduled' if status == Status.PENDING else 'recorded'
        except IntegrityError:
            continue
    return 'merged'


# ── Confirmación ─────────────────────────────────────────────────────────────

def _claim(rejection_id, now) -> WhatsAppCredentialRejection | None:
    updated = WhatsAppCredentialRejection.objects.filter(pk=rejection_id, status=Status.PENDING).filter(
        Q(lease_until__isnull=True) | Q(lease_until__lte=now),
    ).update(lease_until=now + LEASE_TTL, attempts=F('attempts') + 1, updated_at=now)
    return WhatsAppCredentialRejection.objects.filter(pk=rejection_id).first() if updated else None


SUPERSEDED = 'superseded'


def _owned(rejection: WhatsAppCredentialRejection):
    """La fila sigue abierta y es de ESTE intento (`attempts` lo identifica:
    cada `_claim` lo incrementa). Un trabajador cuyo lease venció mientras
    esperaba a Meta ya no puede cerrarla ni reprogramarla."""
    return WhatsAppCredentialRejection.objects.filter(
        pk=rejection.pk, status=Status.PENDING, attempts=rejection.attempts,
    )


def _close(rejection: WhatsAppCredentialRejection, status: str, *, code: str = '', **audit) -> str:
    now = timezone.now()
    fields = {
        'status': status, 'last_error_code': code[:64], 'lease_until': None, 'next_check_at': None,
        'resolved_at': now, 'updated_at': now,
    }
    if not _owned(rejection).update(**fields):
        logger.info('whatsapp_credential_rejection superseded rejection_id=%s', rejection.pk)
        return SUPERSEDED
    for name, value in fields.items():
        setattr(rejection, name, value)
    _audit(rejection, 'WHATSAPP_CREDENTIAL_REJECTION_RESOLVED', **audit)
    return status


def confirm_rejection(rejection_id, *, session=None, now=None) -> str | None:
    """Un intento de confirmación. Idempotente; un trabajador por vez."""
    now = now or timezone.now()
    rejection = _claim(rejection_id, now)
    if rejection is None:
        return None
    authorization = rejection.authorization
    channel = rejection.channel
    if (
        authorization is None or authorization.is_platform
        or authorization.status != WhatsAppAuthorization.Status.ACTIVE
        or not channel.is_active or current_connection_ref(channel) != rejection.connection_ref
    ):
        return _close(rejection, Status.STALE)
    # Versión de la credencial consultada: si el token rota (o cambia la
    # autorización) mientras Meta responde, el resultado tardío no aplica.
    checked = _credential_version(authorization)
    try:
        token = authorization.get_token()
    except AgentSecretEncryptionError:
        return _close(rejection, Status.INCONCLUSIVE, code='credential_undecryptable')
    try:
        data = mg.MetaGraphClient(session=session).debug_token(token)
    except mg.MetaGraphError as exc:
        if exc.transient and rejection.attempts < MAX_ATTEMPTS:
            updated = _owned(rejection).update(
                last_error_code=exc.code[:64], lease_until=None, updated_at=timezone.now(),
                next_check_at=now + RETRY_BASE * (2 ** (rejection.attempts - 1)),
            )
            return 'retry' if updated else SUPERSEDED
        return _close(rejection, Status.INCONCLUSIVE, code=exc.code)
    finally:
        del token
    is_valid = data.get('is_valid')
    if is_valid is True:
        return _close(rejection, Status.NOT_CONFIRMED)
    if is_valid is not False:
        return _close(rejection, Status.INCONCLUSIVE, code=mg.INVALID_RESPONSE)
    return _invalidate(rejection, checked)


def _credential_version(authorization: WhatsAppAuthorization) -> tuple:
    """Identidad de la credencial concreta (no solo de la autorización): el
    cifrado cambia con cada rotación (Fernet no es determinístico) y
    `updated_at` con cualquier cambio de la fila. Nunca se loguea."""
    return (authorization.encrypted_access_token, authorization.updated_at)


def _invalidate(rejection: WhatsAppCredentialRejection, checked: tuple) -> str:
    """Mismo orden de locks que el resto (Business → autorización → canal).
    Revalida bajo lock la conexión y la versión de la credencial que Meta
    rechazó: un resultado tardío nunca invalida un token rotado ni otra
    conexión (queda `stale`)."""
    with transaction.atomic():
        Business.objects.select_for_update(no_key=True).filter(pk=rejection.business_id).first()
        authorization = WhatsAppAuthorization.objects.select_for_update().get(pk=rejection.authorization_id)
        channel = AgentChannel.objects.select_for_update(of=('self',)).get(pk=rejection.channel_id)
        if not _owned(rejection).select_for_update().exists():
            return SUPERSEDED
        if (
            authorization.is_platform or authorization.status != WhatsAppAuthorization.Status.ACTIVE
            or not channel.is_active or current_connection_ref(channel) != rejection.connection_ref
        ):
            return _close(rejection, Status.STALE)
        if _credential_version(authorization) != checked:
            return _close(rejection, Status.STALE, code='credential_rotated')
        authorization.status = WhatsAppAuthorization.Status.INVALID
        authorization.save(update_fields=['status', 'updated_at'])
        result = _close(rejection, Status.CONFIRMED, local_effect='authorization_invalid')
    logger.warning(
        'whatsapp_credential_rejection confirmed rejection_id=%s authorization_id=%s',
        rejection.pk, rejection.authorization_id,
    )
    return result


def retry_due_rejections(now=None, *, session=None) -> dict:
    """Celery beat: confirmaciones vencidas (o con el lease vencido)."""
    now = now or timezone.now()
    due = WhatsAppCredentialRejection.objects.filter(status=Status.PENDING, next_check_at__lte=now).filter(
        Q(lease_until__isnull=True) | Q(lease_until__lte=now),
    ).values_list('pk', flat=True)[:50]
    counts = {'checked': 0}
    for pk in list(due):
        try:
            confirm_rejection(pk, session=session, now=now)
        except Exception:  # noqa: BLE001
            logger.exception('whatsapp_credential_rejection retry_failed id=%s', pk)
            continue
        counts['checked'] += 1
    return counts
