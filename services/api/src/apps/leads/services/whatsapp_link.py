"""Vinculación segura de recursos WhatsApp a un comercio — PROD-10B2.

`link_whatsapp_channel` es la operación interna común de la vinculación
asistida y de Embedded Signup (solo cambia `source`). Compone lo existente:

1. Validaciones locales baratas, sin locks: actor superadmin, cliente HQ con
   Recepcionista no cancelada (`admin_reception_business`), instancia
   configurada y habilitada (si es dedicada, al mismo negocio; se revalida
   bajo lock de la instancia), y conflictos visibles del número.
2. `verify_whatsapp_resources` (PROD-10B1): solo lecturas a Meta, FUERA de
   cualquier transacción o lock.
3. Una transacción: lock del Business → revalidación local → (autorización
   existente → canal, el orden de `associate_channel`) →
   `create_whatsapp_authorization` + alta o reutilización del `AgentChannel`
   + `associate_channel` + evidencia + auditoría estricta. Cualquier falla
   revierte todo: no quedan autorizaciones huérfanas.

No rota, reemplaza, reasigna, desactiva ni revoca: cualquier diferencia con
una conexión existente (otro negocio, otra instancia, otra WABA, otra
credencial) se rechaza y queda para los servicios específicos. No suscribe
webhooks, no registra números y no toca la atención automática ni la
configuración del agente.

PROD-10C1 agrega dos reglas comunes a ambos orígenes: el número debe operar
con Cloud API (`platform_type`), y para sumar un número operativo (canal
nuevo o primera credencial) la atención automática del comercio debe estar
pausada (se revalida con lock Business → config). Una repetición equivalente
solo refresca la evidencia y no la exige.

La verificación prueba que el token es de nuestra app y cubre la WABA y el
número; NO prueba la propiedad legal de esos recursos por parte del comercio.

PROD-14 (Embedded Signup):
- Actor según el origen (`require_link_actor`): `assisted` sigue exigiendo
  superadmin; `embedded_signup` exige owner/admin activo del propio comercio con
  `manage_agent_channels`. En ese caso la autorización y la asociación se crean
  con los helpers internos (sin el control de personal de plataforma).
- Aislamiento por WABA bajo lock consultivo de la WABA y dentro de la
  transacción (ambos orígenes toman el mismo lock, así que no hay carrera):
  - `embedded_signup` (estricto): ningún canal activo de otro comercio sobre la
    WABA (por `waba_id` o por un número de la WABA) y ninguna reserva de un alta
    en curso de otro comercio.
  - `assisted`: se mantiene la semántica previa (una WABA de plataforma puede
    servir a varios comercios); solo se rechaza si la WABA o sus números están
    reservados por un alta en curso de otro comercio o ya vinculados por
    Embedded Signup a otro comercio.
  No hay constraint de base de datos: rompería la WABA de plataforma compartida.
"""
from __future__ import annotations

import datetime as dt
import hmac
import logging
from dataclasses import dataclass

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.accounts.platform_audit import record_platform_action
from apps.business.models import Business

from ..crypto import AgentSecretEncryptionError
from ..models import AgentChannel, AgentInstance, ReceptionistConfig, WhatsAppAuthorization
from . import agent_instance_scope as scope
from . import whatsapp_authorizations as wa
from .whatsapp_authorizations import EVIDENCE_VERSION, channel_meta_verification  # noqa: F401 (contrato 10B2)
from .meta_graph import WhatsAppResourceVerification, verify_whatsapp_resources
from .receptionist_config import admin_reception_business

logger = logging.getLogger('apps.leads.receiver')

SOURCE_ASSISTED = 'assisted'
SOURCE_EMBEDDED_SIGNUP = 'embedded_signup'
LINK_SOURCES = frozenset({SOURCE_ASSISTED, SOURCE_EMBEDDED_SIGNUP})
# PROD-14: modo de alta leído de Meta (Embedded Signup).
ONBOARDING_CLOUD_API = 'cloud_api'
ONBOARDING_COEXISTENCE = 'coexistence'
ONBOARDING_MODES = frozenset({ONBOARDING_CLOUD_API, ONBOARDING_COEXISTENCE})
REASON_MAX_LENGTH = 255

# PROD-10C1: el agente opera solo números de Cloud API. Ausente, desconocido
# u otro valor (ON_PREMISE, NOT_APPLICABLE…) se rechaza antes de escribir.
REQUIRED_PLATFORM_TYPE = 'CLOUD_API'

OUTCOME_LINKED = 'linked'
OUTCOME_ALREADY_LINKED = 'already_linked'

_fail = wa._fail


@dataclass(frozen=True)
class WhatsAppChannelLink:
    """Resultado sin secretos: ni token ni valores cifrados."""
    channel: AgentChannel
    authorization_id: str
    outcome: str                      # linked | already_linked
    created_channel: bool
    created_authorization: bool
    verification: dict                # la evidencia guardada en el canal
    # Solo informativo: la vinculación nunca la cambia (ver reporte PROD-10B2).
    automatic_attention_enabled: bool


# ── Validaciones locales ─────────────────────────────────────────────────────

def _require_superadmin(actor) -> None:
    wa._require_admin(actor)
    if actor.account_profile.internal_role != 'superadmin':
        raise _fail('actor_not_authorized', 'Solo superadmin puede vincular WhatsApp.')


BUSINESS_LINK_ROLES = frozenset({'owner', 'admin'})
BUSINESS_LINK_PERMISSION = 'manage_agent_channels'


def require_business_link_actor(actor, business) -> None:
    """PROD-14: owner/admin con membership ACTIVA en el propio comercio y el
    permiso efectivo `manage_agent_channels` (no asignable por persona). Se
    revalida en el servicio aunque la vista ya lo exija."""
    from apps.accounts.models import Membership
    from apps.accounts.service_permissions import membership_effective_permissions, membership_is_usable

    business_id = getattr(business, 'pk', None)
    if actor is None or not getattr(actor, 'is_active', False) or business_id is None:
        raise _fail('actor_not_authorized', 'Solo owner o admin del comercio puede conectar WhatsApp.')
    membership = (
        Membership.objects.select_related('business')
        .filter(user=actor, business_id=business_id, status=Membership.Status.ACTIVE, role__in=BUSINESS_LINK_ROLES)
        .first()
    )
    if membership is None or not membership_is_usable(membership, user=actor, business=membership.business):
        raise _fail('actor_not_authorized', 'Solo owner o admin del comercio puede conectar WhatsApp.')
    if not membership_effective_permissions(membership, user=actor, business=membership.business).get(
        BUSINESS_LINK_PERMISSION, False,
    ):
        raise _fail('actor_not_authorized', 'Solo owner o admin del comercio puede conectar WhatsApp.')


def require_link_actor(actor, business, source: str) -> None:
    """Regla única de actor de las operaciones de canal según el origen."""
    if source == SOURCE_EMBEDDED_SIGNUP:
        require_business_link_actor(actor, business)
        return
    _require_superadmin(actor)


def _clean_reason(reason) -> str:
    reason = reason.strip() if isinstance(reason, str) else ''
    if not reason or len(reason) > REASON_MAX_LENGTH:
        raise _fail('invalid_reason', f'Debe indicar un motivo (1 a {REASON_MAX_LENGTH} caracteres).')
    return reason


def _eligible_business(business: Business) -> Business:
    """Re-resuelve por id: nunca confía en el estado del objeto recibido."""
    resolved = admin_reception_business(getattr(business, 'pk', None)) if business is not None else None
    if resolved is None:
        raise _fail('client_not_eligible', 'Cliente HQ con Recepcionista IA no cancelada requerido.')
    return resolved


def _shared_instance() -> AgentInstance:
    external_id = getattr(settings, 'WHATSAPP_LINK_AGENT_INSTANCE_ID', '')
    if not external_id:
        raise _fail('agent_instance_not_configured', 'Instancia compartida del agente no configurada.')
    instance = AgentInstance.objects.filter(external_id=external_id).first()
    if instance is None or not instance.is_enabled:
        raise _fail('agent_instance_unavailable', 'Instancia compartida del agente inexistente o deshabilitada.')
    return instance


def _require_serves(instance: AgentInstance, business: Business) -> None:
    """Instancia dedicada a otro negocio: nunca vincula (no revela cuál)."""
    try:
        scope.require_instance_serves(instance, business.pk)
    except scope.AgentInstanceScopeError as exc:
        raise _fail(exc.code, str(exc)) from exc


def _active_channel(phone_number_id: str, *, lock: bool = False) -> AgentChannel | None:
    qs = AgentChannel.objects.filter(
        provider=AgentChannel.Provider.WHATSAPP_CLOUD, phone_number_id=phone_number_id, is_active=True,
    )
    if lock:
        qs = qs.select_for_update(of=('self',))
    return qs.select_related('whatsapp_authorization').first()


def _require_no_history(phone_number_id: str, channel: AgentChannel | None, business: Business) -> None:
    """PROD-10C3B: un número con canales históricos (desactivados) no se vuelve
    a vincular por esta vía, para ningún comercio: ni reasignación implícita
    a otro negocio, ni una conexión nueva que eluda una desactivación o una
    revocación. La recuperación será una operación explícita futura.

    PROD-14 PR 3: única excepción, el MISMO comercio que desconectó el número
    por su cuenta (desconexión voluntaria registrada): puede volver a
    conectarlo. Basta un solo canal histórico de otro comercio o desactivado
    por el equipo (restricción) para que siga bloqueado."""
    if channel is not None:
        return
    history = AgentChannel.objects.filter(
        provider=AgentChannel.Provider.WHATSAPP_CLOUD, phone_number_id=phone_number_id, is_active=False,
    )
    if not history.exists():
        return
    blocking = history.exclude(business_id=business.pk) | history.filter(business_id=business.pk, disconnection__isnull=True)
    if blocking.exists():
        raise _fail('phone_number_unavailable', 'El número ya está vinculado y no puede vincularse acá.')


def _check_existing(channel: AgentChannel | None, *, business: Business, instance: AgentInstance,
                    waba_id: str, now: dt.datetime) -> None:
    """Conflictos con un canal activo del mismo número. Nunca revela el otro negocio."""
    if channel is None:
        return
    if channel.business_id != business.pk:
        raise _fail('phone_number_unavailable', 'El número ya está vinculado y no puede vincularse acá.')
    if channel.agent_instance_id != instance.pk:
        raise _fail('channel_agent_instance_mismatch', 'El canal existente usa otra instancia del agente.')
    if channel.waba_id and channel.waba_id != waba_id:
        raise _fail('channel_waba_mismatch', 'El canal existente está vinculado a otra WABA.')
    authorization = channel.whatsapp_authorization
    if authorization is None:
        return  # canal sin credencial (alta previa por shell): se completa
    if authorization.is_platform or wa.channel_credential_problem(channel, now) is not None:
        # Plataforma, revocada, inválida o vencida: reemplazarla es rotación
        # o reasignación, reservadas a servicios posteriores.
        raise _fail('channel_credential_conflict', 'El canal ya tiene otra credencial; no se reemplaza acá.')


def _effective_expiry(verification: WhatsAppResourceVerification) -> dt.datetime | None:
    """Vencimiento efectivo en el único campo existente (`expires_at`).

    El token deja de servir cuando vence él o su acceso a datos: se guarda el
    menor de ambos (None solo si Meta no informó ninguno). Así la regla local
    existente (`channel_credential_problem`) bloquea la entrega a tiempo.
    """
    dates = [d for d in (verification.token.expires_at, verification.token.data_access_expires_at) if d]
    return min(dates) if dates else None


# ── Aislamiento por WABA (PROD-14) ───────────────────────────────────────────

# Definidos en `whatsapp_authorizations` (los usa también `_associate_channel`).
WABA_SHARED = wa.WABA_SHARED
SIGNUP_IN_PROGRESS = wa.SIGNUP_IN_PROGRESS
lock_waba = wa.lock_waba
require_waba_isolation = wa.require_waba_isolation


def _integrity_failure(exc: IntegrityError):
    return _fail('phone_number_unavailable', 'El número ya está vinculado y no puede vincularse acá.')


# ── Evidencia ────────────────────────────────────────────────────────────────

def _iso(value: dt.datetime | None) -> str | None:
    return value.isoformat() if value else None


def _evidence(verification: WhatsAppResourceVerification, *, phone_number_id: str,
              authorization: WhatsAppAuthorization, source: str | None, operation: str = 'link',
              subscription=None, onboarding_mode: str | None = None) -> dict:
    """`subscription` (10C2): la confirmación leída después de suscribir, si la hubo."""
    phone, token = verification.phone_number, verification.token
    subscription = subscription or verification.subscription
    return {
        'version': EVIDENCE_VERSION,
        'result': wa.EVIDENCE_VERIFIED,
        'operation': operation,
        'verified_at': _iso(verification.verified_at),
        'source': source,
        # Ligadura: si cambia cualquiera, la evidencia deja de valer.
        'authorization_id': str(authorization.pk),
        'authorization_updated_at': _iso(authorization.updated_at),
        'waba_id': verification.waba_id,
        'phone_number_id': phone_number_id,
        'app_subscribed': subscription.app_subscribed,
        'override_callback_configured': subscription.override_callback_configured,
        'phone': {
            'display_phone_number': phone.display_phone_number,
            'verified_name': phone.verified_name,
            'code_verification_status': phone.code_verification_status,
            'quality_rating': phone.quality_rating,
            'platform_type': phone.platform_type,
        },
        'token': {
            'type': token.token_type,
            'scope_coverage': dict(sorted(token.scope_coverage.items())),
            'expires_at': _iso(token.expires_at),
            'data_access_expires_at': _iso(token.data_access_expires_at),
        },
        'legal_ownership_verified': False,
        # PROD-14: solo Embedded Signup lo informa (modo leído de Meta, nunca del navegador).
        **({'onboarding_mode': onboarding_mode} if onboarding_mode else {}),
    }


# ── Operación ────────────────────────────────────────────────────────────────

def _same_token(authorization: WhatsAppAuthorization, token: str) -> bool:
    try:
        stored = authorization.get_token()
    except AgentSecretEncryptionError:
        raise _fail('whatsapp_credential_unreadable', 'No se pudo leer la credencial guardada.') from None
    return hmac.compare_digest(stored.encode(), token.encode())


def _locked_existing(phone_number_id: str) -> AgentChannel | None:
    """Canal activo bloqueado respetando el orden autorización → canal."""
    current = _active_channel(phone_number_id)
    if current is None or current.whatsapp_authorization_id is None:
        return _active_channel(phone_number_id, lock=True)
    wa._locked_authorization(current.whatsapp_authorization_id)
    locked = _active_channel(phone_number_id, lock=True)
    if locked is None or locked.pk != current.pk or locked.whatsapp_authorization_id != current.whatsapp_authorization_id:
        raise _fail('channel_changed_concurrently', 'El canal cambió durante la vinculación; reintentar.')
    return locked


def _attention_enabled(business: Business, *, lock: bool = False) -> bool:
    qs = ReceptionistConfig.objects.filter(business=business)
    if lock:
        qs = qs.select_for_update()
    return bool(qs.values_list('automatic_attention_enabled', flat=True).first())


_PAUSE_REQUIRED = (
    'automatic_attention_must_be_paused',
    'Pausá la atención automática del comercio antes de vincular un número nuevo.',
)


def _makes_operational(channel: AgentChannel | None) -> bool:
    """Alta de canal o primera credencial de uno existente: queda atendible."""
    return channel is None or channel.whatsapp_authorization_id is None


def _require_paused_attention(business: Business, channel: AgentChannel | None) -> None:
    """PROD-10C1: no se suma un número operativo con la atención automática encendida.

    Nunca la pausa: lo decide el operador con el control existente (09C3). Una
    repetición equivalente sobre un canal ya operativo no la exige.
    """
    if _makes_operational(channel) and _attention_enabled(business):
        raise _fail(*_PAUSE_REQUIRED)


def _require_cloud_api(verification: WhatsAppResourceVerification) -> None:
    if verification.phone_number.platform_type != REQUIRED_PLATFORM_TYPE:
        raise _fail('phone_platform_not_supported', 'El número no opera con WhatsApp Cloud API.')


def link_whatsapp_channel(
    *, business: Business, waba_id: str, phone_number_id: str, token: str, actor, reason: str, source: str,
    session=None, onboarding_mode: str | None = None,
) -> WhatsAppChannelLink:
    """Vincula WABA + número verificados en Meta a `business`. Ver docstring del módulo.

    Errores: `WhatsAppAuthorizationError` (locales y conflictos) o
    `MetaGraphError` (verificación, ya normalizado; `transient` indica si
    conviene reintentar). Nunca escribe ante una verificación inválida.
    `session` es solo para tests (sesión HTTP simulada).

    PROD-14: `onboarding_mode` solo lo informa Embedded Signup; con ese origen
    la verificación exige alcance explícito sobre la WABA (`target_ids`).
    """
    if source == SOURCE_EMBEDDED_SIGNUP:
        require_business_link_actor(actor, business)
    else:
        _require_superadmin(actor)
        if source not in LINK_SOURCES:
            raise _fail('invalid_source', 'Origen inválido: assisted o embedded_signup.')
        if onboarding_mode is not None:
            raise _fail('invalid_source', 'La vía asistida no admite estos parámetros.')
    reason = _clean_reason(reason)
    wa._validate_token(token)
    business = _eligible_business(business)
    instance = _shared_instance()
    # Falla rápido, antes de llamar a Meta (todo se revalida bajo lock).
    _require_serves(instance, business)
    existing = _active_channel(phone_number_id) if isinstance(phone_number_id, str) else None
    _check_existing(existing, business=business, instance=instance, waba_id=waba_id, now=timezone.now())
    if isinstance(phone_number_id, str):
        _require_no_history(phone_number_id, existing, business)
    _require_paused_attention(business, existing)

    verification = verify_whatsapp_resources(
        token=token, waba_id=waba_id, phone_number_id=phone_number_id, session=session,
        require_explicit_scope=source == SOURCE_EMBEDDED_SIGNUP,
    )
    _require_cloud_api(verification)
    waba_id = verification.waba_id
    phone_number_id = verification.phone_number.phone_number_id
    expires_at = _effective_expiry(verification)

    try:
        with transaction.atomic():
            # NO KEY UPDATE: serializa vinculaciones (y espera a quien tenga el
            # Business FOR UPDATE) sin bloquear los FOR KEY SHARE de las FK. El
            # PATCH de atención bloquea la config y luego inserta su auditoría
            # (FK a Business): con FOR UPDATE acá eso era un deadlock.
            Business.objects.select_for_update(no_key=True).filter(pk=business.pk).first()
            business = _eligible_business(business)
            # Lock Business → config (el de authorize y la cancelación): un
            # PATCH que habilite la atención espera o ya se ve acá.
            attention = _attention_enabled(business, lock=True)
            if _shared_instance().pk != instance.pk:
                raise _fail('agent_instance_unavailable', 'La instancia compartida cambió; reintentar.')
            # Lock Business → config → instancia: un cambio de alcance concurrente
            # espera a esta alta o ya se ve acá (ver agent_instance_scope).
            instance = scope.lock_instance_for_channel(instance.pk)
            _require_serves(instance, business)
            # PROD-14: Business → config → instancia → WABA → autorización → canal.
            lock_waba(waba_id)
            require_waba_isolation(
                business, waba_id, {phone_number_id, *verification.waba_phone_number_ids},
                strict=source == SOURCE_EMBEDDED_SIGNUP,
            )
            now = timezone.now()
            if expires_at is not None and expires_at <= now:
                raise _fail('whatsapp_authorization_expired', 'La autorización venció durante la vinculación.')
            channel = _locked_existing(phone_number_id)
            _check_existing(channel, business=business, instance=instance, waba_id=waba_id, now=now)
            _require_no_history(phone_number_id, channel, business)
            if attention and _makes_operational(channel):
                raise _fail(*_PAUSE_REQUIRED)

            created_channel = channel is None
            if created_channel:
                channel = AgentChannel(
                    provider=AgentChannel.Provider.WHATSAPP_CLOUD, phone_number_id=phone_number_id,
                    agent_instance=instance, business=business,
                )
                channel.save()

            authorization = channel.whatsapp_authorization
            created_authorization = authorization is None
            if created_authorization:
                # Embedded Signup: el actor ya se autorizó arriba según el origen.
                create = wa.create_whatsapp_authorization if source == SOURCE_ASSISTED else wa._create_authorization
                associate = wa.associate_channel if source == SOURCE_ASSISTED else wa._associate_channel
                authorization = create(token=token, actor=actor, owner_business=business, expires_at=expires_at)
                channel = associate(
                    channel_id=channel.pk, authorization_id=authorization.pk, waba_id=waba_id, actor=actor,
                )
            elif not _same_token(authorization, token):
                raise _fail(
                    'channel_credential_conflict',
                    'El canal ya tiene otra credencial; reemplazarla es una rotación explícita.',
                )

            evidence = _evidence(
                verification, phone_number_id=phone_number_id, authorization=authorization, source=source,
                onboarding_mode=onboarding_mode,
            )
            channel.meta_verification = evidence
            channel.save(update_fields=['meta_verification'])
            outcome = OUTCOME_LINKED if created_authorization else OUTCOME_ALREADY_LINKED
            record_platform_action(
                action='WHATSAPP_CHANNEL_LINKED', actor=actor, business=business,
                entity_type='agent_channel', entity_id=str(channel.pk),
                details={
                    'outcome': outcome,
                    'source': source,
                    'reason': reason,
                    'agent_instance': instance.external_id,
                    'waba_id': waba_id,
                    'phone_number_id': phone_number_id,
                    'authorization_id': str(authorization.pk),
                    'created_channel': created_channel,
                    'created_authorization': created_authorization,
                    'expires_at': _iso(authorization.expires_at),
                    'verified_at': evidence['verified_at'],
                    'app_subscribed': evidence['app_subscribed'],
                    'scope_coverage': evidence['token']['scope_coverage'],
                    'automatic_attention_enabled': attention,
                    'legal_ownership_verified': False,
                },
            )
    except IntegrityError as exc:
        # Carrera con otro alta del mismo número (constraint de pnid activo
        # único): todo se revirtió; no se revela con quién.
        raise _integrity_failure(exc) from None

    logger.info(
        'whatsapp_link ok business_id=%s channel_id=%s outcome=%s source=%s',
        business.pk, channel.pk, outcome, source,
    )
    return WhatsAppChannelLink(
        channel=channel, authorization_id=str(authorization.pk), outcome=outcome,
        created_channel=created_channel, created_authorization=created_authorization,
        verification=evidence, automatic_attention_enabled=attention,
    )
