"""Eventos `account_update` de WhatsApp reenviados por el agente — PROD-14 PR 3.

Meta envía los webhooks de la WABA a la app (al agente recepcionista, que
valida `X-Hub-Signature-256`). El agente reenvía a Mi Rubro, por la API
máquina-a-máquina con HMAC, solo los cambios `account_update`, reducidos a:

    {"contract_version": 1, "events": [
        {"event": "PARTNER_REMOVED", "waba_id": "123", "partner_app_id": "456" | null}
    ]}

Eventos verificados en la referencia de `account_update` (2026-12-21) que
quitan el acceso de Mi Rubro a una WABA:
- `PARTNER_REMOVED`: la WABA dejó de compartirse con el partner;
- `PARTNER_APP_UNINSTALLED`: el comercio desautorizó o desinstaló la app
  (solo si `partner_app_id` es nuestra app);
- `ACCOUNT_DELETED`: se eliminó la cuenta.
`waba_id` sale de `value.waba_info.waba_id`, no de `entry.id` (la doc muestra
`entry.id` distinto de la WABA en algunos ejemplos).

Efecto, idempotente: la autorización PROPIA del comercio de cada canal activo
de esa WABA, atendido por la instancia autenticada, pasa a `invalid` (el estado
existente de "rechazada por Meta"). Con eso el agente deja de recibir la
credencial (`whatsapp_authorization_invalid`) y el panel muestra «Autorización
revocada». No se desactiva el canal ni se borra nada: el comercio desconecta o
reconecta. Las autorizaciones de plataforma (vía asistida, WABA compartida) no
se tocan: solo se audita, para que actúe el equipo. Nada se reactiva solo
(`PARTNER_ADDED`, `PARTNER_APP_INSTALLED`, `ACCOUNT_RECONNECTED`): reconectar
pasa por Embedded Signup. Los demás eventos se ignoran.
"""
from __future__ import annotations

import logging
import re

from django.conf import settings
from django.db import transaction

from apps.accounts.models import AccessAuditLog

from .. import errors
from ..models import WABA_ID_REGEX, AgentChannel, AgentInstance, WhatsAppAuthorization, lock_waba

logger = logging.getLogger('apps.leads.whatsapp_account_events')

CONTRACT_VERSION = 1
MAX_EVENTS = 50
REVOKING_EVENTS = frozenset({'PARTNER_REMOVED', 'PARTNER_APP_UNINSTALLED', 'ACCOUNT_DELETED'})
_EVENT_RE = re.compile(r'^[A-Z_]{1,64}$')
_WABA_RE = re.compile(WABA_ID_REGEX)
_APP_RE = re.compile(r'^[0-9]{1,32}$')


def _parse(payload) -> list[dict]:
    if not isinstance(payload, dict) or payload.get('contract_version') != CONTRACT_VERSION:
        raise errors.invalid_request('contract_version no soportada.')
    if set(payload) - {'contract_version', 'events'}:
        raise errors.invalid_request('Campo no admitido.')
    events = payload.get('events')
    if not isinstance(events, list) or not (1 <= len(events) <= MAX_EVENTS):
        raise errors.invalid_request(f'events: entre 1 y {MAX_EVENTS}.')
    parsed = []
    for item in events:
        if not isinstance(item, dict) or set(item) - {'event', 'waba_id', 'partner_app_id'}:
            raise errors.invalid_request('Evento inválido.')
        event, waba_id, app_id = item.get('event'), item.get('waba_id'), item.get('partner_app_id')
        if not isinstance(event, str) or not _EVENT_RE.fullmatch(event):
            raise errors.invalid_request('event inválido.')
        if not isinstance(waba_id, str) or not _WABA_RE.fullmatch(waba_id):
            raise errors.invalid_request('waba_id inválido.')
        if app_id is not None and (not isinstance(app_id, str) or not _APP_RE.fullmatch(app_id)):
            raise errors.invalid_request('partner_app_id inválido.')
        parsed.append({'event': event, 'waba_id': waba_id, 'partner_app_id': app_id})
    return parsed


def _applies(item: dict) -> bool:
    if item['event'] not in REVOKING_EVENTS:
        return False
    if item['event'] == 'PARTNER_APP_UNINSTALLED':
        own_app = getattr(settings, 'WHATSAPP_APP_ID', '')
        return bool(own_app) and item['partner_app_id'] == own_app
    return True


def _audit(business_id, *, channel: AgentChannel, event: str, effect: str, authorization_id) -> None:
    AccessAuditLog.objects.create(
        action='WHATSAPP_ACCOUNT_UPDATE_RECEIVED', actor=None, actor_type=AccessAuditLog.ActorType.SYSTEM,
        business_id=business_id, entity_type='agent_channel', entity_id=str(channel.pk),
        details={
            'source': 'meta_account_update', 'event': event, 'local_effect': effect,
            'waba_id': channel.waba_id, 'phone_number_id': channel.phone_number_id,
            'authorization_id': str(authorization_id) if authorization_id else None,
        },
    )


def _apply(agent_instance: AgentInstance, item: dict) -> int:
    """Invalida las autorizaciones propias alcanzadas. Devuelve cuántas cambió."""
    changed = 0
    with transaction.atomic():
        lock_waba(item['waba_id'])
        channels = list(
            AgentChannel.objects.filter(waba_id=item['waba_id'], is_active=True, agent_instance=agent_instance)
            .order_by('created_at', 'id')
        )
        seen = set()
        for channel in channels:
            authorization_id = channel.whatsapp_authorization_id
            if authorization_id is None or authorization_id in seen:
                continue
            seen.add(authorization_id)
            authorization = WhatsAppAuthorization.objects.select_for_update().get(pk=authorization_id)
            if authorization.is_platform:
                effect = 'platform_authorization_untouched'
            elif authorization.owner_business_id != channel.business_id:
                effect = 'owner_mismatch_untouched'
            elif authorization.status != WhatsAppAuthorization.Status.ACTIVE:
                effect = f'already_{authorization.status}'
            else:
                authorization.status = WhatsAppAuthorization.Status.INVALID
                authorization.save(update_fields=['status', 'updated_at'])
                effect = 'authorization_invalid'
                changed += 1
            _audit(channel.business_id, channel=channel, event=item['event'], effect=effect,
                   authorization_id=authorization_id)
    return changed


def receive_account_updates(agent_instance: AgentInstance, payload) -> dict:
    events = _parse(payload)
    applied = ignored = invalidated = 0
    for item in events:
        if not _applies(item):
            ignored += 1
            continue
        applied += 1
        invalidated += _apply(agent_instance, item)
    logger.info(
        'whatsapp_account_events agent=%s applied=%s ignored=%s invalidated=%s',
        agent_instance.external_id, applied, ignored, invalidated,
    )
    return {'ok': True, 'contract_version': CONTRACT_VERSION, 'applied': applied, 'ignored': ignored,
            'authorizations_invalidated': invalidated}
