"""YC-1: conexiones YCloud (WhatsApp en coexistencia) — único camino de escritura.

Reglas (ver YCLOUD_YC1_MIRUBRO_BACKEND.md):

- Vinculación SOLO administrativa (superadmin), con `WHATSAPP_YCLOUD_ENABLED`,
  la autorización escrita del comercio y la revisión del tratamiento de datos
  registradas ANTES de vincular el número real, la atención automática
  pausada y una identidad verificable del número:
    * `phone_number_id` REAL de Meta, WABA y número visible (nunca inventados);
    * ningún canal activo con ese `phone_number_id` (cualquier proveedor) ni
      con el mismo número visible (54/549 unificados);
    * ningún canal activo «no identificable» (sin número visible) en todo el
      sistema: no se puede demostrar que no sea el mismo número;
    * WABA dedicada: ningún otro canal activo sobre ella ni altas de Embedded
      Signup en curso sobre la WABA o el número (cualquier comercio);
    * sin historia del número en otro comercio.
  La garantía final es PostgreSQL (índices únicos y triggers de 0024); el
  servicio da errores claros y toma los mismos locks.
- Conexión 1:1 con su canal, comercio e instancia, inmutables. Rotar API key o
  secreto sube `credential_generation`: cambia `connection_ref` (los mensajes
  humanos pendientes de la generación anterior se rechazan con
  `connection_changed`) e invalida la aprobación de respuestas automáticas.
- Revocar: conexión `revoked` (terminal) + canal desactivado + atención
  pausada, en una transacción. No borra nada en Mi Rubro ni en YCloud.
- Atención automática: bloqueada por defecto (ver `autoreply_block`).
- Secretos: cifrados con la clave del agente; nunca en errores, logs ni
  auditoría. Solo salen por el contrato v3 y el endpoint del secreto del
  webhook, a la instancia autenticada dueña de la conexión.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import re
import secrets
from dataclasses import dataclass

from django.conf import settings
from django.db import IntegrityError, connection as db_connection, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.accounts.models import AccessAuditLog
from apps.accounts.platform_audit import record_platform_action
from apps.business.models import Business

from .. import errors
from ..contract import ALLOWED_BUSINESS_STATUSES
from ..crypto import AgentSecretEncryptionError
from ..models import (
    BUILD_REF_REGEX, E164_REGEX, PHONE_NUMBER_ID_REGEX, WABA_ID_REGEX, YCLOUD_AUTHORIZATION_REF_REGEX,
    YCLOUD_ENDPOINT_REF_REGEX, YCLOUD_WEBHOOK_ENDPOINT_ID_REGEX, AgentCapabilityAttestation, AgentChannel,
    AgentCredential, AgentInstance, ReceptionistConfig, WhatsAppEmbeddedSignup, YCloudConnection,
    YCloudConnectionEvent, lock_waba, phone_identity_key, ycloud_exclusivity_conflict,
)
from . import agent_instance_scope as scope

logger = logging.getLogger('apps.leads.ycloud')

PROVIDER = AgentChannel.Provider.YCLOUD
CONNECTION_ORIGIN = 'ycloud_coexistence'
SECRET_MIN_LENGTH = 16
SECRET_MAX_LENGTH = 512
_SECRET_RE = re.compile(r'^[\x21-\x7e]+$')
_PNID_RE = re.compile(PHONE_NUMBER_ID_REGEX)
_WABA_RE = re.compile(WABA_ID_REGEX)
_E164_RE = re.compile(E164_REGEX)
_ENDPOINT_ID_RE = re.compile(YCLOUD_WEBHOOK_ENDPOINT_ID_REGEX)
_ENDPOINT_REF_RE = re.compile(YCLOUD_ENDPOINT_REF_REGEX)
_AUTH_REF_RE = re.compile(YCLOUD_AUTHORIZATION_REF_REGEX)
_BUILD_REF_RE = re.compile(BUILD_REF_REGEX)
_CODE_RE = re.compile(r'^[a-z0-9_]{3,48}$')
_PHONE_LOCK_NAMESPACE = 1346915909  # 'PHNE', el mismo de 0022 (leads_waba_isolation_lock)
REASON_MAX_LENGTH = 255


class YCloudError(Exception):
    """Error de dominio con código técnico. El mensaje nunca incluye secretos."""

    def __init__(self, code: str, message: str, *, status: int = 422):
        super().__init__(message)
        self.code = code
        self.status = status


def _fail(code: str, message: str, *, status: int = 422) -> YCloudError:
    return YCloudError(code, message, status=status)


# ── Banderas ─────────────────────────────────────────────────────────────────

def ycloud_enabled() -> bool:
    return bool(getattr(settings, 'WHATSAPP_YCLOUD_ENABLED', False))


def autoreply_pilot_enabled() -> bool:
    return bool(getattr(settings, 'WHATSAPP_YCLOUD_AUTOREPLY_PILOT_ENABLED', False))


def supported_echo_contracts() -> frozenset[int]:
    return frozenset(getattr(settings, 'WHATSAPP_YCLOUD_ECHO_CONTRACTS', frozenset()) or ())


def _require_enabled() -> None:
    if not ycloud_enabled():
        raise _fail('ycloud_disabled', 'YCloud está deshabilitado en este entorno.', status=403)


# ── Validación ───────────────────────────────────────────────────────────────

def _require_superadmin(actor) -> None:
    profile = getattr(actor, 'account_profile', None)
    if (
        actor is None or not getattr(actor, 'is_active', False) or profile is None
        or not profile.is_platform_staff or profile.internal_role != 'superadmin'
    ):
        raise _fail('actor_not_authorized', 'Solo superadmin opera conexiones YCloud.', status=403)


def _clean_reason(reason) -> str:
    reason = (reason or '').strip() if isinstance(reason, str) else ''
    if not reason or len(reason) > REASON_MAX_LENGTH:
        raise _fail('reason_required', f'Motivo obligatorio (hasta {REASON_MAX_LENGTH} caracteres).')
    return reason


def _validate_secret(value, field: str) -> str:
    if (
        not isinstance(value, str) or not (SECRET_MIN_LENGTH <= len(value) <= SECRET_MAX_LENGTH)
        or not _SECRET_RE.fullmatch(value)
    ):
        # Sin eco del valor.
        raise _fail(f'invalid_{field}', f'{field} inválido: ASCII visible, {SECRET_MIN_LENGTH} a {SECRET_MAX_LENGTH}.')
    return value


def _validate_identity(phone_number_id, waba_id, display_phone_e164, webhook_endpoint_id) -> None:
    if not isinstance(phone_number_id, str) or not _PNID_RE.fullmatch(phone_number_id):
        raise _fail('invalid_phone_number_id', 'phone_number_id inválido: el id REAL de Meta, solo dígitos.')
    if not isinstance(waba_id, str) or not _WABA_RE.fullmatch(waba_id):
        raise _fail('invalid_waba_id', 'waba_id inválido: solo dígitos.')
    if not isinstance(display_phone_e164, str) or not _E164_RE.fullmatch(display_phone_e164):
        raise _fail('invalid_display_phone', 'Número visible inválido: E.164 sin espacios (+5493764123456).')
    if not isinstance(webhook_endpoint_id, str) or not _ENDPOINT_ID_RE.fullmatch(webhook_endpoint_id):
        raise _fail('invalid_webhook_endpoint_id', 'Id de endpoint de YCloud inválido.')


def _new_endpoint_ref() -> str:
    return secrets.token_hex(32)


def _lock_phone(phone_number_id: str) -> None:
    with db_connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(%s, hashtext(%s))', [_PHONE_LOCK_NAMESPACE, phone_number_id])


def _audit(action: str, *, actor, business, connection: YCloudConnection, **details) -> None:
    # Solo metadatos: nunca API key, secreto ni valores cifrados.
    record_platform_action(
        action=action, actor=actor, business=business, entity_type='ycloud_connection',
        entity_id=str(connection.pk), details={
            'channel_id': str(connection.channel_id), 'agent_instance': connection.agent_instance.external_id,
            'credential_generation': connection.credential_generation, 'status': connection.status, **details,
        },
    )


def _system_audit(action: str, *, connection: YCloudConnection, **details) -> None:
    AccessAuditLog.objects.create(
        action=action, actor=None, actor_type=AccessAuditLog.ActorType.SYSTEM, business_id=connection.business_id,
        entity_type='ycloud_connection', entity_id=str(connection.pk),
        details={'channel_id': str(connection.channel_id), 'status': connection.status,
                 'credential_generation': connection.credential_generation, **details},
    )


# ── Identidad del número ─────────────────────────────────────────────────────

def unidentifiable_active_channels():
    """Canales activos sin número visible: no se puede demostrar que no sean el
    mismo número que se quiere vincular por YCloud (estrategia conservadora)."""
    return AgentChannel.objects.filter(is_active=True, display_phone_e164__isnull=True)


def _identity_conflicts(*, phone_number_id: str, display_phone_e164: str, business: Business) -> str | None:
    if AgentChannel.objects.filter(is_active=True, phone_number_id=phone_number_id).exists():
        return 'phone_number_unavailable'
    key = phone_identity_key(display_phone_e164)
    for value in AgentChannel.objects.filter(is_active=True, display_phone_e164__isnull=False).values_list(
        'display_phone_e164', flat=True,
    ):
        if phone_identity_key(value) == key:
            return 'phone_number_unavailable'
    if unidentifiable_active_channels().exists():
        return 'channel_identity_unverifiable'
    # Historia del número en otro comercio (cualquier proveedor): no se reasigna
    # implícitamente. La historia propia (p. ej. una conexión YCloud revocada o
    # un canal de Meta desconectado del mismo comercio) no bloquea.
    history = AgentChannel.objects.filter(is_active=False).exclude(business_id=business.pk)
    if history.filter(phone_number_id=phone_number_id).exists():
        return 'phone_number_unavailable'
    for value in history.filter(display_phone_e164__isnull=False).values_list('display_phone_e164', flat=True):
        if phone_identity_key(value) == key:
            return 'phone_number_unavailable'
    return None


_IDENTITY_MESSAGES = {
    'phone_number_unavailable': 'El número ya está vinculado o tiene historia en otro comercio.',
    'channel_identity_unverifiable': (
        'Hay canales activos sin número visible: no se puede verificar que el número no pertenezca a otra '
        'conexión. Completar su número visible (--set-display-phone) o desactivarlos antes.'
    ),
    'ycloud_waba_in_use': 'La WABA está en uso por otro canal activo (las conexiones YCloud son dedicadas).',
    'ycloud_signup_in_progress': 'Hay un alta de Embedded Signup en curso para esta WABA o este número.',
}


def identity_preflight() -> dict:
    """Solo lectura: qué impediría hoy una alta YCloud por identidad, y los
    datos que la migración 0024 necesita compatibles. Solo ids y conteos."""
    from ..ycloud_preflight import migration_preflight

    unidentifiable = list(unidentifiable_active_channels().order_by('created_at', 'id').values(
        'id', 'business_id', 'provider', 'waba_id',
    ))
    return {
        'migration': migration_preflight(),
        'unidentifiable_active_channels': [
            {**row, 'id': str(row['id'])} for row in unidentifiable
        ],
    }


# ── Vinculación ──────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class YCloudLink:
    """Resultado sin secretos."""
    connection: YCloudConnection
    channel: AgentChannel


def _attention_enabled(business_id, *, lock: bool) -> bool:
    qs = ReceptionistConfig.objects.filter(business_id=business_id)
    if lock:
        qs = qs.select_for_update()
    return bool(qs.values_list('automatic_attention_enabled', flat=True).first())


def link_ycloud_connection(
    *, business: Business, agent_instance: AgentInstance, phone_number_id: str, waba_id: str,
    display_phone_e164: str, webhook_endpoint_id: str, api_key: str, webhook_secret: str,
    data_processing_authorization_ref: str, data_processing_reviewed: bool, actor, reason: str,
) -> YCloudLink:
    """Alta administrativa de un canal YCloud y su conexión (una transacción).

    No llama a YCloud ni a Meta: los ids los aporta el operador desde el panel
    de YCloud / WhatsApp Manager. Nunca toca la atención automática (la exige
    pausada) ni la configuración del agente."""
    from .receptionist_config import admin_reception_business

    _require_enabled()
    _require_superadmin(actor)
    reason = _clean_reason(reason)
    _validate_identity(phone_number_id, waba_id, display_phone_e164, webhook_endpoint_id)
    _validate_secret(api_key, 'api_key')
    _validate_secret(webhook_secret, 'webhook_secret')
    if data_processing_reviewed is not True:
        raise _fail(
            'data_processing_review_required',
            'Registrar la revisión del tratamiento de datos antes de vincular un número real.',
        )
    if not isinstance(data_processing_authorization_ref, str) or not _AUTH_REF_RE.fullmatch(
        data_processing_authorization_ref.strip(),
    ):
        raise _fail(
            'data_processing_authorization_required',
            'Falta la referencia a la autorización escrita del comercio (sin datos personales).',
        )
    eligible = admin_reception_business(business.pk)
    if eligible is None:
        raise _fail('business_not_eligible', 'Cliente HQ con Recepcionista IA vigente requerido.')
    if not agent_instance.is_enabled:
        raise _fail('agent_instance_unavailable', 'La instancia del agente está deshabilitada.')

    try:
        with transaction.atomic():
            # Orden global: Business → config → instancia → WABA → número → filas.
            Business.objects.select_for_update(no_key=True).filter(pk=business.pk).first()
            if _attention_enabled(business.pk, lock=True):
                raise _fail(
                    'automatic_attention_must_be_paused',
                    'Pausá la atención automática del comercio antes de vincular un número.',
                )
            instance = scope.lock_instance_for_channel(agent_instance.pk)
            if not instance.is_enabled:
                raise _fail('agent_instance_unavailable', 'La instancia del agente está deshabilitada.')
            try:
                scope.require_instance_serves(instance, business.pk)
            except scope.AgentInstanceScopeError as exc:
                raise _fail(exc.code, str(exc)) from exc
            lock_waba(waba_id)
            _lock_phone(phone_number_id)
            if YCloudConnection.objects.filter(business=business).exclude(
                status=YCloudConnection.Status.REVOKED,
            ).exists():
                raise _fail('ycloud_connection_exists', 'El comercio ya tiene una conexión YCloud vigente.')
            conflict = _identity_conflicts(
                phone_number_id=phone_number_id, display_phone_e164=display_phone_e164, business=business,
            ) or ycloud_exclusivity_conflict(waba_id, {phone_number_id}, provider=PROVIDER)
            if conflict is not None:
                raise _fail(conflict, _IDENTITY_MESSAGES[conflict], status=409)
            channel = AgentChannel(
                provider=PROVIDER, phone_number_id=phone_number_id, waba_id=waba_id,
                display_phone_e164=display_phone_e164, agent_instance=instance, business=business,
            )
            channel.save()
            now = timezone.now()
            connection = YCloudConnection(
                channel=channel, business=business, agent_instance=instance, endpoint_ref=_new_endpoint_ref(),
                webhook_endpoint_id=webhook_endpoint_id,
                data_processing_authorization_ref=data_processing_authorization_ref.strip(),
                data_processing_reviewed_at=now, data_processing_reviewed_by=actor, created_by=actor,
            )
            connection.set_api_key(api_key)
            connection.set_webhook_secret(webhook_secret)
            connection.save()
            _audit(
                'YCLOUD_CONNECTION_LINKED', actor=actor, business=business, connection=connection,
                reason=reason, phone_number_id=phone_number_id, waba_id=waba_id,
                webhook_endpoint_id=webhook_endpoint_id,
                data_processing_authorization_ref=connection.data_processing_authorization_ref,
                history_import=connection.history_import, automatic_attention_enabled=False,
            )
    except IntegrityError:
        # Carrera con otra alta (pnid o número visible activo, exclusividad de
        # WABA o una conexión vigente del comercio): todo se revirtió.
        raise _fail('phone_number_unavailable', _IDENTITY_MESSAGES['phone_number_unavailable'], status=409) from None
    logger.info('ycloud_link ok business_id=%s channel_id=%s connection_id=%s', business.pk, channel.pk, connection.pk)
    return YCloudLink(connection=connection, channel=channel)


# ── Operaciones sobre una conexión ───────────────────────────────────────────

def _locked_connection(connection_id, *, business_id=None) -> YCloudConnection:
    qs = YCloudConnection.objects.select_related('agent_instance', 'channel').filter(pk=connection_id)
    if business_id is not None:
        qs = qs.filter(business_id=business_id)
    found = qs.first()
    if found is None:
        raise _fail('ycloud_connection_not_found', 'Conexión inexistente.', status=404)
    Business.objects.select_for_update(no_key=True).filter(pk=found.business_id).first()
    ReceptionistConfig.objects.select_for_update().filter(business_id=found.business_id).first()
    lock_waba(found.channel.waba_id)
    locked = YCloudConnection.objects.select_for_update().select_related('agent_instance', 'channel').get(pk=found.pk)
    AgentChannel.objects.select_for_update().filter(pk=locked.channel_id).first()
    return locked


def _pause_attention(business_id, *, actor, cause: str) -> bool:
    """Pausa la atención automática (bajo el lock de la config ya tomado).
    Nunca la reactiva: volver a encenderla es una decisión de Platform Admin."""
    from .receptionist_config import ATTENTION_FIELD, SOURCE_PLATFORM_ADMIN, _audit as config_audit, _save

    config = ReceptionistConfig.objects.select_for_update().filter(business_id=business_id).first()
    if config is None or not config.automatic_attention_enabled:
        return False
    previous_version = config.version
    config.automatic_attention_enabled = False
    _save(config)
    details = {
        'changed_fields': [ATTENTION_FIELD], 'previous_version': previous_version,
        'automatic_attention': f'paused_by_{cause}',
    }
    if actor is not None:
        config_audit('RECEPTIONIST_CONFIG_UPDATED', config=config, actor=actor, source=SOURCE_PLATFORM_ADMIN, **details)
    else:
        AccessAuditLog.objects.create(
            action='RECEPTIONIST_CONFIG_UPDATED', actor=None, actor_type=AccessAuditLog.ActorType.SYSTEM,
            business_id=business_id, entity_type='receptionist_config', entity_id=str(config.id),
            details={'source': 'system', 'version': config.version, 'status': config.status,
                     ATTENTION_FIELD: False, **details},
        )
    return True


def rotate_ycloud_credentials(*, connection_id, actor, reason: str, api_key: str | None = None,
                              webhook_secret: str | None = None) -> YCloudConnection:
    """Rota la API key y/o el secreto: nueva generación. Invalida la aprobación
    de respuestas automáticas y los mensajes pendientes de la generación
    anterior; pausa la atención si estaba encendida. No llama a YCloud: revocar
    la clave vieja en YCloud es un paso del operador (documentado)."""
    _require_enabled()
    _require_superadmin(actor)
    reason = _clean_reason(reason)
    if api_key is None and webhook_secret is None:
        raise _fail('nothing_to_rotate', 'Indicar la API key y/o el secreto nuevos.')
    if api_key is not None:
        _validate_secret(api_key, 'api_key')
    if webhook_secret is not None:
        _validate_secret(webhook_secret, 'webhook_secret')
    with transaction.atomic():
        connection = _locked_connection(connection_id)
        if connection.status == YCloudConnection.Status.REVOKED:
            raise _fail('ycloud_connection_revoked', 'La conexión está revocada: vincular una nueva.', status=409)
        rotated = []
        if api_key is not None:
            connection.set_api_key(api_key)
            rotated.append('api_key')
        if webhook_secret is not None:
            connection.set_webhook_secret(webhook_secret)
            rotated.append('webhook_secret')
        had_approval = connection.autoreply_approved_at is not None
        connection.credential_generation += 1
        connection.autoreply_approved_at = None
        connection.autoreply_approved_by = None
        connection.autoreply_approved_generation = None
        connection.save()
        paused = _pause_attention(connection.business_id, actor=actor, cause='ycloud_rotation')
        _audit('YCLOUD_CREDENTIALS_ROTATED', actor=actor, business=connection.business, connection=connection,
               reason=reason, rotated=rotated, autoreply_approval_invalidated=had_approval,
               automatic_attention_paused=paused, provider_revocation='not_performed')
    return connection


def _revoke_locked(connection: YCloudConnection, *, code: str, actor) -> bool:
    now = timezone.now()
    connection.status = YCloudConnection.Status.REVOKED
    connection.revoked_at = now
    connection.revoked_code = code
    connection.revoked_by = actor
    connection.restriction_scope = ''
    connection.restriction_code = ''
    connection.restricted_at = None
    connection.autoreply_approved_at = None
    connection.autoreply_approved_by = None
    connection.autoreply_approved_generation = None
    connection.save()
    channel = connection.channel
    if channel.is_active:
        channel.is_active = False
        channel.deactivated_at = now
        channel.save(update_fields=['is_active', 'deactivated_at'])
    # Como la desconexión de Meta: los mensajes del equipo que todavía no
    # salieron hacia el agente se cancelan (`whatsapp_disconnected`); los que
    # están en vuelo terminan solos y el agente no los envía por otra conexión.
    from .human_messages import cancel_pending_for_channel

    cancel_pending_for_channel(channel, now=now)
    return _pause_attention(connection.business_id, actor=actor, cause='ycloud_revocation')


def revoke_ycloud_connection(*, connection_id, actor, reason: str, code: str = 'admin_revoked') -> YCloudConnection:
    """Revocación local, terminal e idempotente. Funciona con la bandera apagada
    (es restrictiva). No borra datos ni revoca nada en YCloud."""
    _require_superadmin(actor)
    reason = _clean_reason(reason)
    if not _CODE_RE.fullmatch(code):
        raise _fail('invalid_code', 'Código de revocación inválido.')
    with transaction.atomic():
        connection = _locked_connection(connection_id)
        if connection.status == YCloudConnection.Status.REVOKED:
            return connection
        paused = _revoke_locked(connection, code=code, actor=actor)
        _audit('YCLOUD_CONNECTION_REVOKED', actor=actor, business=connection.business, connection=connection,
               reason=reason, code=code, channel_deactivated=True, automatic_attention_paused=paused,
               provider_data_deleted=False, provider_revocation='not_performed')
    return connection


def approve_autoreply(*, connection_id, actor, reason: str) -> YCloudConnection:
    """Aprobación operativa para la generación ACTUAL. No enciende la atención
    ni alcanza por sí sola (ver `autoreply_block`)."""
    _require_enabled()
    _require_superadmin(actor)
    reason = _clean_reason(reason)
    with transaction.atomic():
        connection = _locked_connection(connection_id)
        if connection.status != YCloudConnection.Status.ACTIVE or not connection.channel.is_active:
            raise _fail('ycloud_connection_not_active', 'Solo se aprueba una conexión activa sin restricciones.',
                        status=409)
        if connection.autoreply_approval_current:
            return connection
        connection.autoreply_approved_at = timezone.now()
        connection.autoreply_approved_by = actor
        connection.autoreply_approved_generation = connection.credential_generation
        connection.save()
        _audit('YCLOUD_AUTOREPLY_APPROVED', actor=actor, business=connection.business, connection=connection,
               reason=reason, approved_generation=connection.credential_generation)
    return connection


def withdraw_autoreply(*, connection_id, actor, reason: str) -> YCloudConnection:
    _require_superadmin(actor)
    reason = _clean_reason(reason)
    with transaction.atomic():
        connection = _locked_connection(connection_id)
        if connection.autoreply_approved_at is None:
            return connection
        connection.autoreply_approved_at = None
        connection.autoreply_approved_by = None
        connection.autoreply_approved_generation = None
        connection.save()
        paused = _pause_attention(connection.business_id, actor=actor, cause='ycloud_approval_withdrawn')
        _audit('YCLOUD_AUTOREPLY_WITHDRAWN', actor=actor, business=connection.business, connection=connection,
               reason=reason, automatic_attention_paused=paused)
    return connection


def clear_restriction(*, connection_id, actor, reason: str) -> YCloudConnection:
    """Levanta una restricción registrada (decisión humana, nunca automática).
    No reactiva la atención ni restaura la aprobación."""
    _require_enabled()
    _require_superadmin(actor)
    reason = _clean_reason(reason)
    with transaction.atomic():
        connection = _locked_connection(connection_id)
        if connection.status != YCloudConnection.Status.RESTRICTED:
            raise _fail('ycloud_connection_not_restricted', 'La conexión no está restringida.', status=409)
        previous = {'scope': connection.restriction_scope, 'code': connection.restriction_code}
        connection.status = YCloudConnection.Status.ACTIVE
        connection.restriction_scope = ''
        connection.restriction_code = ''
        connection.restricted_at = None
        connection.restriction_cleared_at = timezone.now()
        connection.autoreply_approved_at = None
        connection.autoreply_approved_by = None
        connection.autoreply_approved_generation = None
        connection.save()
        _audit('YCLOUD_RESTRICTION_CLEARED', actor=actor, business=connection.business, connection=connection,
               reason=reason, previous_restriction=previous)
    return connection


def set_channel_display_phone(*, channel_id, display_phone_e164: str, actor, reason: str) -> AgentChannel:
    """Completa el número visible de un canal de Meta (para que deje de ser «no
    identificable»). Solo si estaba vacío: nunca reemplaza un valor. Si la
    evidencia de Meta del canal informa un número visible, debe coincidir."""
    _require_superadmin(actor)
    reason = _clean_reason(reason)
    if not isinstance(display_phone_e164, str) or not _E164_RE.fullmatch(display_phone_e164):
        raise _fail('invalid_display_phone', 'Número visible inválido: E.164 sin espacios.')
    try:
        with transaction.atomic():
            channel = AgentChannel.objects.select_for_update().filter(pk=channel_id).first()
            if channel is None:
                raise _fail('channel_not_found', 'Canal inexistente.', status=404)
            if channel.provider != AgentChannel.Provider.WHATSAPP_CLOUD:
                raise _fail('channel_provider_mismatch', 'Solo canales de Meta.')
            if channel.display_phone_e164:
                raise _fail('display_phone_already_set', 'El canal ya tiene número visible.', status=409)
            evidence = channel.meta_verification if isinstance(channel.meta_verification, dict) else {}
            observed = ((evidence.get('phone') or {}).get('display_phone_number') or '')
            observed_e164 = '+' + re.sub(r'[^0-9]', '', observed) if observed else ''
            if observed_e164 and phone_identity_key(observed_e164) != phone_identity_key(display_phone_e164):
                raise _fail('display_phone_evidence_mismatch', 'No coincide con el número verificado en Meta.')
            channel.display_phone_e164 = display_phone_e164
            channel.save(update_fields=['display_phone_e164'])
            record_platform_action(
                action='WHATSAPP_CHANNEL_DISPLAY_PHONE_SET', actor=actor, business=channel.business,
                entity_type='agent_channel', entity_id=str(channel.pk),
                details={'reason': reason, 'matches_meta_evidence': bool(observed_e164)},
            )
    except IntegrityError:
        raise _fail('phone_number_unavailable', 'Otro canal activo ya tiene ese número visible.', status=409) from None
    return channel


# ── Capacidad del agente (atestación administrativa) ────────────────────────

def attest_echo_capability(*, credential_key_id: str, contract_version: int, build_ref: str, actor,
                           reason: str) -> AgentCapabilityAttestation:
    _require_superadmin(actor)
    reason = _clean_reason(reason)
    if type(contract_version) is not int or contract_version not in supported_echo_contracts():
        raise _fail(
            'echo_contract_not_supported',
            'Mi Rubro no admite esa versión del contrato de echoes (WHATSAPP_YCLOUD_ECHO_CONTRACTS).',
        )
    if not isinstance(build_ref, str) or not _BUILD_REF_RE.fullmatch(build_ref):
        raise _fail('invalid_build_ref', 'build_ref inválido (commit o digest de la imagen del agente).')
    with transaction.atomic():
        credential = AgentCredential.objects.select_for_update().select_related('agent_instance').filter(
            key_id=credential_key_id,
        ).first()
        if credential is None or credential.status != AgentCredential.Status.ACTIVE:
            raise _fail('agent_credential_not_active', 'La credencial del agente no existe o no está activa.')
        current = AgentCapabilityAttestation.objects.filter(
            credential=credential, capability=AgentCapabilityAttestation.Capability.YCLOUD_ECHO_HANDLING,
            revoked_at__isnull=True,
        ).first()
        if current is not None:
            raise _fail('capability_already_attested', 'Ya hay una atestación vigente para esa credencial.', status=409)
        attestation = AgentCapabilityAttestation(
            agent_instance=credential.agent_instance, credential=credential,
            capability=AgentCapabilityAttestation.Capability.YCLOUD_ECHO_HANDLING,
            contract_version=contract_version, build_ref=build_ref, attested_by=actor, attested_at=timezone.now(),
        )
        attestation.save()
        record_platform_action(
            action='AGENT_CAPABILITY_ATTESTED', actor=actor, business=None, platform_scope=True,
            entity_type='agent_capability_attestation', entity_id=str(attestation.pk),
            details={'reason': reason, 'agent_instance': credential.agent_instance.external_id,
                     'key_id': credential.key_id, 'capability': attestation.capability,
                     'contract_version': contract_version, 'build_ref': build_ref},
        )
    return attestation


def revoke_echo_capability(*, attestation_id, actor, reason: str) -> AgentCapabilityAttestation:
    _require_superadmin(actor)
    reason = _clean_reason(reason)
    with transaction.atomic():
        attestation = AgentCapabilityAttestation.objects.select_for_update().filter(pk=attestation_id).first()
        if attestation is None:
            raise _fail('attestation_not_found', 'Atestación inexistente.', status=404)
        if attestation.revoked_at is None:
            attestation.revoked_at = timezone.now()
            attestation.revoked_by = actor
            attestation.save()
            record_platform_action(
                action='AGENT_CAPABILITY_REVOKED', actor=actor, business=None, platform_scope=True,
                entity_type='agent_capability_attestation', entity_id=str(attestation.pk),
                details={'reason': reason, 'capability': attestation.capability},
            )
    return attestation


def echo_capability_verified(agent_instance_id, *, credential: AgentCredential | None = None) -> bool:
    """¿La instancia tiene la capacidad de manejo de echoes atestiguada para una
    versión admitida? Con `credential` (solicitud autenticada del agente): debe
    ser ESA credencial. Sin ella (acción administrativa): alguna credencial
    ACTIVA atestiguada."""
    contracts = supported_echo_contracts()
    if not contracts:
        return False
    qs = AgentCapabilityAttestation.objects.filter(
        agent_instance_id=agent_instance_id, capability=AgentCapabilityAttestation.Capability.YCLOUD_ECHO_HANDLING,
        revoked_at__isnull=True, contract_version__in=contracts,
    )
    if credential is not None:
        if credential.status not in (AgentCredential.Status.ACTIVE, AgentCredential.Status.RETIRING):
            return False
        return qs.filter(credential=credential).exists()
    return qs.filter(credential__status=AgentCredential.Status.ACTIVE).exists()


# ── Reglas de lectura (puras salvo consultas simples) ───────────────────────

def connection_for(channel: AgentChannel | None) -> YCloudConnection | None:
    if channel is None or channel.provider != PROVIDER:
        return None
    try:
        return channel.ycloud_connection
    except YCloudConnection.DoesNotExist:
        return None


def credential_problem(channel: AgentChannel) -> str | None:
    """Regla local que impide entregar la credencial de un canal YCloud."""
    if not channel.is_active:
        return 'channel_not_active'
    connection = connection_for(channel)
    if connection is None:
        return 'ycloud_connection_missing'
    if connection.business_id != channel.business_id or connection.agent_instance_id != channel.agent_instance_id:
        return 'ycloud_connection_mismatch'
    if connection.status == YCloudConnection.Status.REVOKED:
        return 'ycloud_connection_revoked'
    if connection.status == YCloudConnection.Status.RESTRICTED:
        return 'ycloud_connection_restricted'
    return None


def connection_ref(channel: AgentChannel | None) -> str | None:
    """Identidad y generación de la conexión YCloud del canal (contrato v3)."""
    connection = connection_for(channel)
    if connection is None:
        return None
    raw = f'mirubro-ycloud-connection:v1:{connection.pk}:{connection.credential_generation}'
    return hashlib.sha256(raw.encode('ascii')).hexdigest()


def autoreply_block(channel: AgentChannel, *, credential: AgentCredential | None = None) -> str | None:
    """Primera razón por la que un canal YCloud NO puede tener respuestas
    automáticas, o `None`. TODO canal YCloud cuenta como coexistencia.
    Exige: bandera global, YCloud habilitado, conexión activa sin
    restricciones, aprobación de la generación actual y la capacidad de echoes
    atestiguada para la instancia (y la credencial que firma, si la hay)."""
    if channel.provider != PROVIDER:
        return None
    if not autoreply_pilot_enabled():
        return 'ycloud_autoreply_pilot_disabled'
    if not ycloud_enabled():
        return 'ycloud_disabled'
    problem = credential_problem(channel)
    if problem is not None:
        return problem
    connection = connection_for(channel)
    if not connection.autoreply_approval_current:
        return 'ycloud_autoreply_not_approved'
    if not echo_capability_verified(channel.agent_instance_id, credential=credential):
        return 'agent_echo_capability_unverified'
    return None


def business_autoreply_block(business_id) -> str | None:
    """Para encender la atención: todos los canales YCloud activos del comercio
    deben pasar `autoreply_block`."""
    channels = AgentChannel.objects.filter(business_id=business_id, is_active=True, provider=PROVIDER).select_related(
        'ycloud_connection',
    )
    for channel in channels:
        block = autoreply_block(channel)
        if block is not None:
            return block
    return None


# ── Contrato v3 y secreto del webhook (agente, HMAC) ────────────────────────

def credential_v3_payload(channel: AgentChannel, *, contract_version: int) -> dict:
    """Payload YCloud del contrato v3 (el de Meta lo arma whatsapp_authorizations)."""
    if not ycloud_enabled():
        raise errors.AgentApiError(403, 'ycloud_disabled', 'YCloud no está habilitado.')
    connection = (
        YCloudConnection.objects.select_related('channel').filter(channel_id=channel.pk).first()
    )
    problem = credential_problem(channel) if connection is not None else 'ycloud_connection_missing'
    if problem is not None:
        if problem == 'channel_not_active':
            raise errors.channel_disabled()
        raise errors.AgentApiError(403, problem, 'Credencial de YCloud no disponible para este canal.')
    try:
        api_key = connection.get_api_key()
    except AgentSecretEncryptionError:
        logger.error('ycloud_credential_undecryptable channel_id=%s', channel.pk)
        raise errors.unavailable()
    return {
        'ok': True,
        'contract_version': contract_version,
        'provider': 'ycloud',
        'business_id': channel.business_id,
        'phone_number_id': channel.phone_number_id,
        'waba_id': channel.waba_id,
        'from_e164': channel.display_phone_e164,
        'api_key': api_key,
        'connection_ref': connection_ref(channel),
        'connection_origin': CONNECTION_ORIGIN,
        'endpoint_ref': connection.endpoint_ref,
        'coexistence': True,
    }


WEBHOOK_SECRET_CONTRACT_VERSION = 1


def agent_webhook_secret(agent_instance: AgentInstance, *, endpoint_ref: str) -> dict:
    """Secreto de firma del webhook de UNA conexión, solo para su instancia.

    `endpoint_ref` solo enruta: la autorización es la firma HMAC del agente +
    que la conexión sea de ESA instancia, de un comercio habilitado, con el
    canal activo y no revocada. Desconocida, revocada, de otra instancia o de
    otro comercio responden igual (sin enumeración). Sin fallback."""
    if not ycloud_enabled():
        raise errors.AgentApiError(403, 'ycloud_disabled', 'YCloud no está habilitado.')
    unavailable = errors.AgentApiError(404, 'ycloud_connection_unavailable', 'Conexión no disponible.')
    if not isinstance(endpoint_ref, str) or not _ENDPOINT_REF_RE.fullmatch(endpoint_ref):
        raise unavailable
    connection = (
        YCloudConnection.objects.select_related('channel', 'channel__business', 'agent_instance')
        .filter(endpoint_ref=endpoint_ref).first()
    )
    if (
        connection is None or connection.agent_instance_id != agent_instance.pk
        or connection.status == YCloudConnection.Status.REVOKED
    ):
        raise unavailable
    channel = connection.channel
    if (
        not channel.is_active or channel.provider != PROVIDER or channel.agent_instance_id != agent_instance.pk
        or channel.business_id != connection.business_id
        or not scope.channel_scope_consistent(agent_instance, channel, operation='ycloud_webhook_secret')
    ):
        raise unavailable
    if channel.business.status not in ALLOWED_BUSINESS_STATUSES:
        raise unavailable
    try:
        secret = connection.get_webhook_secret()
    except AgentSecretEncryptionError:
        logger.error('ycloud_webhook_secret_undecryptable connection_id=%s', connection.pk)
        raise errors.unavailable()
    return {
        'ok': True,
        'contract_version': WEBHOOK_SECRET_CONTRACT_VERSION,
        'provider': 'ycloud',
        'business_id': connection.business_id,
        'phone_number_id': channel.phone_number_id,
        'waba_id': channel.waba_id,
        'display_phone_e164': channel.display_phone_e164,
        'endpoint_ref': connection.endpoint_ref,
        'webhook_endpoint_id': connection.webhook_endpoint_id,
        'webhook_secret': secret,
        'connection_ref': connection_ref(channel),
        'restricted': connection.status == YCloudConnection.Status.RESTRICTED,
    }


# ── Eventos de cuenta y número (normalizados por el agente) ─────────────────

EVENTS_CONTRACT_VERSION = 1
MAX_EVENTS = 50
_EVENT_ID_RE = re.compile(r'^[A-Za-z0-9_.:-]{6,128}$')
_DETAIL_RE = re.compile(r'^[A-Z0-9_]{1,64}$')
EVENT_FIELDS = frozenset({
    'event_id', 'endpoint_ref', 'kind', 'waba_id', 'phone_number_id', 'display_phone_e164', 'occurred_at',
    'detail_code',
})
K = YCloudConnectionEvent.Kind
WABA_RESTRICTIVE = frozenset({K.WABA_RESTRICTED, K.WABA_DISABLED, K.WABA_VIOLATION})
PHONE_RESTRICTIVE = frozenset({K.PHONE_RESTRICTED})
REVOKING_WABA = frozenset({K.WABA_DELETED, K.ACCESS_REMOVED})
REVOKING_PHONE = frozenset({K.PHONE_DELETED})
PHONE_SCOPED = PHONE_RESTRICTIVE | REVOKING_PHONE | {K.PHONE_QUALITY_CHANGED}
# Recuperaciones y señales informativas: se registran, nunca reactivan nada.
RECORD_ONLY = frozenset({
    K.WABA_REINSTATED, K.WABA_REVIEW_PENDING, K.WABA_REVIEW_APPROVED, K.WABA_REVIEW_REJECTED,
    K.PHONE_QUALITY_CHANGED, K.UNKNOWN,
})
FUTURE_TOLERANCE = dt.timedelta(minutes=10)


def _parse_events(payload) -> list[dict]:
    if not isinstance(payload, dict) or payload.get('contract_version') != EVENTS_CONTRACT_VERSION:
        raise errors.invalid_request('contract_version no soportada.')
    if set(payload) - {'contract_version', 'events'}:
        raise errors.invalid_request('Campo no admitido.')
    events = payload.get('events')
    if not isinstance(events, list) or not (1 <= len(events) <= MAX_EVENTS):
        raise errors.invalid_request(f'events: entre 1 y {MAX_EVENTS}.')
    parsed = []
    for item in events:
        if not isinstance(item, dict) or set(item) - EVENT_FIELDS or not {
            'event_id', 'endpoint_ref', 'kind', 'waba_id', 'occurred_at',
        } <= set(item):
            raise errors.invalid_request('Evento inválido.')
        kind, pnid = item.get('kind'), item.get('phone_number_id')
        display, detail = item.get('display_phone_e164'), item.get('detail_code')
        occurred = parse_datetime(item['occurred_at']) if isinstance(item.get('occurred_at'), str) else None
        if (
            not isinstance(item['event_id'], str) or not _EVENT_ID_RE.fullmatch(item['event_id'])
            or not isinstance(item['endpoint_ref'], str) or not _ENDPOINT_REF_RE.fullmatch(item['endpoint_ref'])
            or kind not in K.values
            or not isinstance(item['waba_id'], str) or not _WABA_RE.fullmatch(item['waba_id'])
            or (pnid is not None and (not isinstance(pnid, str) or not _PNID_RE.fullmatch(pnid)))
            or (display is not None and (not isinstance(display, str) or not _E164_RE.fullmatch(display)))
            or (detail is not None and (not isinstance(detail, str) or not _DETAIL_RE.fullmatch(detail)))
            or occurred is None or occurred.tzinfo is None
        ):
            raise errors.invalid_request('Evento inválido.')
        if kind in PHONE_SCOPED and pnid is None and display is None:
            raise errors.invalid_request('Un evento de número requiere phone_number_id o display_phone_e164.')
        parsed.append({**item, 'occurred_at': occurred, 'phone_number_id': pnid or '',
                       'display_phone_e164': display or '', 'detail_code': detail or ''})
    return parsed


def _phone_matches(item: dict, channel: AgentChannel) -> bool:
    if item['phone_number_id']:
        return item['phone_number_id'] == channel.phone_number_id
    return phone_identity_key(item['display_phone_e164']) == phone_identity_key(channel.display_phone_e164)


def _decide(item: dict, connection: YCloudConnection) -> tuple[str, str]:
    """(outcome, effect) para un evento de ESTA conexión (ya bloqueada)."""
    channel = connection.channel
    kind = item['kind']
    if item['waba_id'] != channel.waba_id:
        return YCloudConnectionEvent.Outcome.MISMATCH, 'waba_mismatch'
    if kind in PHONE_SCOPED and not _phone_matches(item, channel):
        # Un evento de OTRO número de la WABA nunca afecta a este canal.
        return YCloudConnectionEvent.Outcome.MISMATCH, 'phone_mismatch'
    if connection.status == YCloudConnection.Status.REVOKED or not channel.is_active:
        return YCloudConnectionEvent.Outcome.STALE, 'connection_inactive'
    if item['occurred_at'] < connection.created_at:
        return YCloudConnectionEvent.Outcome.STALE, 'before_connection'
    if item['occurred_at'] > timezone.now() + FUTURE_TOLERANCE:
        return YCloudConnectionEvent.Outcome.STALE, 'future_timestamp'
    if kind in RECORD_ONLY:
        return YCloudConnectionEvent.Outcome.RECORDED, 'recovery_not_applied' if kind in {
            K.WABA_REINSTATED, K.WABA_REVIEW_APPROVED,
        } else 'recorded'
    if kind in WABA_RESTRICTIVE | PHONE_RESTRICTIVE:
        if connection.restriction_cleared_at and item['occurred_at'] <= connection.restriction_cleared_at:
            return YCloudConnectionEvent.Outcome.STALE, 'before_restriction_cleared'
        if connection.status == YCloudConnection.Status.RESTRICTED:
            return YCloudConnectionEvent.Outcome.RECORDED, 'already_restricted'
        return YCloudConnectionEvent.Outcome.APPLIED, 'restricted'
    if kind in REVOKING_WABA | REVOKING_PHONE:
        return YCloudConnectionEvent.Outcome.APPLIED, 'revoked'
    return YCloudConnectionEvent.Outcome.RECORDED, 'recorded'


def _apply_event(agent_instance: AgentInstance, item: dict) -> str:
    candidate = (
        YCloudConnection.objects.select_related('channel').filter(endpoint_ref=item['endpoint_ref']).first()
    )
    if candidate is None or candidate.agent_instance_id != agent_instance.pk:
        return 'unknown_connection'
    with transaction.atomic():
        connection = _locked_connection(candidate.pk)
        if YCloudConnectionEvent.objects.filter(
            connection=connection, provider_event_id=item['event_id'],
        ).exists():
            return 'duplicate'
        outcome, effect = _decide(item, connection)
        if outcome == YCloudConnectionEvent.Outcome.APPLIED:
            kind = item['kind']
            if effect == 'restricted':
                connection.status = YCloudConnection.Status.RESTRICTED
                connection.restriction_scope = (
                    YCloudConnection.RestrictionScope.PHONE if kind in PHONE_RESTRICTIVE
                    else YCloudConnection.RestrictionScope.WABA
                )
                connection.restriction_code = kind
                connection.restricted_at = timezone.now()
                # Una restricción invalida la aprobación (levantarla no la restaura).
                connection.autoreply_approved_at = None
                connection.autoreply_approved_by = None
                connection.autoreply_approved_generation = None
                connection.save()
                paused = _pause_attention(connection.business_id, actor=None, cause='ycloud_restriction')
            else:
                paused = _revoke_locked(connection, code=kind, actor=None)
            _system_audit('YCLOUD_ACCOUNT_EVENT_APPLIED', connection=connection, kind=kind, effect=effect,
                          automatic_attention_paused=paused, detail_code=item['detail_code'] or None)
        try:
            with transaction.atomic():
                YCloudConnectionEvent.objects.create(
                    connection=connection, provider_event_id=item['event_id'], kind=item['kind'],
                    detail_code=item['detail_code'], waba_id=item['waba_id'],
                    phone_number_id=item['phone_number_id'], occurred_at=item['occurred_at'],
                    outcome=outcome, effect=effect,
                )
        except IntegrityError:
            # Duplicado concurrente: bajo el lock de la conexión no debería ocurrir.
            raise errors.unavailable()
    return outcome


def receive_ycloud_account_events(agent_instance: AgentInstance, payload) -> dict:
    if not ycloud_enabled():
        raise errors.AgentApiError(403, 'ycloud_disabled', 'YCloud no está habilitado.')
    events = _parse_events(payload)
    counts: dict[str, int] = {}
    for item in events:
        result = _apply_event(agent_instance, item)
        counts[result] = counts.get(result, 0) + 1
    logger.info('ycloud_account_events agent=%s %s', agent_instance.external_id,
                ' '.join(f'{key}={value}' for key, value in sorted(counts.items())))
    return {'ok': True, 'contract_version': EVENTS_CONTRACT_VERSION, 'results': counts}


# ── Platform Admin (solo lectura) ────────────────────────────────────────────

def admin_block(channel: AgentChannel) -> dict | None:
    """Metadatos de la conexión para Platform Admin. Nunca secretos."""
    connection = connection_for(channel)
    if connection is None:
        return None
    return {
        'id': str(connection.pk),
        'status': connection.status,
        'restriction_scope': connection.restriction_scope or None,
        'restriction_code': connection.restriction_code or None,
        'credential_generation': connection.credential_generation,
        'webhook_endpoint_id': connection.webhook_endpoint_id,
        'display_phone_e164': channel.display_phone_e164,
        'autoreply_approval_current': connection.autoreply_approval_current,
        'autoreply_block': autoreply_block(channel),
        'history_import': connection.history_import,
        'created_at': connection.created_at.isoformat(),
        'revoked_at': connection.revoked_at.isoformat() if connection.revoked_at else None,
    }
