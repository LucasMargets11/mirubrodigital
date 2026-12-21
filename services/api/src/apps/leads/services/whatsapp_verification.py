"""Reverificación y suscripción del webhook de canales WhatsApp — PROD-10C2.

Ambas operan sobre un canal YA vinculado de un comercio, con la credencial
guardada (`resolve_channel_whatsapp_credential`): nunca piden ni rotan el
token, ni reactivan una autorización revocada, inválida o vencida.

Flujo común (sin transacciones ni locks durante las llamadas a Meta):
1. Preparación: superadmin, cliente elegible, canal del comercio, credencial
   propia del comercio (las de plataforma se excluyen: una negativa podría
   afectar a otros negocios) → foto de lo verificado (autorización y su
   `updated_at`, WABA, número).
2. `verify_whatsapp_resources` + Cloud API (las mismas reglas de 10B2/10C1).
3. Registro en una transacción con el orden de locks de 10C1/10C1.1
   (Business NO KEY UPDATE → config → autorización → canal) y revalidación
   contra la foto: si la credencial cambió en el medio (rotación,
   revocación…), nada de lo observado con la anterior se escribe.

Resultado de Meta → efecto local (estados existentes, sin campos nuevos):
- Válido: evidencia nueva; `expires_at` solo se ADELANTA si Meta informa un
  vencimiento efectivo anterior (nunca se extiende).
- Negativa definitiva confirmada por el cuerpo de `debug_token`
  (`is_valid=false`, otra app): autorización `invalid`. Vencimiento
  informado por el cuerpo: `expires_at` se adelanta a ahora. Los errores HTTP
  de token (p. ej. 190) no invalidan: también pueden venir del app token.
- Otras negativas definitivas (permisos, alcance, número fuera de la WABA,
  plataforma, acceso denegado, recurso inexistente): solo la evidencia del
  canal pasa a `rejected`; la credencial no se toca.
- Transitorias o ambiguas (Meta caído, límites, respuestas inesperadas,
  alcance no verificable, configuración): ninguna escritura.

Suscripción: si nuestra app ya está suscripta sin override, no hay escritura
externa (solo se registra la observación). Si no, exige atención pausada y
que ningún otro comercio tenga canales sobre esa WABA, hace `POST
subscribed_apps` sin override y confirma con una lectura posterior. Nunca
desuscribe ni compensa. Nada de esto afirma conectividad ni mensajes reales.
"""
from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass

from django.db import DatabaseError, transaction
from django.utils import timezone

from apps.accounts.platform_audit import record_platform_action
from apps.business.models import Business

from ..crypto import AgentSecretEncryptionError
from ..models import AgentChannel, WhatsAppAuthorization
from . import meta_graph as mg
from . import whatsapp_authorizations as wa
from . import whatsapp_link as wl
from .meta_graph import MetaGraphClient, MetaGraphError, WhatsAppResourceVerification

logger = logging.getLogger('apps.leads.receiver')

_fail = wa._fail

OPERATION_REVERIFY = 'reverify'
OPERATION_SUBSCRIBE = 'subscribe_webhook'
OUTCOME_VERIFIED = 'verified'
OUTCOME_SUBSCRIBED = 'subscribed'
OUTCOME_ALREADY_SUBSCRIBED = 'already_subscribed'

# Negativas del cuerpo de debug_token que invalidan la credencial.
_TOKEN_REJECTED = frozenset({mg.TOKEN_INVALID, mg.TOKEN_APP_MISMATCH})
_TOKEN_EXPIRED = frozenset({mg.TOKEN_EXPIRED, mg.DATA_ACCESS_EXPIRED})
# Negativas definitivas que retiran la evidencia vigente del canal.
_DEFINITIVE = frozenset({
    *_TOKEN_REJECTED, *_TOKEN_EXPIRED, mg.PERMISSIONS_MISSING, mg.SCOPE_NOT_GRANTED, mg.PERMISSION_DENIED,
    mg.RESOURCE_NOT_FOUND, mg.PHONE_NOT_IN_WABA, 'phone_platform_not_supported',
})


@dataclass(frozen=True)
class _Snapshot:
    business: Business
    channel_id: object
    authorization_id: object
    authorization_updated_at: dt.datetime
    waba_id: str
    phone_number_id: str
    source: str | None
    onboarding_mode: str | None = None  # PROD-14: se conserva en la evidencia nueva


@dataclass(frozen=True)
class WhatsAppChannelOperation:
    """Resultado sin secretos."""
    channel: AgentChannel
    outcome: str
    verification: dict
    automatic_attention_enabled: bool


# ── Preparación ──────────────────────────────────────────────────────────────

def _prepare(business: Business, channel_id, actor, *, require_enabled_instance: bool,
             source: str = wl.SOURCE_ASSISTED) -> tuple[_Snapshot, str]:
    # PROD-14: con Embedded Signup actúa owner/admin del comercio (misma regla que la vinculación).
    wl.require_link_actor(actor, business, source)
    business = wl._eligible_business(business)
    channel = (
        AgentChannel.objects.select_related('whatsapp_authorization', 'agent_instance')
        .filter(pk=channel_id, business=business).first()
    )
    if channel is None:
        raise _fail('channel_not_found', 'Canal inexistente para este cliente.')
    if channel.whatsapp_authorization is not None and channel.whatsapp_authorization.is_platform:
        raise _fail('platform_authorization_not_supported', 'El canal usa una autorización de plataforma.')
    try:
        credential = wa.resolve_channel_whatsapp_credential(channel.pk)
    except AgentSecretEncryptionError:
        raise _fail('whatsapp_credential_unreadable', 'No se pudo leer la credencial guardada.') from None
    channel = credential.channel
    if require_enabled_instance and not channel.agent_instance.is_enabled:
        raise _fail('agent_instance_disabled', 'La instancia del agente del canal está deshabilitada.')
    previous = channel.meta_verification if isinstance(channel.meta_verification, dict) else {}
    source = previous.get('source') if previous.get('source') in wl.LINK_SOURCES else None
    onboarding_mode = previous.get('onboarding_mode') if previous.get('onboarding_mode') in wl.ONBOARDING_MODES else None
    authorization = channel.whatsapp_authorization
    return _Snapshot(
        business=business, channel_id=channel.pk, authorization_id=authorization.pk,
        authorization_updated_at=authorization.updated_at, waba_id=channel.waba_id,
        phone_number_id=channel.phone_number_id, source=source, onboarding_mode=onboarding_mode,
    ), credential.access_token


# ── Registro (transacción corta, después de Meta) ────────────────────────────

def _locked(snapshot: _Snapshot) -> tuple[Business, bool, WhatsAppAuthorization, AgentChannel]:
    """Locks en el orden de 10C1/10C1.1 y revalidación contra la foto."""
    Business.objects.select_for_update(no_key=True).filter(pk=snapshot.business.pk).first()
    business = wl._eligible_business(snapshot.business)
    attention = wl._attention_enabled(business, lock=True)
    authorization = wa._locked_authorization(snapshot.authorization_id)
    channel = (
        AgentChannel.objects.select_for_update(of=('self',))
        .select_related('whatsapp_authorization', 'agent_instance')
        .filter(pk=snapshot.channel_id, business=business, is_active=True).first()
    )
    if (
        channel is None
        or channel.whatsapp_authorization_id != authorization.pk
        or authorization.updated_at != snapshot.authorization_updated_at
        or channel.waba_id != snapshot.waba_id
        or channel.phone_number_id != snapshot.phone_number_id
    ):
        raise _fail('channel_changed_concurrently', 'El canal o su credencial cambiaron durante la operación.')
    return business, attention, authorization, channel


def _audit(action: str, *, actor, business: Business, channel_id, **details) -> None:
    record_platform_action(
        action=action, actor=actor, business=business, entity_type='agent_channel', entity_id=str(channel_id),
        details={'legal_ownership_verified': False, **details},
    )


def _record_verified(snapshot: _Snapshot, verification: WhatsAppResourceVerification, *, actor, operation: str,
                     outcome: str, subscription=None, external_write: bool = False) -> WhatsAppChannelOperation:
    with transaction.atomic():
        business, attention, authorization, channel = _locked(snapshot)
        previous_expiry = authorization.expires_at
        effective = wl._effective_expiry(verification)
        # Solo se adelanta: un vencimiento posterior informado por Meta no se adopta.
        if effective is not None and (previous_expiry is None or effective < previous_expiry):
            authorization.expires_at = effective
            authorization.save(update_fields=['expires_at', 'updated_at'])
        evidence = wl._evidence(
            verification, phone_number_id=channel.phone_number_id, authorization=authorization,
            source=snapshot.source, operation=operation, subscription=subscription,
            onboarding_mode=snapshot.onboarding_mode,
        )
        channel.meta_verification = evidence
        channel.save(update_fields=['meta_verification'])
        _audit(
            'WHATSAPP_WEBHOOK_SUBSCRIBED' if operation == OPERATION_SUBSCRIBE else 'WHATSAPP_CHANNEL_VERIFIED',
            actor=actor, business=business, channel_id=channel.pk,
            outcome=outcome, operation=operation, authorization_id=str(authorization.pk),
            waba_id=channel.waba_id, phone_number_id=channel.phone_number_id,
            verified_at=evidence['verified_at'], app_subscribed=evidence['app_subscribed'],
            override_callback_configured=evidence['override_callback_configured'],
            expires_at_before=wl._iso(previous_expiry), expires_at=wl._iso(authorization.expires_at),
            external_write=external_write, automatic_attention_enabled=attention,
        )
    return WhatsAppChannelOperation(
        channel=channel, outcome=outcome, verification=evidence, automatic_attention_enabled=attention,
    )


def _record_rejection(snapshot: _Snapshot, code: str, *, body_confirmed: bool, actor, operation: str) -> None:
    """Negativa definitiva: la evidencia anterior deja de presentarse como vigente.

    Si la credencial cambió mientras se consultaba a Meta, no se escribe nada
    (la negativa era sobre la anterior). Transitorias: nunca llega acá.
    """
    if code not in _DEFINITIVE:
        return
    now = timezone.now()
    try:
        with transaction.atomic():
            business, _, authorization, channel = _locked(snapshot)
            effect = 'evidence_rejected'
            if body_confirmed and code in _TOKEN_REJECTED:
                authorization.status = WhatsAppAuthorization.Status.INVALID
                authorization.save(update_fields=['status', 'updated_at'])
                effect = 'authorization_invalid'
            elif body_confirmed and code in _TOKEN_EXPIRED and (
                authorization.expires_at is None or authorization.expires_at > now
            ):
                authorization.expires_at = now
                authorization.save(update_fields=['expires_at', 'updated_at'])
                effect = 'authorization_expired'
            channel.meta_verification = {
                'version': wa.EVIDENCE_VERSION, 'result': wa.EVIDENCE_REJECTED, 'operation': operation,
                'checked_at': now.isoformat(), 'code': code, 'authorization_id': str(authorization.pk),
                'waba_id': channel.waba_id, 'phone_number_id': channel.phone_number_id,
            }
            channel.save(update_fields=['meta_verification'])
            _audit(
                'WHATSAPP_CHANNEL_VERIFICATION_REJECTED', actor=actor, business=business, channel_id=channel.pk,
                operation=operation, code=code, local_effect=effect, authorization_id=str(authorization.pk),
                waba_id=channel.waba_id, phone_number_id=channel.phone_number_id,
            )
    except wa.WhatsAppAuthorizationError as exc:
        if exc.code != 'channel_changed_concurrently':
            raise
        logger.info('whatsapp_verification stale rejection skipped channel_id=%s', snapshot.channel_id)


def _verify(snapshot: _Snapshot, token: str, *, actor, operation: str, session) -> WhatsAppResourceVerification:
    try:
        verification = mg.verify_whatsapp_resources(
            token=token, waba_id=snapshot.waba_id, phone_number_id=snapshot.phone_number_id, session=session,
        )
        wl._require_cloud_api(verification)
        return verification
    except MetaGraphError as exc:
        # Sin http_status: la negativa la informó el cuerpo de debug_token.
        _record_rejection(snapshot, exc.code, body_confirmed=exc.http_status is None, actor=actor, operation=operation)
        raise
    except wa.WhatsAppAuthorizationError as exc:
        _record_rejection(snapshot, exc.code, body_confirmed=False, actor=actor, operation=operation)
        raise


# ── Operaciones ──────────────────────────────────────────────────────────────

def reverify_whatsapp_channel(*, business: Business, channel_id, actor, session=None) -> WhatsAppChannelOperation:
    """Vuelve a verificar en Meta los recursos del canal con la credencial guardada."""
    snapshot, token = _prepare(business, channel_id, actor, require_enabled_instance=False)
    verification = _verify(snapshot, token, actor=actor, operation=OPERATION_REVERIFY, session=session)
    del token
    return _record_verified(snapshot, verification, actor=actor, operation=OPERATION_REVERIFY, outcome=OUTCOME_VERIFIED)


def _require_waba_isolation(snapshot: _Snapshot, client: MetaGraphClient, token: str) -> None:
    """La suscripción vale para TODA la WABA: ningún canal activo de otro
    comercio puede quedar alcanzado (por WABA registrada o por número de la
    WABA). Sin revelar cuál."""
    phone_ids = {
        str(row.get('id')) for row in client.waba_phone_numbers(snapshot.waba_id, token) if isinstance(row, dict)
    }
    foreign = AgentChannel.objects.filter(is_active=True).exclude(business=snapshot.business)
    if foreign.filter(waba_id=snapshot.waba_id).exists() or foreign.filter(phone_number_id__in=phone_ids).exists():
        raise _fail('waba_shared_with_other_client', 'La WABA alcanza canales que no son de este cliente.')


def subscribe_whatsapp_webhook(*, business: Business, channel_id, actor, session=None,
                               source: str = wl.SOURCE_ASSISTED) -> WhatsAppChannelOperation:
    """Suscribe la app central a la WABA del canal (sin override), confirmando por lectura.

    `source=embedded_signup` (PROD-14): la invoca el orquestador de Embedded
    Signup con el owner/admin del comercio como actor."""
    snapshot, token = _prepare(business, channel_id, actor, require_enabled_instance=True, source=source)
    verification = _verify(snapshot, token, actor=actor, operation=OPERATION_SUBSCRIBE, session=session)
    observed = verification.subscription
    if observed.app_subscribed:
        if observed.override_callback_configured:
            # Configuración externa existente: no se sobrescribe ni se registra como propia.
            raise _fail('webhook_override_configured', 'La WABA tiene un callback alternativo configurado.')
        return _record_verified(
            snapshot, verification, actor=actor, operation=OPERATION_SUBSCRIBE, outcome=OUTCOME_ALREADY_SUBSCRIBED,
        )

    client = MetaGraphClient(session=session)
    _require_waba_isolation(snapshot, client, token)
    if wl._attention_enabled(snapshot.business):
        raise _fail(*wl._PAUSE_REQUIRED)
    accepted = client.subscribe_app(snapshot.waba_id, token)
    confirmed = mg._subscription(client.waba_subscribed_apps(snapshot.waba_id, token), verification.token.app_id)
    del token
    if not (accepted and confirmed.app_subscribed and confirmed.override_callback_configured is False):
        with transaction.atomic():
            _audit(
                'WHATSAPP_WEBHOOK_SUBSCRIBE_UNCONFIRMED', actor=actor, business=snapshot.business,
                channel_id=snapshot.channel_id, waba_id=snapshot.waba_id, meta_accepted=accepted,
                app_subscribed_observed=confirmed.app_subscribed,
                override_callback_observed=confirmed.override_callback_configured,
            )
        raise _fail('webhook_subscription_unconfirmed', 'Meta no confirmó la suscripción; reverificar.')
    try:
        return _record_verified(
            snapshot, verification, actor=actor, operation=OPERATION_SUBSCRIBE, outcome=OUTCOME_SUBSCRIBED,
            subscription=confirmed, external_write=True,
        )
    except (wa.WhatsAppAuthorizationError, DatabaseError) as exc:
        # Suscripto en Meta pero no registrado acá: sin compensación ni
        # desuscripción; una reverificación posterior lo observa.
        logger.warning(
            'whatsapp_webhook subscribed_not_recorded channel_id=%s reason=%s',
            snapshot.channel_id, getattr(exc, 'code', type(exc).__name__),
        )
        raise _fail(
            'webhook_subscribed_not_recorded', 'Meta confirmó la suscripción pero no se registró; reverificar.',
        ) from None


# ── PROD-10C3A: rotación verificada ──────────────────────────────────────────

OPERATION_ROTATE = 'rotate'
OUTCOME_ROTATED = 'rotated'


@dataclass(frozen=True)
class WhatsAppAuthorizationRotation:
    """Resultado sin secretos."""
    authorization: WhatsAppAuthorization
    channels: tuple[AgentChannel, ...]
    outcome: str
    automatic_attention_enabled: bool


def _rotation_channels(authorization: WhatsAppAuthorization, *, lock: bool = False) -> list[AgentChannel]:
    qs = AgentChannel.objects.filter(whatsapp_authorization=authorization, is_active=True)
    if lock:
        qs = qs.select_for_update(of=('self',))
    return list(qs.select_related('agent_instance').order_by('created_at', 'id'))


def _channel_key(channels) -> tuple:
    return tuple(sorted((str(c.pk), c.business_id, c.waba_id, c.phone_number_id) for c in channels))


def rotate_verified_whatsapp_authorization(
    *, business: Business, authorization_id, token: str, actor, reason: str, session=None,
) -> WhatsAppAuthorizationRotation:
    """Reemplaza el token de una autorización del comercio tras verificarlo en
    Meta contra TODOS sus canales activos.

    Mismo `authorization_id` (reutiliza `rotate_whatsapp_authorization`): los
    canales, instancias, conversaciones e historial no cambian. Recupera
    autorizaciones vencidas o inválidas; nunca reactiva revocadas. Exige la
    atención automática pausada. Ante cualquier falla de Meta (definitiva,
    transitoria o en un solo canal) la credencial anterior queda intacta.
    """
    wl._require_superadmin(actor)
    reason = wl._clean_reason(reason)
    wa._validate_token(token)
    business = wl._eligible_business(business)
    # Solo autorizaciones propias del comercio: las de plataforma (sin dueño) no
    # se encuentran por esta vía, y las de otro negocio tampoco.
    authorization = WhatsAppAuthorization.objects.filter(pk=authorization_id, owner_business=business).first()
    if authorization is None:
        raise _fail('authorization_not_found', 'Autorización inexistente para este cliente.')
    if authorization.status == WhatsAppAuthorization.Status.REVOKED:
        raise _fail('whatsapp_authorization_revoked', 'Autorización revocada: no se rota ni se reactiva.')
    channels = _rotation_channels(authorization)
    if not channels:
        raise _fail('authorization_without_active_channels', 'La autorización no tiene canales activos que verificar.')
    if any(not c.waba_id for c in channels):
        raise _fail('whatsapp_waba_missing', 'Un canal de la autorización no tiene WABA asociada.')
    if wl._attention_enabled(business):
        raise _fail(*wl._PAUSE_REQUIRED)
    snapshot_updated_at, snapshot_channels = authorization.updated_at, _channel_key(channels)

    # Meta, sin transacción: el token nuevo debe servir para CADA canal.
    verifications = {}
    for channel in channels:
        verification = mg.verify_whatsapp_resources(
            token=token, waba_id=channel.waba_id, phone_number_id=channel.phone_number_id, session=session,
        )
        wl._require_cloud_api(verification)
        verifications[channel.pk] = verification
    expiries = [e for e in (wl._effective_expiry(v) for v in verifications.values()) if e is not None]
    expires_at = min(expiries) if expiries else None

    with transaction.atomic():
        Business.objects.select_for_update(no_key=True).filter(pk=business.pk).first()
        business = wl._eligible_business(business)
        if wl._attention_enabled(business, lock=True):
            raise _fail(*wl._PAUSE_REQUIRED)
        locked = wa._locked_authorization(authorization.pk)
        current = _rotation_channels(locked, lock=True)
        if (
            locked.owner_business_id != business.pk
            or locked.status == WhatsAppAuthorization.Status.REVOKED
            or locked.updated_at != snapshot_updated_at
            or _channel_key(current) != snapshot_channels
        ):
            raise _fail('channel_changed_concurrently', 'La autorización o sus canales cambiaron; reintentar.')
        previous_status, previous_expiry = locked.status, locked.expires_at
        if expires_at is not None and expires_at <= timezone.now():
            raise _fail('whatsapp_authorization_expired', 'El token nuevo venció durante la verificación.')
        rotated = wa.rotate_whatsapp_authorization(
            authorization_id=locked.pk, token=token, actor=actor, expires_at=expires_at,
        )
        del token
        for channel in current:
            previous = channel.meta_verification if isinstance(channel.meta_verification, dict) else {}
            source = previous.get('source') if previous.get('source') in wl.LINK_SOURCES else None
            mode = previous.get('onboarding_mode') if previous.get('onboarding_mode') in wl.ONBOARDING_MODES else None
            channel.meta_verification = wl._evidence(
                verifications[channel.pk], phone_number_id=channel.phone_number_id, authorization=rotated,
                source=source, operation=OPERATION_ROTATE, onboarding_mode=mode,
            )
            channel.save(update_fields=['meta_verification'])
            channel.whatsapp_authorization = rotated
        record_platform_action(
            action='WHATSAPP_AUTHORIZATION_ROTATION_VERIFIED', actor=actor, business=business,
            entity_type='whatsapp_authorization', entity_id=str(rotated.pk),
            details={
                'reason': reason, 'operation': OPERATION_ROTATE,
                'channel_ids': [str(c.pk) for c in current], 'waba_ids': sorted({c.waba_id for c in current}),
                'previous_status': previous_status, 'expires_at_before': wl._iso(previous_expiry),
                'expires_at': wl._iso(rotated.expires_at), 'verified_channels': len(current),
                'meta_revocation': wa.META_REVOCATION_NOT_PERFORMED, 'automatic_attention_enabled': False,
                'legal_ownership_verified': False,
            },
        )
    logger.info('whatsapp_rotation ok business_id=%s authorization_id=%s channels=%s',
                business.pk, rotated.pk, len(current))
    return WhatsAppAuthorizationRotation(
        authorization=rotated, channels=tuple(current), outcome=OUTCOME_ROTATED, automatic_attention_enabled=False,
    )
