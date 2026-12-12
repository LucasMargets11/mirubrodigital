"""Revocación local y desactivación de canales WhatsApp — PROD-10C3B.

Operaciones RESTRICTIVAS y de emergencia desde Platform Admin (solo
superadmin):
- No exigen la atención automática pausada ni la tocan.
- Funcionan con la Recepcionista suspendida, vencida o cancelada: el
  Business se resuelve con `admin_restrictive_business` (solo HQ).
- No llaman a Meta: la revocación es LOCAL (el token sigue válido allá) y la
  desactivación no desuscribe webhooks.
- No borran nada: autorización, canales, WABA, número, instancia,
  conversaciones e historial se conservan.
- Idempotentes: una repetición no escribe ni audita de nuevo.

Bloqueo efectivo: `channel_credential_problem` (revocada / canal inactivo) y
`resolve_channel_by_phone` (solo canales activos) dejan de entregar la
credencial; la evidencia de Meta deja de ser vigente por la misma regla, y
una reverificación en curso aborta al revalidar su foto (cambió
`updated_at` o `is_active`).

Lock order: Business NO KEY UPDATE → autorización → canal (el de 10C1–10C3A).
"""
from __future__ import annotations

from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from apps.accounts.platform_audit import record_platform_action
from apps.business.models import Business

from ..models import AgentChannel, WhatsAppAuthorization
from . import whatsapp_authorizations as wa
from . import whatsapp_link as wl

_fail = wa._fail

OUTCOME_REVOKED = 'revoked'
OUTCOME_ALREADY_REVOKED = 'already_revoked'
OUTCOME_DEACTIVATED = 'deactivated'
OUTCOME_ALREADY_INACTIVE = 'already_inactive'


@dataclass(frozen=True)
class WhatsAppRestriction:
    """Resultado sin secretos."""
    outcome: str
    authorization: WhatsAppAuthorization | None
    channels: tuple[AgentChannel, ...]


def _lock_business(business: Business) -> None:
    Business.objects.select_for_update(no_key=True).filter(pk=business.pk).first()


def revoke_business_whatsapp_authorization(*, business: Business, authorization_id, actor, reason: str) -> WhatsAppRestriction:
    """Revoca localmente una autorización PROPIA del comercio. Terminal: nada la reactiva."""
    wl._require_superadmin(actor)
    reason = wl._clean_reason(reason)
    with transaction.atomic():
        _lock_business(business)
        found = WhatsAppAuthorization.objects.filter(pk=authorization_id, owner_business=business).first()
        if found is None:
            raise _fail('authorization_not_found', 'Autorización inexistente para este cliente.')
        locked = wa._locked_authorization(found.pk)
        if locked.status == WhatsAppAuthorization.Status.REVOKED:
            outcome = OUTCOME_ALREADY_REVOKED
        else:
            locked = wa.revoke_whatsapp_authorization(authorization_id=locked.pk, actor=actor, reason=reason)
            outcome = OUTCOME_REVOKED
        channels = tuple(
            AgentChannel.objects.filter(whatsapp_authorization=locked, business=business).order_by('created_at', 'id')
        )
    return WhatsAppRestriction(outcome=outcome, authorization=locked, channels=channels)


def deactivate_whatsapp_channel(*, business: Business, channel_id, actor, reason: str) -> WhatsAppRestriction:
    """Desactiva un canal del comercio. No revoca su autorización (puede ser compartida)."""
    wl._require_superadmin(actor)
    reason = wl._clean_reason(reason)
    with transaction.atomic():
        _lock_business(business)
        channel = (
            AgentChannel.objects.select_for_update(of=('self',)).select_related('whatsapp_authorization')
            .filter(pk=channel_id, business=business).first()
        )
        if channel is None:
            raise _fail('channel_not_found', 'Canal inexistente para este cliente.')
        if not channel.is_active:
            return WhatsAppRestriction(
                outcome=OUTCOME_ALREADY_INACTIVE, authorization=channel.whatsapp_authorization, channels=(channel,),
            )
        channel.is_active = False
        channel.deactivated_at = timezone.now()
        channel.save(update_fields=['is_active', 'deactivated_at'])
        others = (
            AgentChannel.objects.filter(whatsapp_authorization_id=channel.whatsapp_authorization_id, is_active=True)
            .exclude(pk=channel.pk).count() if channel.whatsapp_authorization_id else 0
        )
        record_platform_action(
            action='WHATSAPP_CHANNEL_DEACTIVATED', actor=actor, business=business,
            entity_type='agent_channel', entity_id=str(channel.pk),
            details={
                'reason': reason, 'phone_number_id': channel.phone_number_id, 'waba_id': channel.waba_id or None,
                'authorization_id': str(channel.whatsapp_authorization_id) if channel.whatsapp_authorization_id else None,
                'authorization_revoked': False, 'other_active_channels_on_authorization': others,
                'meta_webhook_unsubscribed': False, 'deactivated_at': channel.deactivated_at.isoformat(),
            },
        )
    return WhatsAppRestriction(outcome=OUTCOME_DEACTIVATED, authorization=channel.whatsapp_authorization, channels=(channel,))
