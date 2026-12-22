"""Autorizaciones de WhatsApp (Meta) por conexión — PROD-04B.

Único camino de escritura y de resolución de `WhatsAppAuthorization`:
creación, asociación explícita a canales, rotación, revocación local y
resolución interna del token vigente de un canal.

Reglas:
- Solo administración interna: el actor es personal de plataforma con rol
  `superadmin` u `operations` (no hay endpoints ni frontend en este slice).
- Una autorización con dueño solo sirve a canales de ese Business; las de
  plataforma (sin dueño) requieren `platform=True` explícito al crearse.
- El token se recibe ya leído de stdin/env por el llamador, se cifra con
  `crypto.py` y nunca vuelve a salir salvo por `resolve_channel_access_token`.
- Auditoría estricta (`record_platform_action`) en la misma transacción, con
  metadatos únicamente: si falla, la operación se revierte.
- Lock order: autorización y luego canal, en todas las operaciones.
- Revocar o rotar es LOCAL: no invalida el token ante Meta (no hay llamadas
  a Meta). La auditoría lo deja explícito (`meta_revocation`).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import re
from dataclasses import dataclass

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import AccessAuditLog
from apps.accounts.platform_audit import record_platform_action
from apps.business.models import Business

from .. import errors
from ..crypto import AgentSecretEncryptionError
from ..models import (
    WABA_ID_REGEX, AgentChannel, AgentInstance, WhatsAppAuthorization, WhatsAppEmbeddedSignup, embedded_signup_claim,
    lock_waba, ycloud_exclusivity_conflict,
)
from .receiver import resolve_channel_by_phone

logger = logging.getLogger('apps.leads.receiver')

ADMIN_ROLES = frozenset({'superadmin', 'operations'})
TOKEN_MIN_LENGTH = 20
TOKEN_MAX_LENGTH = 4096
_TOKEN_RE = re.compile(r'^[\x21-\x7e]+$')  # ASCII visible, sin espacios
_WABA_RE = re.compile(WABA_ID_REGEX)
META_REVOCATION_NOT_PERFORMED = 'not_performed'


class WhatsAppAuthorizationError(Exception):
    """Error de dominio con código técnico; el mensaje nunca incluye el token."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _fail(code: str, message: str) -> WhatsAppAuthorizationError:
    return WhatsAppAuthorizationError(code, message)


# ── Aislamiento por WABA (PROD-14) ───────────────────────────────────────────
# Vive en esta capa porque `_associate_channel` (la única vía que escribe
# `waba_id` en un canal) la usa; `whatsapp_link` la reexporta.

WABA_SHARED = ('waba_shared_with_other_client', 'La WABA alcanza canales que no son de este cliente.')
SIGNUP_IN_PROGRESS = ('signup_in_progress', 'Hay otra conexión en curso para este número o esta WABA; reintentar luego.')
YCLOUD_CONNECTION_ACTIVE = (
    'ycloud_connection_active', 'La WABA o el número están vinculados por una conexión YCloud activa.',
)


def require_waba_isolation(business, waba_id: str, phone_ids, *, strict: bool = True) -> None:
    """Bajo `lock_waba`. Sin revelar con quién se comparte.

    Siempre (todas las vías): nada que otro comercio haya vinculado o esté
    vinculando por Embedded Signup. `strict` (Embedded Signup): además, ningún
    canal activo ajeno sobre la WABA o sus números, aunque sea asistido."""
    business_id = getattr(business, 'pk', business)
    phone_ids = {p for p in phone_ids if p}
    if strict:
        reach = (Q(waba_id=waba_id) if waba_id else Q(pk__in=[])) | (
            Q(phone_number_id__in=phone_ids) if phone_ids else Q(pk__in=[])
        )
        if AgentChannel.objects.filter(is_active=True).exclude(business_id=business_id).filter(reach).exists():
            raise _fail(*WABA_SHARED)
    claim = embedded_signup_claim(business_id, waba_id, phone_ids)
    if claim == 'waba_shared':
        raise _fail(*WABA_SHARED)
    if claim == 'signup_in_progress':
        raise _fail(*SIGNUP_IN_PROGRESS)
    # YC-1: exclusión mutua con conexiones YCloud dedicadas, para TODAS las
    # vías de Meta (asistida, Embedded Signup, `associate_channel`,
    # `provision_agent`), del mismo comercio o de otro. La WABA de plataforma
    # compartida entre canales de Meta no cambia.
    if ycloud_exclusivity_conflict(waba_id, phone_ids, provider=AgentChannel.Provider.WHATSAPP_CLOUD) is not None:
        raise _fail(*YCLOUD_CONNECTION_ACTIVE)


def _require_admin(actor) -> None:
    profile = getattr(actor, 'account_profile', None)
    if (
        actor is None or not getattr(actor, 'is_active', False) or profile is None
        or not profile.is_platform_staff or profile.internal_role not in ADMIN_ROLES
    ):
        raise _fail('actor_not_authorized', 'Solo personal de plataforma (superadmin/operations).')


def _validate_token(token) -> None:
    if not isinstance(token, str) or not (TOKEN_MIN_LENGTH <= len(token) <= TOKEN_MAX_LENGTH):
        raise _fail('invalid_token', f'Token inválido: entre {TOKEN_MIN_LENGTH} y {TOKEN_MAX_LENGTH} caracteres.')
    if not _TOKEN_RE.fullmatch(token):
        raise _fail('invalid_token', 'Token inválido: solo caracteres visibles, sin espacios.')


def _validate_expiry(expires_at: dt.datetime | None) -> None:
    if expires_at is None:
        return
    if timezone.is_naive(expires_at):
        raise _fail('invalid_expires_at', 'expires_at debe tener zona horaria.')
    if expires_at <= timezone.now():
        raise _fail('invalid_expires_at', 'expires_at debe ser futuro.')


def _is_expired(authorization: WhatsAppAuthorization, now: dt.datetime) -> bool:
    return authorization.expires_at is not None and authorization.expires_at <= now


def _audit(action: str, *, authorization: WhatsAppAuthorization, actor, business=None, **details) -> None:
    channels = list(
        AgentChannel.objects.filter(whatsapp_authorization=authorization)
        .order_by('created_at').values('id', 'business_id')
    )
    scope = 'platform' if authorization.is_platform else 'business'
    record_platform_action(
        action=action, actor=actor,
        business=business if business is not None else authorization.owner_business,
        # Sin Business solo una autorización de plataforma, y explícitamente.
        platform_scope=business is None and authorization.is_platform,
        entity_type='whatsapp_authorization', entity_id=str(authorization.pk),
        details={
            'scope': scope,
            'status': authorization.status,
            'expires_at': authorization.expires_at.isoformat() if authorization.expires_at else None,
            'channel_ids': [str(c['id']) for c in channels],
            'business_ids': sorted({c['business_id'] for c in channels}),
            **details,
        },
    )


def _locked_authorization(authorization_id) -> WhatsAppAuthorization:
    authorization = WhatsAppAuthorization.objects.select_for_update().filter(pk=authorization_id).first()
    if authorization is None:
        raise _fail('whatsapp_authorization_not_found', 'Autorización inexistente.')
    return authorization


def create_whatsapp_authorization(
    *, token: str, actor, owner_business: Business | None = None, platform: bool = False,
    expires_at: dt.datetime | None = None,
) -> WhatsAppAuthorization:
    """Crea una autorización activa. Sin dueño solo con `platform=True`."""
    _require_admin(actor)
    return _create_authorization(
        token=token, actor=actor, owner_business=owner_business, platform=platform, expires_at=expires_at,
    )


def _create_authorization(
    *, token: str, actor, owner_business: Business | None = None, platform: bool = False,
    expires_at: dt.datetime | None = None,
) -> WhatsAppAuthorization:
    """Cuerpo de `create_whatsapp_authorization` SIN control de actor.

    PROD-14: solo para `whatsapp_link`, que ya autorizó al actor según el
    origen (superadmin para la vía asistida; owner/admin del comercio para
    Embedded Signup). Nunca crea autorizaciones de plataforma por esa vía.
    """
    if (owner_business is None) != platform:
        raise _fail(
            'invalid_owner', 'Indicar un Business dueño, o platform=True sin dueño (excepcional).',
        )
    _validate_token(token)
    _validate_expiry(expires_at)
    with transaction.atomic():
        authorization = WhatsAppAuthorization(owner_business=owner_business, expires_at=expires_at)
        authorization.set_token(token)
        authorization.save()
        _audit('WHATSAPP_AUTHORIZATION_CREATED', authorization=authorization, actor=actor)
    return authorization


def associate_channel(*, channel_id, authorization_id, waba_id: str, actor) -> AgentChannel:
    """Asocia explícitamente un canal activo a una autorización vigente.

    Reasignar a otra autorización es la misma operación (queda auditada).
    """
    _require_admin(actor)
    return _associate_channel(channel_id=channel_id, authorization_id=authorization_id, waba_id=waba_id, actor=actor)


def _associate_channel(*, channel_id, authorization_id, waba_id: str, actor) -> AgentChannel:
    """Cuerpo de `associate_channel` SIN control de actor (PROD-14, ver `_create_authorization`)."""
    if not isinstance(waba_id, str) or not _WABA_RE.fullmatch(waba_id):
        raise _fail('invalid_waba_id', 'waba_id inválido: solo dígitos, 1 a 32.')
    with transaction.atomic():
        # PROD-14: el lock de la WABA primero (mismo orden que la vinculación).
        lock_waba(waba_id)
        authorization = _locked_authorization(authorization_id)
        channel = AgentChannel.objects.select_for_update().filter(pk=channel_id).first()
        if channel is None or not channel.is_active:
            raise _fail('channel_not_active', 'Canal inexistente o inactivo.')
        if authorization.status != WhatsAppAuthorization.Status.ACTIVE or _is_expired(authorization, timezone.now()):
            raise _fail('whatsapp_authorization_unusable', 'Solo se asocian autorizaciones activas y vigentes.')
        if not authorization.is_platform and authorization.owner_business_id != channel.business_id:
            raise _fail('whatsapp_authorization_owner_mismatch', 'La autorización pertenece a otro negocio.')
        previous = channel.whatsapp_authorization_id
        if previous == authorization.pk and channel.waba_id == waba_id:
            return channel
        # PROD-14: regla mínima para toda asociación (provision_agent incluido).
        require_waba_isolation(channel.business_id, waba_id, {channel.phone_number_id}, strict=False)
        channel.whatsapp_authorization = authorization
        channel.waba_id = waba_id
        channel.save(update_fields=['whatsapp_authorization', 'waba_id'])
        _audit(
            'WHATSAPP_AUTHORIZATION_LINKED', authorization=authorization, actor=actor, business=channel.business,
            channel_id=str(channel.pk), previous_authorization_id=str(previous) if previous else None,
        )
    return channel


def rotate_whatsapp_authorization(
    *, authorization_id, token: str, actor, expires_at: dt.datetime | None = None,
) -> WhatsAppAuthorization:
    """Reemplaza el token en la misma fila (los canales siguen asociados).

    Una revocada no se rota: se crea otra. Una inválida o vencida vuelve a
    `active` con el token nuevo. El token anterior sigue válido ante Meta
    hasta que se revoque allá.
    """
    _require_admin(actor)
    _validate_token(token)
    _validate_expiry(expires_at)
    with transaction.atomic():
        authorization = _locked_authorization(authorization_id)
        if authorization.status == WhatsAppAuthorization.Status.REVOKED:
            raise _fail('whatsapp_authorization_revoked', 'Autorización revocada: crear una nueva.')
        previous_status = authorization.status
        authorization.set_token(token)
        authorization.status = WhatsAppAuthorization.Status.ACTIVE
        authorization.expires_at = expires_at
        authorization.save(update_fields=['encrypted_access_token', 'status', 'expires_at', 'updated_at'])
        _audit(
            'WHATSAPP_AUTHORIZATION_ROTATED', authorization=authorization, actor=actor,
            previous_status=previous_status, meta_revocation=META_REVOCATION_NOT_PERFORMED,
        )
    return authorization


def revoke_whatsapp_authorization(*, authorization_id, actor, reason: str | None = None) -> WhatsAppAuthorization:
    """Revocación LOCAL: deja de resolverse para todos sus canales. Idempotente.

    `reason` (PROD-10C3B): motivo del superadmin, solo en la auditoría.
    """
    _require_admin(actor)
    with transaction.atomic():
        authorization = _locked_authorization(authorization_id)
        if authorization.status == WhatsAppAuthorization.Status.REVOKED:
            return authorization
        previous_status = authorization.status
        authorization.status = WhatsAppAuthorization.Status.REVOKED
        authorization.revoked_at = timezone.now()
        authorization.save(update_fields=['status', 'revoked_at', 'updated_at'])
        _audit(
            'WHATSAPP_AUTHORIZATION_REVOKED', authorization=authorization, actor=actor,
            previous_status=previous_status, meta_revocation=META_REVOCATION_NOT_PERFORMED,
            **({'reason': reason} if reason is not None else {}),
        )
    return authorization


@dataclass(frozen=True)
class ChannelWhatsAppCredential:
    channel: AgentChannel
    access_token: str
    expires_at: dt.datetime | None

    def __repr__(self) -> str:  # nunca el token
        return f'<ChannelWhatsAppCredential channel={self.channel.pk}>'


_CREDENTIAL_PROBLEMS = {
    'channel_not_active': 'Canal inexistente o inactivo.',
    'whatsapp_authorization_missing': 'El canal no tiene autorización de WhatsApp.',
    'whatsapp_authorization_owner_mismatch': 'La autorización pertenece a otro negocio.',
    'whatsapp_authorization_revoked': 'Autorización revocada.',
    'whatsapp_authorization_invalid': 'Autorización rechazada por Meta.',
    'whatsapp_authorization_expired': 'Autorización vencida.',
    'whatsapp_waba_missing': 'El canal no tiene WABA asociada.',
}


def channel_credential_problem(channel: AgentChannel | None, now: dt.datetime) -> str | None:
    """Primera regla local que impide entregar la credencial de un canal, o `None`.

    Pura: usa solo metadatos ya cargados (`channel.whatsapp_authorization`),
    nunca descifra ni consulta a Meta. Es la regla única de
    `resolve_channel_whatsapp_credential` y del estado de Platform Admin.
    """
    if channel is None or not channel.is_active:
        return 'channel_not_active'
    if channel.provider == AgentChannel.Provider.YCLOUD:
        # YC-1: credenciales propias (YCloudConnection), nunca una autorización de Meta.
        from . import ycloud_connections as yc

        return yc.credential_problem(channel)
    authorization = channel.whatsapp_authorization
    if authorization is None:
        return 'whatsapp_authorization_missing'
    if not authorization.is_platform and authorization.owner_business_id != channel.business_id:
        return 'whatsapp_authorization_owner_mismatch'
    if authorization.status == WhatsAppAuthorization.Status.REVOKED:
        return 'whatsapp_authorization_revoked'
    if authorization.status == WhatsAppAuthorization.Status.INVALID:
        return 'whatsapp_authorization_invalid'
    if _is_expired(authorization, now):
        return 'whatsapp_authorization_expired'
    if not channel.waba_id:
        return 'whatsapp_waba_missing'
    return None


# PROD-10B2: evidencia de verificación en Meta (la escribe
# `whatsapp_link.link_whatsapp_channel`). Vive acá para que la lectura de
# Platform Admin y la vinculación usen la misma regla sin import circular.
EVIDENCE_VERSION = 1
# PROD-10C2: una reverificación con negativa definitiva confirmada reemplaza
# la evidencia por un registro `result=rejected` (nunca vigente).
EVIDENCE_VERIFIED = 'verified'
EVIDENCE_REJECTED = 'rejected'


def channel_meta_verification(channel: AgentChannel | None, now: dt.datetime | None = None) -> dict | None:
    """Evidencia vigente del canal, o `None` si ya no corresponde.

    Pura (sin consultas extra si `whatsapp_authorization` viene cargada). Se
    descarta si el canal no entregaría hoy su credencial
    (`channel_credential_problem`), o si cambió la autorización, su versión
    (rotación, revocación o invalidación tocan `updated_at`), la WABA o el
    número. Aun vigente es histórica: `verified_at` dice cuándo se observó,
    no que la conexión funcione ahora.
    """
    if channel is None or not channel.meta_verification:
        return None
    if channel_credential_problem(channel, now or timezone.now()) is not None:
        return None
    evidence, authorization = channel.meta_verification, channel.whatsapp_authorization
    try:
        bound_updated_at = dt.datetime.fromisoformat(evidence.get('authorization_updated_at') or '')
    except (TypeError, ValueError):
        return None
    if (
        evidence.get('version') != EVIDENCE_VERSION
        or evidence.get('result', EVIDENCE_VERIFIED) != EVIDENCE_VERIFIED
        or evidence.get('authorization_id') != str(authorization.pk)
        or bound_updated_at != authorization.updated_at
        or evidence.get('waba_id') != channel.waba_id
        or evidence.get('phone_number_id') != channel.phone_number_id
    ):
        return None
    return evidence


def resolve_channel_whatsapp_credential(channel_id) -> ChannelWhatsAppCredential:
    """Credencial vigente de un canal: canal + token + vencimiento.

    Fail-closed: canal inactivo, sin autorización o sin WABA, revocada,
    inválida, vencida o de otro negocio ⇒ error; nunca un token. Un fallo de
    descifrado propaga `AgentSecretEncryptionError` (sin fallback a texto
    plano). Solo lectura: una sola consulta, sin locks ni escrituras.
    """
    channel = (
        AgentChannel.objects.select_related('whatsapp_authorization')
        .filter(pk=channel_id).first()
    )
    problem = channel_credential_problem(channel, timezone.now())
    if problem is not None:
        raise _fail(problem, _CREDENTIAL_PROBLEMS[problem])
    authorization = channel.whatsapp_authorization
    return ChannelWhatsAppCredential(
        channel=channel, access_token=authorization.get_token(), expires_at=authorization.expires_at,
    )


def resolve_channel_access_token(channel_id) -> str:
    """Token vigente de un canal (uso interno). Ver `resolve_channel_whatsapp_credential`."""
    return resolve_channel_whatsapp_credential(channel_id).access_token


# PROD-04C: contrato de entrega al agente. Sube solo ante cambios
# incompatibles de forma. PROD-14 PR 3.1: v2 agrega `connection_ref` (el
# agente valida las claves exactas, así que no es aditivo para él: el agente
# acepta v1 y v2 y se despliega ANTES que este cambio).
AGENT_WHATSAPP_CREDENTIAL_CONTRACT_VERSION = 2


def connection_ref(channel: AgentChannel | None) -> str | None:
    """PROD-14 PR 3.1: identidad y generación de la conexión autorizada de un
    canal. Deriva de (canal, autorización): cambia con cada vinculación (una
    reconexión crea un canal nuevo) y con cada cambio de autorización del
    canal; no cambia al rotar el token de la misma autorización. Opaca (sha256
    hex, 64): no expone ids internos ni secretos y Mi Rubro la recalcula para
    comparar. `None` si el canal no tiene autorización."""
    if channel is not None and channel.provider == AgentChannel.Provider.YCLOUD:
        # YC-1: deriva de (conexión YCloud, generación de credenciales).
        from . import ycloud_connections as yc

        return yc.connection_ref(channel)
    if channel is None or channel.whatsapp_authorization_id is None:
        return None
    raw = f'mirubro-whatsapp-connection:v1:{channel.pk}:{channel.whatsapp_authorization_id}'
    return hashlib.sha256(raw.encode('ascii')).hexdigest()


CONNECTION_ORIGIN_EMBEDDED_SIGNUP = 'embedded_signup'
CONNECTION_ORIGIN_ASSISTED = 'assisted'
CONNECTION_ORIGIN_YCLOUD = 'ycloud_coexistence'


def is_embedded_signup_channel(channel: AgentChannel | None) -> bool:
    """PROD-14 PR 3.1: ¿el canal se vinculó por Embedded Signup? Evidencia de
    la vinculación o un alta vinculada/completada que lo apunta."""
    if channel is None:
        return False
    evidence = channel.meta_verification if isinstance(channel.meta_verification, dict) else {}
    return evidence.get('source') == CONNECTION_ORIGIN_EMBEDDED_SIGNUP or channel.embedded_signups.filter(
        status__in=WhatsAppEmbeddedSignup.LINKED,
    ).exists()


def connection_origin(channel: AgentChannel | None) -> str:
    """PROD-14 PR 3.1: origen de la conexión, para la regla de mensajes sin
    `connection_ref` (anteriores a 3.1): en una conexión de Embedded Signup no
    se puede demostrar que sea la misma con la que se escribieron."""
    if channel is not None and channel.provider == AgentChannel.Provider.YCLOUD:
        return CONNECTION_ORIGIN_YCLOUD
    return CONNECTION_ORIGIN_EMBEDDED_SIGNUP if is_embedded_signup_channel(channel) else CONNECTION_ORIGIN_ASSISTED


def agent_whatsapp_credential(agent_instance: AgentInstance, *, phone_number_id: str) -> dict:
    """Payload del GET HMAC del agente. Solo lectura: no crea ni modifica nada.

    El Business sale del canal activo de la instancia autenticada
    (`resolve_channel_by_phone`). Entregar la credencial no autoriza IA ni el
    envío de mensajes, ni prueba permisos reales ante Meta: es solo el token
    que Mi Rubro tiene guardado para este canal.
    """
    channel = resolve_channel_by_phone(agent_instance, phone_number_id)
    if channel.provider != AgentChannel.Provider.WHATSAPP_CLOUD:
        # YC-1: el contrato v1/v2 es solo de Meta; un consumidor v2 nunca recibe
        # (ni interpreta como Meta) una credencial de otro proveedor.
        raise errors.AgentApiError(403, 'credential_contract_unsupported', 'Este canal requiere el contrato v3.')
    try:
        credential = resolve_channel_whatsapp_credential(channel.pk)
    except WhatsAppAuthorizationError as exc:
        if exc.code == 'channel_not_active':
            raise errors.channel_disabled()
        # PROD-12D: el agente pidió operar un canal activo de su instancia y
        # Mi Rubro se lo negó: queda visible en Platform Admin.
        record_credential_refusal(channel, exc.code)
        raise errors.AgentApiError(403, exc.code, 'Credencial de WhatsApp no disponible para este canal.')
    except AgentSecretEncryptionError:
        # Sin el mensaje de la excepción ni valores: solo el canal.
        logger.error('agent_whatsapp_credential_undecryptable channel_id=%s', channel.pk)
        record_credential_refusal(channel, CREDENTIAL_UNDECRYPTABLE)
        raise errors.unavailable()
    resolved = credential.channel
    # Contraste entre las dos lecturas: el canal no cambió de instancia,
    # negocio ni número en el medio (reasignación concurrente).
    if (
        resolved.agent_instance_id != agent_instance.id or resolved.business_id != channel.business_id
        or resolved.phone_number_id != channel.phone_number_id
    ):
        raise errors.channel_disabled()
    return {
        'ok': True,
        'contract_version': AGENT_WHATSAPP_CREDENTIAL_CONTRACT_VERSION,
        'business_id': channel.business_id,
        'phone_number_id': resolved.phone_number_id,
        'waba_id': resolved.waba_id,
        'access_token': credential.access_token,
        'expires_at': credential.expires_at.isoformat() if credential.expires_at else None,
        'connection_ref': connection_ref(resolved),
        'connection_origin': connection_origin(resolved),
    }


# YC-1: contrato v3, discriminado por proveedor. Ruta aparte
# (`.../whatsapp-credential/v3/`) detrás de AGENT_WHATSAPP_CREDENTIAL_V3_ENABLED:
# la ruta v2 sigue idéntica para los consumidores actuales.
AGENT_WHATSAPP_CREDENTIAL_CONTRACT_V3 = 3


def agent_whatsapp_credential_v3(agent_instance: AgentInstance, *, phone_number_id: str) -> dict:
    """`provider='meta'`: exactamente el payload v2 + `provider` y versión 3.
    `provider='ycloud'`: API key de la conexión, solo para la instancia
    autenticada dueña del canal (ver `ycloud_connections.credential_v3_payload`)."""
    channel = resolve_channel_by_phone(agent_instance, phone_number_id)
    if channel.provider == AgentChannel.Provider.YCLOUD:
        from . import ycloud_connections as yc

        body = yc.credential_v3_payload(channel, contract_version=AGENT_WHATSAPP_CREDENTIAL_CONTRACT_V3)
        # Contraste: el canal no cambió de instancia, negocio o número en el medio.
        current = AgentChannel.objects.filter(pk=channel.pk).values(
            'agent_instance_id', 'business_id', 'phone_number_id', 'is_active',
        ).first()
        if (
            current is None or not current['is_active'] or current['agent_instance_id'] != agent_instance.id
            or current['business_id'] != channel.business_id or current['phone_number_id'] != channel.phone_number_id
        ):
            raise errors.channel_disabled()
        return body
    body = agent_whatsapp_credential(agent_instance, phone_number_id=phone_number_id)
    return {**body, 'contract_version': AGENT_WHATSAPP_CREDENTIAL_CONTRACT_V3, 'provider': 'meta'}


# ── PROD-12D: rechazos de credencial que el agente recibió ───────────────────

CREDENTIAL_REFUSAL_ACTION = 'WHATSAPP_CREDENTIAL_REFUSED'
# El token guardado no se pudo descifrar (el agente lo trata como transitorio).
CREDENTIAL_UNDECRYPTABLE = 'credential_undecryptable'
# Como mucho un registro por canal y código en esta ventana: el agente pide la
# credencial en cada webhook, lote y envío.
CREDENTIAL_REFUSAL_DEDUP = dt.timedelta(minutes=15)
# Cuánto hacia atrás los muestra Platform Admin.
CREDENTIAL_REFUSAL_LOOKBACK = dt.timedelta(days=7)
# Aviso anticipado de vencimiento.
AUTHORIZATION_EXPIRY_WARNING = dt.timedelta(days=7)


def record_credential_refusal(channel: AgentChannel, code: str) -> bool:
    """Registra que Mi Rubro negó al agente la credencial de un canal activo.

    Diagnóstico, no control: nunca cambia la respuesta al agente ni el estado
    del canal, y si no se puede escribir solo se loguea. Auditoría existente
    (`AccessAuditLog`, actor de sistema) con metadatos técnicos: canal,
    número, autorización y código; nunca el token, el paciente ni mensajes.
    Se deduplica por canal y código en `CREDENTIAL_REFUSAL_DEDUP`.
    """
    now = timezone.now()
    try:
        with transaction.atomic():
            recent = AccessAuditLog.objects.filter(
                action=CREDENTIAL_REFUSAL_ACTION, entity_type='agent_channel', entity_id=str(channel.pk),
                details__code=code, created_at__gte=now - CREDENTIAL_REFUSAL_DEDUP,
            ).exists()
            if recent:
                return False
            AccessAuditLog.objects.create(
                action=CREDENTIAL_REFUSAL_ACTION, actor=None, actor_type=AccessAuditLog.ActorType.SYSTEM,
                business_id=channel.business_id, entity_type='agent_channel', entity_id=str(channel.pk),
                details={
                    'code': code,
                    'phone_number_id': channel.phone_number_id,
                    'authorization_id': (
                        str(channel.whatsapp_authorization_id) if channel.whatsapp_authorization_id else None
                    ),
                    'agent_instance_id': str(channel.agent_instance_id),
                },
            )
        logger.warning(
            'agent_whatsapp_credential_refused channel_id=%s business_id=%s code=%s',
            channel.pk, channel.business_id, code,
        )
        return True
    except Exception as exc:  # noqa: BLE001 - el diagnóstico nunca rompe la respuesta
        # Solo el tipo: el mensaje de la excepción puede traer valores.
        logger.error(
            'agent_whatsapp_credential_refusal_not_recorded channel_id=%s code=%s error=%s',
            channel.pk, code, type(exc).__name__,
        )
        return False


def _refusal_applies(channel: AgentChannel, row: dict) -> bool:
    """Un rechazo cuenta solo para la credencial actual del canal.

    Una rotación, revocación o invalidación toca `updated_at`, y vincular otra
    autorización cambia el id: lo anterior queda en la auditoría, no acá.
    """
    authorization = channel.whatsapp_authorization
    current = str(authorization.pk) if authorization else None
    if (row['details'] or {}).get('authorization_id') != current:
        return False
    return authorization is None or row['created_at'] >= authorization.updated_at


def _refusal_block(row: dict | None) -> dict | None:
    if row is None:
        return None
    return {'last_refused_at': _iso(row['created_at']), 'code': (row['details'] or {}).get('code')}


def credential_refusals_by_channel(business: Business, channels, now: dt.datetime) -> dict[str, dict | None]:
    """Último rechazo vigente de cada canal (`None` si no hay). Una consulta."""
    ids = {str(channel.pk) for channel in channels}
    rows = (
        AccessAuditLog.objects.filter(
            action=CREDENTIAL_REFUSAL_ACTION, business=business, entity_type='agent_channel',
            entity_id__in=ids, created_at__gte=now - CREDENTIAL_REFUSAL_LOOKBACK,
        )
        .order_by('-created_at', '-id')
        .values('entity_id', 'created_at', 'details')
    )
    latest: dict[str, dict | None] = {channel_id: None for channel_id in ids}
    by_id = {str(channel.pk): channel for channel in channels}
    for row in rows:
        channel_id = row['entity_id']
        if latest.get(channel_id) is None and _refusal_applies(by_id[channel_id], row):
            latest[channel_id] = _refusal_block(row)
    return latest


def channel_attention(channel: AgentChannel, local_status: str, verification: dict,
                      refusal: dict | None, now: dt.datetime) -> dict:
    """PROD-12D: si la conexión requiere intervención y por qué (códigos).

    Un canal desactivado no la requiere (se desactivó a propósito). En uno
    activo: cualquier estado local que impide entregar la credencial, la
    instancia deshabilitada, una negativa de Meta vigente, rechazos recientes
    al agente o una autorización que vence pronto.
    """
    if not channel.is_active:
        return {'required': False, 'reasons': []}
    reasons = []
    if local_status != 'credential_ready':
        reasons.append(local_status)
    if verification.get('status') == 'rejected':
        reasons.append('meta_verification_rejected')
    if refusal is not None:
        reasons.append('agent_requests_refused')
    authorization = channel.whatsapp_authorization
    if (
        authorization is not None and authorization.expires_at is not None
        and not _is_expired(authorization, now)
        and authorization.expires_at <= now + AUTHORIZATION_EXPIRY_WARNING
    ):
        reasons.append('authorization_expiring_soon')
    return {'required': bool(reasons), 'reasons': reasons}


# ── PROD-08E1: estado local de conexiones para Platform Admin ────────────────

ADMIN_WHATSAPP_CONNECTIONS_CONTRACT_VERSION = 1


def _iso(value: dt.datetime | None) -> str | None:
    return value.isoformat() if value else None


def _authorization_block(channel: AgentChannel, now: dt.datetime) -> dict | None:
    """Metadatos de la autorización del canal. Nunca el token (ni cifrado).

    Una autorización de plataforma puede cubrir canales de otros negocios: no
    se informa cuáles ni cuántos. Si el dueño es otro negocio, tampoco se
    informa su id.
    """
    authorization = channel.whatsapp_authorization
    if authorization is None:
        return None
    return {
        'id': str(authorization.pk),
        'kind': 'platform' if authorization.is_platform else 'business',
        'owned_by_this_business': (
            None if authorization.is_platform else authorization.owner_business_id == channel.business_id
        ),
        'status': authorization.status,
        'expired': _is_expired(authorization, now),
        'expires_at': _iso(authorization.expires_at),
        'revoked_at': _iso(authorization.revoked_at),
        'created_at': _iso(authorization.created_at),
        'updated_at': _iso(authorization.updated_at),
    }


def _verification_block(channel: AgentChannel, now: dt.datetime) -> dict:
    """PROD-10C1: evidencia de Meta del canal, solo vía `channel_meta_verification`.

    `missing` (canal legacy o nunca verificado), `invalidated` (había evidencia
    pero ya no corresponde a la credencial, WABA o número actuales, o el canal
    no entregaría hoy su credencial) o `valid`. Aun `valid` es una observación
    histórica: no afirma conectividad actual, webhook funcionando ni mensajes.
    """
    evidence = channel_meta_verification(channel, now)
    if evidence is None:
        recorded = channel.meta_verification
        if not recorded:
            return {'status': 'missing'}
        # PROD-10C2: negativa definitiva de Meta en la última reverificación,
        # mientras siga ligada a la credencial, WABA y número actuales.
        if (
            recorded.get('result') == EVIDENCE_REJECTED
            and recorded.get('authorization_id') == str(channel.whatsapp_authorization_id)
            and recorded.get('waba_id') == channel.waba_id
            and recorded.get('phone_number_id') == channel.phone_number_id
        ):
            return {'status': 'rejected', 'checked_at': recorded.get('checked_at'), 'code': recorded.get('code')}
        return {'status': 'invalidated'}
    phone = evidence.get('phone') or {}
    return {
        'status': 'valid',
        'verified_at': evidence.get('verified_at'),
        'source': evidence.get('source'),
        'operation': evidence.get('operation', 'link'),
        'resources_verified': True,
        'waba_id': evidence.get('waba_id'),
        'phone_number_id': evidence.get('phone_number_id'),
        'app_subscribed_observed': evidence.get('app_subscribed'),
        'override_callback_observed': evidence.get('override_callback_configured'),
        'phone': {key: phone.get(key) for key in (
            'display_phone_number', 'verified_name', 'code_verification_status', 'quality_rating', 'platform_type',
        )},
        'legal_ownership_verified': False,
    }


_UNSET = object()


def admin_whatsapp_channel(channel: AgentChannel, now: dt.datetime, refusal=_UNSET) -> dict:
    """Fila de un canal para Platform Admin (GET 08E1 y respuesta del POST 10C1).

    Requiere `agent_instance` y `whatsapp_authorization` cargados. Sin
    escrituras, descifrado ni llamadas a Meta. `refusal`: el último rechazo
    vigente ya calculado por el listado; si falta, se consulta para este canal.
    """
    instance = channel.agent_instance
    problem = channel_credential_problem(channel, now)
    if problem is None and not instance.is_enabled:
        problem = 'agent_instance_disabled'
    if refusal is _UNSET:
        refusal = credential_refusals_by_channel(channel.business_id, [channel], now)[str(channel.pk)]
    local_status = problem or 'credential_ready'
    verification = _verification_block(channel, now)
    return {
        'id': str(channel.pk),
        'provider': channel.provider,
        'phone_number_id': channel.phone_number_id,
        'waba_id': channel.waba_id or None,
        'is_active': channel.is_active,
        'created_at': _iso(channel.created_at),
        'deactivated_at': _iso(channel.deactivated_at),
        'agent_instance': {
            'external_id': instance.external_id,
            'name': instance.name,
            'is_enabled': instance.is_enabled,
            'disabled_at': _iso(instance.disabled_at),
        },
        'authorization': _authorization_block(channel, now),
        # `credential_ready`: Mi Rubro entregaría al agente la credencial guardada.
        'local_status': local_status,
        'meta_verification': verification,
        # PROD-12D (aditivos): último rechazo de credencial al agente para la
        # credencial actual (7 días) y si la conexión requiere intervención.
        'credential_refusals': refusal,
        'attention': channel_attention(channel, local_status, verification, refusal, now),
        # YC-1 (aditivo): estado de la conexión YCloud; `None` en canales de Meta.
        'ycloud': _ycloud_block(channel),
    }


def _ycloud_block(channel: AgentChannel) -> dict | None:
    if channel.provider != AgentChannel.Provider.YCLOUD:
        return None
    from . import ycloud_connections as yc

    return yc.admin_block(channel)


def admin_whatsapp_connections(business: Business) -> dict:
    """Canales WhatsApp del Business y su estado LOCAL. Solo lectura.

    Sin escrituras, locks, descifrado ni llamadas a Meta: `local_status`
    describe lo que Mi Rubro tiene registrado (la misma regla con la que
    entrega la credencial al agente), nunca conectividad real, permisos en
    Meta, agente online ni capacidad de envío. `meta_verification` (10C1) es
    la última observación registrada al vincular, no una consulta actual.
    """
    now = timezone.now()
    channels = list(
        AgentChannel.objects.filter(business=business)
        .select_related('agent_instance', 'whatsapp_authorization')
        .order_by('-is_active', '-created_at', 'id')
    )
    refusals = credential_refusals_by_channel(business, channels, now)
    return {
        'contract_version': ADMIN_WHATSAPP_CONNECTIONS_CONTRACT_VERSION,
        'business_id': business.pk,
        'evaluated_at': now.isoformat(),
        'channels': [admin_whatsapp_channel(channel, now, refusals[str(channel.pk)]) for channel in channels],
        'external_verification': {
            'performed': False,
            'meta_connectivity': 'unknown',
            'detail': 'Estado local de Mi Rubro; no se consultó a Meta ni al agente.',
        },
    }
