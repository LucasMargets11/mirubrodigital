"""Desconexión voluntaria de WhatsApp por el comercio — PROD-14 PR 3.

Desconectar es que Mi Rubro deje de usar el número. NO es eliminar la cuenta de
WhatsApp Business: la WABA, el número, su historial en Meta, las conversaciones
y los leads se conservan. Solo canales vinculados por Embedded Signup; los de
la vía asistida (WABA de plataforma, posiblemente compartida) los desconecta el
equipo de Mi Rubro con las herramientas existentes (`whatsapp_restrictions`).

Dos fases:

1. LOCAL, en una transacción (orden de locks de PROD-14: Business → config →
   WABA → autorización → canal):
   - canal inactivo (`deactivated_at`);
   - la autorización PROPIA del comercio se revoca si ningún otro canal activo
     la usa (nunca una de plataforma);
   - la atención automática se pausa si el comercio se queda sin otro canal
     operativo;
   - las altas de Embedded Signup de ese canal que seguían abiertas se cierran
     (si no, un `resume` podría volver a suscribir la app);
   - registro `WhatsAppDisconnection` + auditoría.
   Desde el commit el agente ya no recibe la credencial (`channel_disabled`):
   no hay nuevos envíos automáticos por esa conexión.

2. REMOTA, después del commit, idempotente y reintentable: desuscribir la app
   de los webhooks de la WABA (`DELETE /{WABA}/subscribed_apps`, documentado)
   solo si NINGÚN canal activo (de ningún comercio) usa esa WABA. Se evalúa y
   ejecuta bajo `lock_waba`, así que una vinculación concurrente de la misma
   WABA espera o se ve. Si Meta ya no acepta la credencial (el comercio quitó
   el acceso), no hay nada que desuscribir con ella. Al resolverse, el token
   cifrado de la autorización revocada se reemplaza por una marca: Mi Rubro no
   conserva una credencial que ya no usa.

Lo que NO se hace, a propósito:
- revocar el token ante Meta: no hay un endpoint documentado para el token de
  integración del comercio (verificado 2026-12-21); el comercio puede quitar el
  acceso desde su Business Manager;
- `deregister` del número: lo deja inutilizable con Cloud API para el comercio
  (también con otro proveedor) y tiene un límite de 10 por 72 h.
"""
from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.accounts.platform_audit import record_platform_action
from apps.business.models import Business

from ..crypto import AgentSecretEncryptionError
from ..models import (
    AgentChannel, ReceptionistConfig, WhatsAppAuthorization, WhatsAppDisconnection, WhatsAppEmbeddedSignup, lock_waba,
)
from . import meta_graph as mg
from . import whatsapp_authorizations as wa
from . import whatsapp_link as wl
from .human_messages import cancel_pending_for_channel

logger = logging.getLogger('apps.leads.whatsapp_disconnection')

Status = WhatsAppDisconnection.Status
Webhook = WhatsAppDisconnection.Webhook

CONTRACT_VERSION = 1
LEASE_TTL = dt.timedelta(minutes=2)
RETRY_BASE = dt.timedelta(minutes=5)
RETRY_MAX = dt.timedelta(hours=6)
# Después de estos intentos automáticos queda para el equipo (sigue visible).
MAX_AUTOMATIC_ATTEMPTS = 8
# PR 3.1: tope técnico para conservar el token de una desconexión cuya
# desuscripción no se confirma (falla permanente o sin reintentos). Vencido,
# se descarta igual y queda `webhook=unconfirmed`. El valor es una decisión
# pendiente de aprobación (no es un plazo legal).
CREDENTIAL_MAX_PENDING = dt.timedelta(days=7)
# Marca que reemplaza el token de una autorización ya desconectada. Nunca es
# un token válido: no cumple el largo mínimo que exigen Meta y `_validate_token`.
TOKEN_TOMBSTONE = 'disconnected'
# Errores de Meta que significan que la credencial ya no sirve para esa WABA.
_ACCESS_LOST = frozenset({
    mg.TOKEN_INVALID, mg.TOKEN_EXPIRED, mg.TOKEN_APP_MISMATCH, mg.DATA_ACCESS_EXPIRED, mg.PERMISSION_DENIED,
    mg.PERMISSIONS_MISSING, mg.SCOPE_NOT_GRANTED, mg.RESOURCE_NOT_FOUND,
})
# Altas de Embedded Signup que quedan abiertas sobre un canal ya vinculado.
_OPEN_SIGNUP = ('exchanged', 'registering', 'registered', 'linked')
# PR 3.1: una vinculación en curso sobre la misma WABA (alta que reservó la
# WABA y todavía no activó su canal). Mientras exista, la desuscripción espera:
# si termina, su canal activo mantiene la suscripción; si falla, se reintenta.
WABA_LINK_IN_PROGRESS = 'waba_link_in_progress'


def _waba_link_in_progress(waba_id: str, *, exclude_channel) -> bool:
    return WhatsAppEmbeddedSignup.objects.filter(
        verified_waba_id=waba_id, status__in=WhatsAppEmbeddedSignup.RESERVING,
    ).exclude(channel_id=exclude_channel).exists()


class DisconnectionError(Exception):
    """Error de dominio para la API: código técnico, sin datos sensibles."""

    def __init__(self, code: str, message: str, *, status: int = 409):
        super().__init__(message)
        self.code = code
        self.status = status

    def as_body(self) -> dict:
        return {'code': self.code, 'detail': str(self), 'field': None, 'retryable': False}


@dataclass(frozen=True)
class DisconnectionOutcome:
    disconnection: WhatsAppDisconnection
    replay: bool


def _now():
    return timezone.now()


def _audit(action: str, *, actor, business, disconnection: WhatsAppDisconnection, **details) -> None:
    common = {
        'channel_id': str(disconnection.channel_id), 'phone_number_id': disconnection.phone_number_id,
        'waba_id': disconnection.waba_id or None, 'status': disconnection.status,
        'webhook': disconnection.webhook, **details,
    }
    if actor is not None:
        record_platform_action(
            action=action, actor=actor, business=business, entity_type='whatsapp_disconnection',
            entity_id=str(disconnection.pk), details=common,
        )
        return
    from apps.accounts.models import AccessAuditLog

    AccessAuditLog.objects.create(
        action=action, actor=None, actor_type=AccessAuditLog.ActorType.SYSTEM, business=business,
        entity_type='whatsapp_disconnection', entity_id=str(disconnection.pk), details={'source': 'system', **common},
    )


def _is_embedded_signup(channel: AgentChannel) -> bool:
    return wa.is_embedded_signup_channel(channel)


def _operable_channels(business_id, *, exclude) -> int:
    now = _now()
    channels = (
        AgentChannel.objects.filter(business_id=business_id, is_active=True).exclude(pk=exclude)
        .select_related('whatsapp_authorization')
    )
    return sum(1 for channel in channels if wa.channel_credential_problem(channel, now) is None)


def _pause_attention(config: ReceptionistConfig, *, actor, disconnection_channel) -> None:
    """Misma escritura versionada y auditoría obligatoria que las otras pausas."""
    from .receptionist_config import ATTENTION_FIELD, SOURCE_BUSINESS, _audit as config_audit, _save

    previous_version = config.version
    config.automatic_attention_enabled = False
    _save(config)
    config_audit(
        'RECEPTIONIST_CONFIG_UPDATED', config=config, actor=actor, source=SOURCE_BUSINESS,
        changed_fields=[ATTENTION_FIELD], previous_version=previous_version,
        automatic_attention='paused_by_whatsapp_disconnection', channel_id=str(disconnection_channel),
    )


def _close_open_signups(channel: AgentChannel, now) -> int:
    """Altas abiertas sobre el canal: se cierran sin token ni reserva."""
    return WhatsAppEmbeddedSignup.objects.filter(channel=channel, status__in=_OPEN_SIGNUP).update(
        status=WhatsAppEmbeddedSignup.Status.CANCELED, encrypted_access_token='', failure_code='channel_disconnected',
        failed_step='', retryable=False, lease_until=None, resume_deadline=None, completed_at=now, updated_at=now,
    )


def disconnect_channel(*, business: Business, channel_id, actor, confirm, session=None) -> DisconnectionOutcome:
    """Desconecta un canal de Embedded Signup del comercio. Idempotente: repetirlo
    devuelve la misma desconexión y, si la parte remota quedó pendiente, la reintenta."""
    wl.require_business_link_actor(actor, business)
    if confirm is not True:
        raise DisconnectionError('confirmation_required', 'Falta confirmar la desconexión.', status=400)
    channel = AgentChannel.objects.filter(pk=channel_id, business=business).first()
    if channel is None:
        raise DisconnectionError('channel_not_found', 'Número inexistente para este comercio.', status=404)
    existing = WhatsAppDisconnection.objects.filter(channel=channel).first()
    if existing is not None:
        if existing.status != Status.COMPLETED:
            existing = run_remote_cleanup(existing.pk, session=session)
        return DisconnectionOutcome(existing, replay=True)
    if not channel.is_active:
        raise DisconnectionError('channel_not_active', 'Ese número ya no está activo en Mi Rubro.')
    if not _is_embedded_signup(channel):
        raise DisconnectionError(
            'channel_managed_by_team', 'Este número lo conectó el equipo de Mi Rubro: pedí la baja al equipo.',
        )
    disconnection = _disconnect_locally(business=business, channel=channel, actor=actor)
    if disconnection.status != Status.COMPLETED:
        disconnection = run_remote_cleanup(disconnection.pk, session=session)
    return DisconnectionOutcome(disconnection, replay=False)


def _disconnect_locally(*, business: Business, channel: AgentChannel, actor) -> WhatsAppDisconnection:
    with transaction.atomic():
        Business.objects.select_for_update(no_key=True).filter(pk=business.pk).first()
        config = ReceptionistConfig.objects.select_for_update().filter(business=business).first()
        lock_waba(channel.waba_id)
        authorization = None
        if channel.whatsapp_authorization_id is not None:
            authorization = wa._locked_authorization(channel.whatsapp_authorization_id)
        locked = (
            AgentChannel.objects.select_for_update(of=('self',)).filter(pk=channel.pk, business=business).first()
        )
        if locked is None or not locked.is_active or locked.whatsapp_authorization_id != channel.whatsapp_authorization_id:
            raise DisconnectionError('channel_changed_concurrently', 'El número cambió mientras se desconectaba; reintentá.')
        if WhatsAppDisconnection.objects.filter(channel=locked).exists():
            raise DisconnectionError('channel_changed_concurrently', 'El número cambió mientras se desconectaba; reintentá.')
        now = _now()
        # La atención se decide antes de desactivar: ¿queda otro canal operativo?
        others_operable = _operable_channels(business.pk, exclude=locked.pk)
        locked.is_active = False
        locked.deactivated_at = now
        locked.save(update_fields=['is_active', 'deactivated_at'])

        revoked = False
        if (
            authorization is not None and not authorization.is_platform
            and authorization.owner_business_id == business.pk
            and authorization.status != WhatsAppAuthorization.Status.REVOKED
            and not AgentChannel.objects.filter(whatsapp_authorization=authorization, is_active=True).exists()
        ):
            authorization.status = WhatsAppAuthorization.Status.REVOKED
            authorization.revoked_at = now
            authorization.save(update_fields=['status', 'revoked_at', 'updated_at'])
            revoked = True
            wa._audit(
                'WHATSAPP_AUTHORIZATION_REVOKED', authorization=authorization, actor=actor, business=business,
                previous_status='active', meta_revocation=wa.META_REVOCATION_NOT_PERFORMED,
                reason='Desconexión del comercio',
            )

        paused = False
        if config is not None and config.automatic_attention_enabled and others_operable == 0:
            _pause_attention(config, actor=actor, disconnection_channel=locked.pk)
            paused = True

        closed = _close_open_signups(locked, now)
        # Mensajes del equipo que todavía no salieron hacia el agente: se
        # cancelan (los que ya están en vuelo terminan solos y el agente no
        # los envía por otra conexión).
        staff_canceled = cancel_pending_for_channel(locked, now=now)
        own_authorization = authorization is not None and not authorization.is_platform
        resolved = None
        if not locked.waba_id or not own_authorization:
            resolved = Webhook.NOT_APPLICABLE
        elif AgentChannel.objects.filter(waba_id=locked.waba_id, is_active=True).exists():
            resolved = Webhook.KEPT_IN_USE
        disconnection = WhatsAppDisconnection.objects.create(
            business=business, channel=locked, authorization=authorization, actor=actor,
            waba_id=locked.waba_id, phone_number_id=locked.phone_number_id,
            attention_paused=paused, authorization_revoked=revoked,
            **(_resolved_fields(resolved, now) if resolved else {}),
        )
        if resolved:
            _discard_token(disconnection)
        _audit(
            'WHATSAPP_CHANNEL_DISCONNECTED', actor=actor, business=business, disconnection=disconnection,
            authorization_id=str(authorization.pk) if authorization else None,
            authorization_revoked=revoked, attention_paused=paused, signups_closed=closed,
            staff_messages_canceled=staff_canceled,
            meta_token_revocation='not_available', phone_deregistered=False,
        )
    logger.info(
        'whatsapp_disconnection local business_id=%s channel_id=%s disconnection_id=%s',
        business.pk, locked.pk, disconnection.pk,
    )
    return disconnection


def _resolved_fields(webhook: str, now) -> dict:
    return {
        'status': Status.COMPLETED, 'webhook': webhook, 'completed_at': now, 'lease_until': None,
        'next_retry_at': None, 'last_error_code': '',
    }


def _discard_token(disconnection: WhatsAppDisconnection) -> None:
    """Bajo la transacción del llamador: si la autorización quedó revocada y sin
    canales activos, su token cifrado se reemplaza por la marca."""
    if disconnection.authorization_id is None:
        return
    authorization = WhatsAppAuthorization.objects.select_for_update().filter(pk=disconnection.authorization_id).first()
    if (
        authorization is None or authorization.is_platform
        or authorization.status != WhatsAppAuthorization.Status.REVOKED
        or AgentChannel.objects.filter(whatsapp_authorization=authorization, is_active=True).exists()
    ):
        return
    authorization.set_token(TOKEN_TOMBSTONE)
    # Sin tocar `updated_at`: la revocación ya invalidó la evidencia.
    WhatsAppAuthorization.objects.filter(pk=authorization.pk).update(
        encrypted_access_token=authorization.encrypted_access_token,
    )


# PR 3.2 (cierre de 3.1): por qué una desconexión no tiene credencial usable
# para desuscribir. Sin credencial no se llama a Meta ni se da por completada.
CREDENTIAL_UNAVAILABLE = 'whatsapp_credential_unreadable'
CREDENTIAL_NOT_OWNED = 'whatsapp_credential_not_owned'


def _cleanup_credential(disconnection: WhatsAppDisconnection) -> tuple[str | None, str]:
    """(token, '') solo con la credencial PROPIA de esa desconexión: la
    autorización que usaba el canal desconectado, de ese comercio y no de
    plataforma. Nunca busca otra (de otro comercio, de plataforma ni una
    autorización nueva del mismo comercio). Una credencial descartada (marca)
    o ilegible no se recupera: (None, código)."""
    authorization = disconnection.authorization if disconnection.authorization_id else None
    if authorization is None:
        return None, CREDENTIAL_UNAVAILABLE
    if authorization.is_platform or authorization.owner_business_id != disconnection.business_id:
        return None, CREDENTIAL_NOT_OWNED
    try:
        token = authorization.get_token()
    except AgentSecretEncryptionError:
        token = None
    if not token or token == TOKEN_TOMBSTONE:
        return None, CREDENTIAL_UNAVAILABLE
    return token, ''


def _claim(disconnection_id) -> WhatsAppDisconnection | None:
    now = _now()
    updated = WhatsAppDisconnection.objects.filter(pk=disconnection_id).exclude(status=Status.COMPLETED).filter(
        Q(lease_until__isnull=True) | Q(lease_until__lte=now),
    ).update(status=Status.IN_PROGRESS, lease_until=now + LEASE_TTL, updated_at=now)
    return WhatsAppDisconnection.objects.filter(pk=disconnection_id).first() if updated else None


def run_remote_cleanup(disconnection_id, *, session=None) -> WhatsAppDisconnection:
    """Desuscribe la app de la WABA si es seguro. Un trabajador por vez (lease);
    sin lease disponible devuelve el estado actual."""
    disconnection = _claim(disconnection_id)
    if disconnection is None:
        return WhatsAppDisconnection.objects.get(pk=disconnection_id)
    try:
        with transaction.atomic():
            # Bajo el lock de la WABA durante la llamada: una vinculación de la
            # misma WABA espera y su suscripción ocurre después.
            lock_waba(disconnection.waba_id)
            locked = WhatsAppDisconnection.objects.select_for_update().get(pk=disconnection.pk)
            if locked.status == Status.COMPLETED:
                return locked
            if AgentChannel.objects.filter(waba_id=locked.waba_id, is_active=True).exists():
                return _finish(locked, Webhook.KEPT_IN_USE)
            if _waba_link_in_progress(locked.waba_id, exclude_channel=locked.channel_id):
                return _retry_later(locked, WABA_LINK_IN_PROGRESS, automatic=True)
            token, unavailable = _cleanup_credential(locked)
            if token is None:
                return _retry_later(locked, unavailable, automatic=False)
            try:
                confirmed = mg.MetaGraphClient(session=session).unsubscribe_app(locked.waba_id, token)
            except mg.MetaGraphError as exc:
                if exc.code in _ACCESS_LOST:
                    return _finish(locked, Webhook.ACCESS_LOST)
                return _retry_later(locked, exc.code, automatic=exc.transient or exc.code == mg.NOT_CONFIGURED)
            finally:
                del token
            if not confirmed:
                return _retry_later(locked, 'webhook_unsubscribe_unconfirmed', automatic=True)
            return _finish(locked, Webhook.UNSUBSCRIBED)
    except Exception:
        # Un error inesperado no deja el lease tomado hasta su vencimiento.
        WhatsAppDisconnection.objects.filter(pk=disconnection.pk).exclude(status=Status.COMPLETED).update(
            status=Status.ACTION_REQUIRED, lease_until=None, last_error_code='unexpected_error',
            next_retry_at=_now() + RETRY_BASE, updated_at=_now(),
        )
        raise


def _finish(disconnection: WhatsAppDisconnection, webhook: str) -> WhatsAppDisconnection:
    for field, value in _resolved_fields(webhook, _now()).items():
        setattr(disconnection, field, value)
    disconnection.save()
    _discard_token(disconnection)
    _audit('WHATSAPP_DISCONNECTION_COMPLETED', actor=None, business=disconnection.business,
           disconnection=disconnection, attempts=disconnection.attempts)
    return disconnection


def _retry_later(disconnection: WhatsAppDisconnection, code: str, *, automatic: bool) -> WhatsAppDisconnection:
    now = _now()
    disconnection.attempts += 1
    disconnection.status = Status.ACTION_REQUIRED
    disconnection.last_error_code = code[:64]
    disconnection.lease_until = None
    if automatic and disconnection.attempts < MAX_AUTOMATIC_ATTEMPTS:
        delay = min(RETRY_BASE * (2 ** (disconnection.attempts - 1)), RETRY_MAX)
        disconnection.next_retry_at = now + delay
    else:
        disconnection.next_retry_at = None
    escalate = disconnection.next_retry_at is None and disconnection.escalated_at is None
    if escalate:
        disconnection.escalated_at = now
    disconnection.save()
    logger.warning(
        'whatsapp_disconnection remote_pending disconnection_id=%s code=%s attempts=%s',
        disconnection.pk, disconnection.last_error_code, disconnection.attempts,
    )
    if escalate:
        # Sin reintento automático: evidencia para el equipo, una sola vez.
        _audit('WHATSAPP_DISCONNECTION_ESCALATED', actor=None, business=disconnection.business,
               disconnection=disconnection, code=disconnection.last_error_code, attempts=disconnection.attempts,
               credential_discard_due=(disconnection.created_at + CREDENTIAL_MAX_PENDING).isoformat())
        logger.error(
            'whatsapp_disconnection escalated disconnection_id=%s code=%s', disconnection.pk,
            disconnection.last_error_code,
        )
    return disconnection


class EscalationError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _require_platform_staff(reviewer) -> None:
    profile = getattr(reviewer, 'account_profile', None) if reviewer is not None else None
    if profile is None or not profile.is_platform_staff or not reviewer.is_active:
        raise EscalationError('reviewer_not_staff')


def close_unconfirmed(disconnection_id, *, reason: str, reviewer=None, note: str = '') -> WhatsAppDisconnection:
    """PR 3.1: cierra una limpieza remota que no se pudo confirmar. Descarta
    el token propio (si ningún canal activo lo usa) y deja `webhook=unconfirmed`.
    No llama a Meta ni toca canales. Bajo `lock_waba`: espera a un trabajador
    que esté llamando a Meta. Automático (`reason=credential_max_pending`) o
    manual (equipo de plataforma, con nota)."""
    note = (note or '').strip()
    if reviewer is not None:
        _require_platform_staff(reviewer)
        if not 1 <= len(note) <= 280:
            raise EscalationError('note_required')
    with transaction.atomic():
        current = WhatsAppDisconnection.objects.get(pk=disconnection_id)
        lock_waba(current.waba_id)
        locked = WhatsAppDisconnection.objects.select_for_update().get(pk=disconnection_id)
        if locked.status == Status.COMPLETED:
            raise EscalationError('already_completed')
        for field, value in _resolved_fields(Webhook.UNCONFIRMED, _now()).items():
            setattr(locked, field, value)
        locked.save()
        _discard_token(locked)
        details = {'reason': reason, 'attempts': locked.attempts, 'local_effect': 'credential_discarded'}
        if reviewer is not None:
            details['note'] = note
        _audit('WHATSAPP_DISCONNECTION_FORCE_CLOSED', actor=reviewer, business=locked.business,
               disconnection=locked, **details)
    logger.warning('whatsapp_disconnection closed_unconfirmed disconnection_id=%s reason=%s', locked.pk, reason)
    return locked


def request_manual_retry(disconnection_id, *, reviewer, note: str) -> WhatsAppDisconnection:
    """PR 3.1: el equipo pide un reintento más (p. ej. tras corregir la
    configuración). Reinicia el contador automático; no extiende el tope de
    conservación del token (`CREDENTIAL_MAX_PENDING` cuenta desde la desconexión).

    Se rechaza si la credencial propia ya no sirve (descartada, ilegible, de
    plataforma o de otro comercio): un reintento no la recupera ni usa otra.
    Esa desconexión se resuelve con `close_unconfirmed`, y el retiro de la
    suscripción queda a cargo del comercio en Meta (dejar de compartir la
    cuenta con la app) o de una autorización nueva que el comercio otorgue."""
    _require_platform_staff(reviewer)
    note = (note or '').strip()
    if not 1 <= len(note) <= 280:
        raise EscalationError('note_required')
    with transaction.atomic():
        locked = WhatsAppDisconnection.objects.select_for_update().get(pk=disconnection_id)
        if locked.status == Status.COMPLETED:
            raise EscalationError('already_completed')
        token, unavailable = _cleanup_credential(locked)
        del token
        if unavailable:
            raise EscalationError(unavailable)
        locked.attempts = 0
        locked.escalated_at = None
        locked.next_retry_at = _now()
        locked.save(update_fields=['attempts', 'escalated_at', 'next_retry_at', 'updated_at'])
        _audit('WHATSAPP_DISCONNECTION_RETRY_REQUESTED', actor=reviewer, business=locked.business,
               disconnection=locked, note=note)
    return locked


def expire_pending_credentials(now: dt.datetime | None = None) -> int:
    """Celery beat: ninguna credencial queda indefinidamente pendiente de
    descarte. Las desconexiones sin completar más viejas que el tope se cierran
    como `unconfirmed`."""
    now = now or _now()
    due = WhatsAppDisconnection.objects.exclude(status=Status.COMPLETED).filter(
        created_at__lte=now - CREDENTIAL_MAX_PENDING,
    ).values_list('pk', flat=True)[:50]
    closed = 0
    for pk in list(due):
        try:
            close_unconfirmed(pk, reason='credential_max_pending')
        except EscalationError:
            continue
        except Exception:  # noqa: BLE001
            logger.exception('whatsapp_disconnection expire_failed disconnection_id=%s', pk)
            continue
        closed += 1
    return closed


def retry_pending_disconnections(now: dt.datetime | None = None, *, session=None) -> dict:
    """Celery beat: reintenta las limpiezas remotas vencidas (y las que un corte
    dejó con el lease vencido). Idempotente."""
    now = now or _now()
    due = WhatsAppDisconnection.objects.filter(
        Q(status=Status.ACTION_REQUIRED, next_retry_at__lte=now)
        | Q(status=Status.IN_PROGRESS, lease_until__lte=now)
        | Q(status=Status.IN_PROGRESS, lease_until__isnull=True),
    ).values_list('pk', flat=True)[:50]
    counts = {'retried': 0, 'completed': 0}
    for pk in list(due):
        try:
            result = run_remote_cleanup(pk, session=session)
        except Exception:  # noqa: BLE001 - una falla no detiene las demás
            logger.exception('whatsapp_disconnection retry_failed disconnection_id=%s', pk)
            continue
        counts['retried'] += 1
        counts['completed'] += int(result.status == Status.COMPLETED)
    counts['expired'] = expire_pending_credentials(now)
    return counts


def serialize(disconnection: WhatsAppDisconnection) -> dict:
    """Sin tokens, ids de WABA ni de número."""
    evidence = disconnection.channel.meta_verification if isinstance(disconnection.channel.meta_verification, dict) else {}
    phone = evidence.get('phone') if isinstance(evidence.get('phone'), dict) else {}
    retryable = disconnection.status == Status.ACTION_REQUIRED and disconnection.last_error_code not in (
        'whatsapp_credential_unreadable',
    )
    return {
        'contract_version': CONTRACT_VERSION,
        'disconnection_id': str(disconnection.pk),
        'channel_id': str(disconnection.channel_id),
        'display_phone_number': phone.get('display_phone_number') or None,
        'status': disconnection.status,
        'webhook': disconnection.webhook,
        'attention_paused': disconnection.attention_paused,
        'error': {'code': disconnection.last_error_code, 'retryable': retryable}
        if disconnection.status == Status.ACTION_REQUIRED else None,
        'steps': _steps(disconnection),
        'created_at': disconnection.created_at.isoformat(),
        'completed_at': disconnection.completed_at.isoformat() if disconnection.completed_at else None,
    }


def _steps(disconnection: WhatsAppDisconnection) -> dict:
    """PR 3.1: los cuatro efectos por separado, sin presentar la desuscripción de
    webhooks como una revocación de permisos en Meta.

    - `local`: Mi Rubro dejó de usar el número (siempre `completed`: es la
      transacción que crea este registro).
    - `webhooks`: estado de la suscripción de la app a la WABA.
    - `meta_permissions`: `not_revoked` siempre. Mi Rubro no puede revocar el
      acceso que el comercio le dio en Meta (no hay endpoint documentado para
      el token de integración); lo quita el comercio desde Meta.
    - `credential`: `deleted` (token propio descartado), `pending` (se
      descarta al terminar la parte remota) o `not_owned` (autorización de
      plataforma o usada por otro canal: no es de este comercio).
    """
    if not disconnection.authorization_revoked:
        credential = 'not_owned'
    elif disconnection.status == Status.COMPLETED:
        credential = 'deleted'
    else:
        credential = 'pending'
    return {
        'local': 'completed',
        'webhooks': disconnection.webhook,
        'meta_permissions': 'not_revoked',
        'credential': credential,
    }


def latest_disconnection(business: Business | None) -> dict | None:
    """La desconexión más reciente que todavía importa mostrar: una con limpieza
    pendiente, o una terminada en las últimas 24 h y sin un número activo
    vinculado después."""
    if business is None:
        return None
    recent = (
        WhatsAppDisconnection.objects.select_related('channel')
        .filter(business=business).order_by('-created_at').first()
    )
    if recent is None:
        return None
    if recent.status == Status.COMPLETED:
        newer = AgentChannel.objects.filter(business=business, is_active=True, created_at__gt=recent.created_at)
        if recent.completed_at < _now() - dt.timedelta(hours=24) or newer.exists():
            return None
    return serialize(recent)
