"""Alcance de una instancia del agente: compartida o dedicada a un negocio.

Una instancia **compartida** (`dedicated_business` vacío) opera canales de
cualquier negocio, como hasta ahora. Una **dedicada** solo opera canales de su
negocio: es el aislamiento para despliegues con credenciales propias del
cliente (por ejemplo su proyecto de OpenAI), donde un nombre distinto no
alcanza.

Dónde se hace cumplir:
- Al crear canales (vinculación asistida/Embedded Signup y `provision_agent`):
  `lock_instance_for_channel` bloquea la instancia y `require_instance_serves`
  rechaza otro negocio.
- Al cambiar el alcance: `set_instance_scope`, con el mismo lock, rechaza el
  cambio si quedaría algún canal (activo o histórico) de otro negocio.
- En cada uso por parte del agente (credencial de WhatsApp, configuración,
  lead sync, contexto de turnos, autorización y telemetría de IA): una
  inconsistencia (canal de otro negocio en una dedicada) se niega como canal
  no autorizado y se registra.
- `AgentChannel.save()` lo verifica como red de seguridad.

El lock es FOR NO KEY UPDATE sobre la fila de la instancia: serializa altas de
canales y cambios de alcance de esa instancia sin bloquear las FK que la
referencian (credenciales, leads).
"""
from __future__ import annotations

import logging

from django.db import transaction

from ..models import AgentChannel, AgentInstance

logger = logging.getLogger('apps.leads.receiver')


class AgentInstanceScopeError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


BUSINESS_MISMATCH = 'agent_instance_business_mismatch'
SCOPE_CONFLICT = 'agent_instance_scope_conflict'


def lock_instance_for_channel(instance_id) -> AgentInstance:
    """Relee y bloquea la instancia dentro de la transacción del llamador."""
    return AgentInstance.objects.select_for_update(no_key=True).get(pk=instance_id)


def require_instance_serves(instance: AgentInstance, business_id) -> None:
    if not instance.serves_business(business_id):
        raise AgentInstanceScopeError(
            BUSINESS_MISMATCH, 'La instancia del agente está dedicada a otro negocio.',
        )


def channel_scope_consistent(instance: AgentInstance, channel: AgentChannel, *, operation: str) -> bool:
    """Para las resoluciones del agente: False (y log) si el canal no corresponde."""
    if instance.serves_business(channel.business_id):
        return True
    # Nunca debería ocurrir (altas y cambios de alcance lo impiden): se niega.
    logger.error(
        'agent_instance_scope_inconsistent operation=%s instance=%s channel=%s',
        operation, instance.external_id, channel.pk,
    )
    return False


def set_instance_scope(*, instance_id, business) -> tuple[AgentInstance, bool]:
    """Dedica la instancia a `business` (o la vuelve compartida con None).

    Devuelve (instancia, cambió). Rechaza la dedicación si la instancia tiene
    canales, activos o desactivados, de otro negocio: el historial también
    debe pertenecer al negocio dedicado (la telemetría y los leads se
    resuelven sobre canales desactivados). Para otro negocio, crear otra
    instancia.
    """
    with transaction.atomic():
        instance = lock_instance_for_channel(instance_id)
        target = getattr(business, 'pk', None)
        if instance.dedicated_business_id == target:
            return instance, False
        if target is not None and AgentChannel.objects.filter(agent_instance=instance).exclude(
            business_id=target,
        ).exists():
            raise AgentInstanceScopeError(
                SCOPE_CONFLICT,
                'La instancia tiene canales de otro negocio: no puede dedicarse a este.',
            )
        instance.dedicated_business_id = target
        instance.save(update_fields=['dedicated_business'])
        return instance, True


INSTANCE_INCONSISTENT = 'agent_instance_scope_inconsistent'


def suspend_instance(*, instance_id) -> tuple[AgentInstance, int]:
    """Deja la instancia inoperable de forma que también lo respete una imagen
    que no conozca `dedicated_business`: `is_enabled=False` y TODAS sus
    credenciales HMAC revocadas (la revocación es definitiva). Es el paso
    previo obligatorio a volver a una imagen sin aislamiento.

    Devuelve (instancia, credenciales revocadas ahora). Idempotente.
    """
    from django.utils import timezone

    from ..models import AgentCredential

    with transaction.atomic():
        instance = lock_instance_for_channel(instance_id)
        now = timezone.now()
        if instance.is_enabled:
            instance.is_enabled = False
            instance.disabled_at = now
            instance.save(update_fields=['is_enabled', 'disabled_at'])
        revoked = AgentCredential.objects.filter(agent_instance=instance).exclude(
            status=AgentCredential.Status.REVOKED,
        ).update(status=AgentCredential.Status.REVOKED, revoked_at=now)
        logger.warning(
            'agent_instance_suspended instance=%s dedicated_business=%s revoked_credentials=%s',
            instance.external_id, instance.dedicated_business_id, revoked,
        )
        return instance, revoked


def resume_instance(*, instance_id) -> AgentInstance:
    """Rehabilita una instancia suspendida. Solo existe en versiones que
    aplican el aislamiento: correrlo es la prueba de que la imagen lo respeta.

    Rechaza si quedó algún canal (activo o histórico) de otro negocio en una
    dedicada. No reactiva credenciales: las revocadas siguen revocadas y el
    agente necesita una credencial nueva (`--key-id … --secret-stdin`).
    """
    with transaction.atomic():
        instance = lock_instance_for_channel(instance_id)
        if instance.is_dedicated and AgentChannel.objects.filter(agent_instance=instance).exclude(
            business_id=instance.dedicated_business_id,
        ).exists():
            raise AgentInstanceScopeError(
                INSTANCE_INCONSISTENT,
                'La instancia dedicada tiene canales de otro negocio: no se rehabilita.',
            )
        if not instance.is_enabled:
            instance.is_enabled = True
            instance.disabled_at = None
            instance.save(update_fields=['is_enabled', 'disabled_at'])
        return instance


CHANNEL_ACTIVE = 'agent_channel_still_active'
SAME_INSTANCE = 'agent_channel_same_instance'
YCLOUD_CHANNEL_IMMUTABLE = 'ycloud_channel_immutable'
CHANNEL_REASSIGNED_ACTION = 'AGENT_CHANNEL_INSTANCE_REASSIGNED'


def reassign_channel(*, channel_id, target_instance_id, actor, reason: str) -> AgentChannel:
    """Corrige la asociación de un canal ajeno conservando su historia.

    Es la forma admitida de destrabar una instancia dedicada con un canal de
    otro negocio (activo o histórico): el canal, ya DESACTIVADO, pasa a una
    instancia que sirva a su propio negocio (compartida o dedicada a él). No
    se borra nada: el canal conserva id, número, leads y evidencia; las
    ejecuciones y la telemetría de IA guardan la instancia que las procesó.
    Queda un registro de auditoría obligatorio (misma transacción).

    Nunca vuelve compartida a la instancia de origen.
    """
    from apps.accounts.platform_audit import record_platform_action

    from .whatsapp_authorizations import _require_admin

    _require_admin(actor)
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('reason es obligatorio.')
    with transaction.atomic():
        channel = AgentChannel.objects.select_for_update().select_related('business').get(pk=channel_id)
        if channel.agent_instance_id == target_instance_id:
            raise AgentInstanceScopeError(SAME_INSTANCE, 'El canal ya está en esa instancia.')
        # Orden fijo de locks (por pk) para no bloquearse con otra reasignación.
        locked = {
            i.pk: i for i in AgentInstance.objects.select_for_update(no_key=True)
            .filter(pk__in=[channel.agent_instance_id, target_instance_id]).order_by('pk')
        }
        source, target = locked[channel.agent_instance_id], locked[target_instance_id]
        if channel.provider == AgentChannel.Provider.YCLOUD:
            # YC-1: la conexión YCloud queda atada a su instancia (trigger
            # `leads_agentchannel_ycloud_guard`); reconectar = canal nuevo.
            raise AgentInstanceScopeError(
                YCLOUD_CHANNEL_IMMUTABLE, 'Un canal YCloud no se reasigna: vincular una conexión nueva.',
            )
        if channel.is_active:
            raise AgentInstanceScopeError(
                CHANNEL_ACTIVE, 'Desactivar el canal antes de reasignarlo (no se mueve tráfico vivo).',
            )
        require_instance_serves(target, channel.business_id)
        record_platform_action(
            action=CHANNEL_REASSIGNED_ACTION, actor=actor, business=channel.business,
            entity_type='agent_channel', entity_id=str(channel.pk),
            details={
                'reason': reason,
                'phone_number_id': channel.phone_number_id,
                'from_instance': source.external_id,
                'from_dedicated_business_id': source.dedicated_business_id,
                'to_instance': target.external_id,
                'to_dedicated_business_id': target.dedicated_business_id,
                'deactivated_at': channel.deactivated_at.isoformat() if channel.deactivated_at else None,
            },
        )
        channel.agent_instance = target
        channel.save(update_fields=['agent_instance'])
        logger.warning(
            'agent_channel_reassigned channel=%s business=%s from=%s to=%s',
            channel.pk, channel.business_id, source.external_id, target.external_id,
        )
        return channel
