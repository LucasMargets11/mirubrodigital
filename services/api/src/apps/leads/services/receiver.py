"""Receiver service de `lead.sync` (AGENT 02B, Contract V1).

Recibe un payload ya autenticado (HMAC) y validado (serializer) y aplica:

1. Tenant: `AgentChannel` activo por `phone_number_id` (YC-1: único entre proveedores) →
   misma `AgentInstance` → Business habilitado → `business_id` coincidente.
2. Idempotencia por `(agent_instance, external_lead_id)` con
   `select_for_update`: created / applied / duplicate / stale /
   version_conflict. Carrera de creación resuelta por la constraint única.
3. Solo escribe campos agent-owned de `LeadAgentState`. Del `Lead` CRM solo
   crea la fila con defaults y, ante un pedido de atención, escribe
   `needs_attention_at` (vacío → ahora; ya reconocido por un humano y Lead
   abierto → ahora, vuelve a quedar pendiente). Nunca `acknowledged_*`.
4. Notificación `agent_lead_handoff` post-commit, sin PII, una por ciclo de
   atención (LEADS 04B.3: el ciclo es `needs_attention_at`, que solo avanza
   con un pedido nuevo posterior a un reconocimiento) y solo mientras está
   pendiente; duplicate/stale la re-aseguran (repara un fallo post-commit).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.notifications.business_notifications import create_business_notification, on_commit_safely
from apps.notifications.models import BusinessNotification

from .. import errors
from ..contract import ALLOWED_BUSINESS_STATUSES, compute_payload_hash, format_utc, sort_handoff_reasons
from ..models import (
    AgentChannel, AgentInstance, AppointmentProposal, Lead, LeadAgentMessage, LeadAgentState,
)
from .agent_instance_scope import channel_scope_consistent
from .notifications import lead_detail_action_url

logger = logging.getLogger('apps.leads.receiver')

RESULT_CREATED = 'created'
RESULT_APPLIED = 'applied'
RESULT_DUPLICATE = 'duplicate'
RESULT_STALE = 'stale'

HANDOFF_NOTIFICATION_TITLE = 'Nueva consulta para recepción'
HANDOFF_NOTIFICATION_MESSAGE = 'Una consulta necesita revisión de recepción.'

# Campos que el sync escribe en una versión nueva (todo lo demás es identidad
# inmutable o CRM).
AGENT_OWNED_FIELDS = (
    'patient_name', 'whatsapp_profile_name', 'reason', 'preferred_time', 'urgency',
    'agent_status', 'handoff_requested', 'handoff_requested_at', 'handoff_reasons',
    'summary', 'closed_at', 'close_reason', 'last_message_at', 'handoff_paused_at',
)
SYNC_METADATA_FIELDS = ('applied_version', 'payload_hash', 'last_event_id', 'last_synced_at')


@dataclass(frozen=True)
class ReceiverResult:
    result: str
    lead: Lead
    received_version: int
    applied_version: int
    business_id: int

    @property
    def status_code(self) -> int:
        return 201 if self.result == RESULT_CREATED else 200


def resolve_channel_by_phone(agent_instance: AgentInstance, phone_number_id: str) -> AgentChannel:
    """Canal activo de esta instancia para el número; su Business es el tenant.

    Para llamadores que todavía no conocen el negocio (PROD-04C). Mismos
    errores que `resolve_channel`: `channel_disabled`, `business_inactive`.
    """
    # YC-1: cualquier proveedor. El phone_number_id activo es único entre
    # proveedores (índice `agent_channel_active_pnid_any_provider_unique`).
    channel = (
        AgentChannel.objects.select_related('business')
        .filter(phone_number_id=phone_number_id, is_active=True)
        .first()
    )
    if channel is None or channel.agent_instance_id != agent_instance.id:
        raise errors.channel_disabled()
    # Instancia dedicada: un canal de otro negocio es una inconsistencia y se niega.
    if not channel_scope_consistent(agent_instance, channel, operation='resolve_channel'):
        raise errors.channel_disabled()
    if channel.business.status not in ALLOWED_BUSINESS_STATUSES:
        raise errors.business_inactive()
    return channel


def resolve_channel(agent_instance: AgentInstance, data: dict) -> AgentChannel:
    """Tenant derivado del canal activo, nunca de headers/cookies/membership."""
    channel = resolve_channel_by_phone(agent_instance, data['phone_number_id'])
    if data['business_id'] != channel.business_id:
        raise errors.business_mismatch()
    return channel


def _agent_fields(data: dict) -> dict:
    handoff = data['handoff']
    return {
        'patient_name': data['patient_name'],
        'whatsapp_profile_name': data['whatsapp_profile_name'],
        'reason': data['reason'],
        'preferred_time': data['preferred_time'],
        'urgency': data['urgency'],
        'agent_status': data['agent_status'],
        'handoff_requested': handoff['requested'],
        'handoff_requested_at': handoff['requested_at'],
        'handoff_reasons': [
            {'code': reason['code'], 'first_at': format_utc(reason['first_at']), 'last_at': format_utc(reason['last_at'])}
            for reason in sort_handoff_reasons(handoff['reasons'])
        ],
        'summary': data['summary'],
        'closed_at': data['closed_at'],
        'close_reason': data['close_reason'],
        'last_message_at': data['last_message_at'],
        # Aditivo: ausente = el agente todavía no derivó este lead (o es un
        # agente viejo). Se guarda tal cual lo informa la revisión aplicada.
        'handoff_paused_at': data.get('handoff_paused_at'),
    }


def _identity_matches(state: LeadAgentState, channel: AgentChannel, data: dict) -> bool:
    """Campos inmutables por Lead (business se chequea aparte → 409 business_mismatch)."""
    return (
        state.channel.provider == channel.provider
        and state.channel.phone_number_id == data['phone_number_id']
        and state.external_conversation_id == data['external_conversation_id']
        and state.external_lead_id == data['external_lead_id']
        and state.previous_external_lead_id == data['previous_external_lead_id']
        and state.phone_e164 == data['phone_e164']
        and state.opened_at == data['opened_at']
    )


def _locked_state(agent_instance: AgentInstance, external_lead_id) -> LeadAgentState | None:
    return (
        LeadAgentState.objects.select_for_update(of=('self',))
        .select_related('lead', 'channel')
        .filter(agent_instance=agent_instance, external_lead_id=external_lead_id)
        .first()
    )


def handoff_dedupe_key(lead: Lead) -> str:
    """Una notificación por ciclo de atención: `needs_attention_at` lo identifica
    (se conserva mientras el pedido sigue pendiente y avanza solo con un pedido
    nuevo tras un reconocimiento)."""
    return f'agent_lead_handoff:{lead.pk}:{format_utc(lead.needs_attention_at)}'


def ensure_agent_lead_handoff_notification(lead_id) -> BusinessNotification | None:
    """Garantiza (idempotente) la notificación del ciclo de atención actual.

    Solo si el estado ya aplicado lo amerita: `handoff_requested=True` y pedido
    pendiente (`Lead.attention_pending`: informado, sin reconocer y Lead no
    cerrado). get-or-create por `handoff_dedupe_key` → una sola por ciclo, sin
    importar cuántas veces se llame (transición, motivo nuevo mientras sigue
    pendiente, retry duplicate/stale). Sin PII.
    """
    state = (
        LeadAgentState.objects.select_related('lead', 'agent_instance')
        .filter(lead_id=lead_id).first()
    )
    if state is None or not state.handoff_requested or not state.lead.attention_pending:
        return None
    severity = BusinessNotification.Severity.CRITICAL if state.urgency else BusinessNotification.Severity.INFO
    notification, _ = create_business_notification(
        business_id=state.lead.business_id,
        kind=BusinessNotification.Kind.AGENT_LEAD_HANDOFF,
        dedupe_key=handoff_dedupe_key(state.lead),
        title=HANDOFF_NOTIFICATION_TITLE,
        message=HANDOFF_NOTIFICATION_MESSAGE,
        severity=severity,
        # Deep link a la bandeja operativa (LEADS SLICE 2). Leerla no reconoce
        # la atención, no toma la conversación ni asigna el Lead.
        action_url=lead_detail_action_url(lead_id),
        related_object_type='lead',
        related_object_id=str(lead_id),
        metadata={
            'source': 'agent_sync',
            'agent_instance': state.agent_instance.external_id,
            'attention_at': format_utc(state.lead.needs_attention_at),
        },
    )
    return notification


def _schedule_handoff_notification(lead: Lead) -> None:
    """Post-commit: un fallo se loguea (on_commit_safely) y nunca afecta al sync;
    el próximo duplicate/stale del mismo Lead la repara."""
    lead_id = lead.pk
    on_commit_safely(
        lambda: ensure_agent_lead_handoff_notification(lead_id),
        description=f'agent_lead_handoff lead={lead_id}',
    )


def _recover_handoff_notification(state: LeadAgentState) -> None:
    """duplicate/stale no cambian nada, pero reparan un aviso perdido (fallo
    post-commit) del ciclo actual; `ensure` ignora uno reconocido o cerrado."""
    if state.handoff_requested and state.lead.needs_attention_at is not None:
        _schedule_handoff_notification(state.lead)


def _sync_messages(lead: Lead, messages: list[dict]) -> None:
    """Upsert por `(lead, external_message_id)` (LEADS 05C): un reintento o
    reenvío de la misma revisión nunca duplica, solo refresca campos mutables
    (p. ej. `status` de un mensaje saliente que progresa sent -> delivered).
    """
    if not messages:
        return
    rows = [
        LeadAgentMessage(
            lead=lead,
            external_message_id=m['external_message_id'],
            role=m['role'],
            sender=m['sender'],
            text=m['text'],
            sent_at=m['sent_at'],
            status=m['status'],
        )
        for m in messages
    ]
    LeadAgentMessage.objects.bulk_create(
        rows,
        update_conflicts=True,
        unique_fields=['lead', 'external_message_id'],
        update_fields=['role', 'sender', 'text', 'sent_at', 'status'],
    )


def _record_proposal_confirmation(lead: Lead, data: dict, now) -> None:
    """Marca una intención afirmativa sin convertir la propuesta en turno."""
    signal = data.get('proposal_confirmation')
    if signal is None:
        return

    from apps.appointments.services.agenda_access import has_agenda_access

    if not has_agenda_access(lead.business):
        # PROD-02D: sin Turnos operativo una confirmación del agente nunca
        # toca la agenda; el resto del sync (mensajes, handoff) sigue igual.
        logger.info(
            'proposal_confirmation_ignored lead=%s proposal=%s reason=agenda_unavailable',
            lead.pk, signal['proposal_id'],
        )
        return

    lead = Lead.objects.select_for_update().get(pk=lead.pk)
    proposal = (
        AppointmentProposal.objects.select_for_update(of=('self',))
        .select_related('staff_message')
        .filter(
            pk=signal['proposal_id'],
            business_id=lead.business_id,
            lead=lead,
        )
        .first()
    )

    def ignore(reason: str) -> None:
        logger.info(
            'proposal_confirmation_ignored lead=%s proposal=%s reason=%s',
            lead.pk, signal['proposal_id'], reason,
        )

    if proposal is None:
        ignore('proposal_not_found')
        return
    if (
        proposal.status != AppointmentProposal.Status.QUEUED
        or proposal.expires_at is None or proposal.expires_at <= now
        or proposal.appointment_id is not None
        or lead.status == Lead.Status.CLOSED or lead.appointment_id is not None
    ):
        ignore('proposal_not_confirmable')
        return

    message = LeadAgentMessage.objects.filter(
        lead=lead, external_message_id=signal['message_id'],
        sender=LeadAgentMessage.Sender.PATIENT, role=LeadAgentMessage.Role.USER,
    ).first()
    if message is None:
        ignore('patient_message_not_found')
        return
    staff_message = proposal.staff_message
    sent_at = None
    if staff_message is not None and staff_message.lead_id == lead.pk:
        if staff_message.message_id:
            sent_at = LeadAgentMessage.objects.filter(
                lead=lead, external_message_id=staff_message.message_id,
                sender=LeadAgentMessage.Sender.STAFF, role=LeadAgentMessage.Role.ASSISTANT,
            ).values_list('sent_at', flat=True).first()
        if sent_at is None:
            sent_at = staff_message.delivered_at
    if sent_at is None or message.sent_at <= sent_at or message.sent_at > proposal.expires_at:
        ignore('message_outside_proposal_window')
        return

    if proposal.confirmation_message_id == signal['message_id']:
        return

    proposal.confirmation_requested_at = now
    proposal.confirmation_message_id = signal['message_id']
    proposal.save(update_fields=['confirmation_requested_at', 'confirmation_message_id', 'updated_at'])
    logger.info('proposal_confirmation_received proposal=%s lead=%s', proposal.pk, lead.pk)


def _reason_signals(reasons: list[dict]) -> dict[str, str]:
    # `last_at` se guarda con `format_utc` (ancho fijo, UTC) → comparable como texto.
    return {reason['code']: reason['last_at'] for reason in reasons}


def _is_new_attention_request(was_requested: bool, old_reasons: list[dict], state: LeadAgentState) -> bool:
    """¿Esta versión trae un pedido de atención nuevo?

    `handoff.requested` es sticky en el contrato (nunca vuelve a false), así
    que además de la transición false → true cuenta como pedido nuevo un motivo
    nuevo o un `last_at` que avanza (el agente repitió el motivo).
    """
    if not state.handoff_requested:
        return False
    if not was_requested:
        return True
    old = _reason_signals(old_reasons)
    return any(
        code not in old or last_at > old[code]
        for code, last_at in _reason_signals(state.handoff_reasons).items()
    )


def _request_attention(lead: Lead) -> None:
    """Registra un pedido de atención en el Lead CRM (solo `needs_attention_at`).

    - Sin pedido previo → se setea.
    - Pendiente (sin reconocer) → se conserva: sigue pendiente desde el primero.
    - Reconocido y Lead abierto → avanza a ahora y vuelve a quedar pendiente;
      `acknowledged_*` quedan como historia del reconocimiento anterior.
    - Cerrado (y ya informado) → no cambia: un pedido no reabre el Lead.

    Lock de la fila del Lead (orden: LeadAgentState → Lead; la acción humana
    solo bloquea el Lead) y timestamp tomado DESPUÉS del lock, así queda
    estrictamente posterior a un reconocimiento concurrente ya commiteado.
    """
    current = Lead.objects.select_for_update(of=('self',)).only(
        'id', 'status', 'needs_attention_at', 'acknowledged_at',
    ).get(pk=lead.pk)
    if current.needs_attention_at is not None and (
        current.status == Lead.Status.CLOSED or not current.attention_acknowledged
    ):
        return
    stamp = timezone.now()
    # update() acotado: no pisa campos CRM editados por humanos.
    Lead.objects.filter(pk=lead.pk).update(needs_attention_at=stamp, updated_at=stamp)


def _create(agent_instance: AgentInstance, channel: AgentChannel, data: dict, payload_hash: str, now) -> LeadAgentState | None:
    """Crea Lead + LeadAgentState en un savepoint. None si perdió la carrera."""
    fields = _agent_fields(data)
    try:
        with transaction.atomic():
            lead = Lead.objects.create(
                business=channel.business,
                source=Lead.Source.WHATSAPP_AGENT,
                status=Lead.Status.NEW,
                needs_attention_at=now if fields['handoff_requested'] else None,
            )
            state = LeadAgentState.objects.create(
                lead=lead,
                agent_instance=agent_instance,
                channel=channel,
                external_lead_id=data['external_lead_id'],
                external_conversation_id=data['external_conversation_id'],
                previous_external_lead_id=data['previous_external_lead_id'],
                phone_e164=data['phone_e164'],
                opened_at=data['opened_at'],
                applied_version=data['version'],
                payload_hash=payload_hash,
                last_event_id=data['event_id'],
                last_synced_at=now,
                **fields,
            )
            _sync_messages(lead, data['messages'])
            return state
    except IntegrityError:
        # Otra request creó el mismo (agent_instance, external_lead_id).
        return None


def _apply_erasure_tombstones(channel: AgentChannel, data: dict) -> None:
    """PROD-14 PR 4.2: lo eliminado por una solicitud de privacidad no se
    recrea. Rechaza (409 `contact_erased`) un lead eliminado o un episodio del
    mismo contacto abierto antes del corte; en un episodio nuevo descarta los
    mensajes anteriores al corte. Lo posterior se acepta (datos nuevos)."""
    from apps.leads.models import PrivacyErasureTombstone
    from apps.leads.services.privacy_requests import subject_digest, tombstone_lock

    tombstone_lock(channel.business_id, shared=True)
    tombstones = list(PrivacyErasureTombstone.objects.filter(business_id=channel.business_id))
    if not tombstones:
        return
    digest = subject_digest(channel.business_id, data['phone_e164'])
    external = str(data['external_lead_id'])
    cutoff = None
    for tomb in tombstones:
        if tomb.scope == PrivacyErasureTombstone.Scope.CONTACT and tomb.subject_digest != digest:
            continue
        if external in (tomb.erased_external_lead_ids or []) or data['opened_at'] <= tomb.cutoff_at:
            raise errors.contact_erased()
        cutoff = tomb.cutoff_at if cutoff is None else max(cutoff, tomb.cutoff_at)
    if cutoff is not None:
        data['messages'] = [m for m in data['messages'] if m['sent_at'] > cutoff]


def receive_lead_sync(*, agent_instance: AgentInstance, data: dict) -> ReceiverResult:
    """`data` = `validated_data` de `LeadSyncSerializer` (identidad path/body ya verificada)."""
    if data['agent_instance_id'] != agent_instance.external_id:
        raise errors.AgentAuthenticationFailed('agent_instance_mismatch')

    channel = resolve_channel(agent_instance, data)
    version = data['version']
    now = timezone.now()

    with transaction.atomic():
        # PROD-14 PR 4.2: las marcas se leen DENTRO de la transacción, con el
        # candado compartido del comercio (ver `privacy_requests.tombstone_lock`):
        # una marca que se está escribiendo espera a este evento o lo rechaza.
        _apply_erasure_tombstones(channel, data)
        payload_hash = compute_payload_hash(data)
        state = _locked_state(agent_instance, data['external_lead_id'])
        if state is None:
            created = _create(agent_instance, channel, data, payload_hash, now)
            if created is not None:
                _record_proposal_confirmation(created.lead, data, now)
                if created.handoff_requested:
                    _schedule_handoff_notification(created.lead)
                return ReceiverResult(RESULT_CREATED, created.lead, version, created.applied_version, channel.business_id)
            state = _locked_state(agent_instance, data['external_lead_id'])
            if state is None:  # pragma: no cover - IntegrityError ajeno a la identidad
                raise errors.internal_error()

        lead = state.lead
        if lead.business_id != channel.business_id:
            raise errors.business_mismatch()
        if not _identity_matches(state, channel, data):
            raise errors.version_conflict()

        if version < state.applied_version:
            _recover_handoff_notification(state)
            return ReceiverResult(RESULT_STALE, lead, version, state.applied_version, channel.business_id)
        if version == state.applied_version:
            if payload_hash == state.payload_hash:
                _recover_handoff_notification(state)
                return ReceiverResult(RESULT_DUPLICATE, lead, version, state.applied_version, channel.business_id)
            raise errors.version_conflict()

        was_requested = state.handoff_requested
        old_reasons = list(state.handoff_reasons or [])
        for field, value in _agent_fields(data).items():
            setattr(state, field, value)
        state.applied_version = version
        state.payload_hash = payload_hash
        state.last_event_id = data['event_id']
        state.last_synced_at = now
        state.save(update_fields=[*AGENT_OWNED_FIELDS, *SYNC_METADATA_FIELDS])
        _sync_messages(lead, data['messages'])
        _record_proposal_confirmation(lead, data, now)

        if _is_new_attention_request(was_requested, old_reasons, state):
            _request_attention(lead)
            # Ciclo nuevo → aviso nuevo; pedido aún pendiente → misma clave (sin
            # spam); Lead cerrado o ya reconocido → `ensure` no crea nada.
            _schedule_handoff_notification(lead)

        return ReceiverResult(RESULT_APPLIED, lead, version, state.applied_version, channel.business_id)
