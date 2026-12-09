"""Platform Admin: conexiones WhatsApp de un cliente.

  GET  /api/v1/platform-admin/clients/<business_id>/whatsapp-connections/
       PROD-08E1 (+10C1 aditivo: `meta_verification` por canal). Superadmin u
       operations. Solo lectura, sin auditoría. PROD-10D3: `access_scope`
       (`full` | `restrictive_only`); superadmin lee también un HQ sin
       Recepcionista vigente si tiene canales registrados (emergencia).
  POST /api/v1/platform-admin/clients/<business_id>/whatsapp-connections/
       PROD-10C1: vinculación asistida. Solo superadmin. Body exacto
       `{waba_id, phone_number_id, access_token, reason}`; delega todo en
       `link_whatsapp_channel` (origen `assisted`, fijado acá). 201 alta nueva,
       200 repetición equivalente.
  POST .../whatsapp-connections/<channel_id>/verify/
  POST .../whatsapp-connections/<channel_id>/subscribe-webhook/
  POST .../whatsapp-connections/authorizations/<authorization_id>/rotate/
       PROD-10C3A: rotación verificada contra todos los canales activos de la
       autorización. Body exacto `{access_token, reason}`.
  POST .../whatsapp-connections/authorizations/<authorization_id>/revoke/
  POST .../whatsapp-connections/<channel_id>/deactivate/
       PROD-10C3B: revocación LOCAL y desactivación, body exacto `{reason}`.
       Restrictivas y de emergencia: sin exigir pausa ni Recepcionista
       vigente (`admin_restrictive_business`).
       PROD-10C2: reverificación y suscripción del webhook con la credencial
       guardada (`services/whatsapp_verification.py`). Solo superadmin, body
       vacío, 200 con la fila del canal.

Mismo acceso y resolución que la configuración de Recepcionista: cliente HQ
con Recepcionista no cancelada, Business solo por la ruta. Siempre
`no-store`. El token entra solo por el body y nunca sale (ni en errores).
"""
from __future__ import annotations

from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.accounts.platform_permissions import HasInternalRole, IsPlatformStaff

from .models import AgentChannel
from .services.meta_graph import MetaGraphError
from .services.receptionist_config import admin_reception_business, admin_restrictive_business
from .services.whatsapp_authorizations import (
    ADMIN_WHATSAPP_CONNECTIONS_CONTRACT_VERSION, WhatsAppAuthorizationError, admin_whatsapp_channel,
    admin_whatsapp_connections,
)
from .services.whatsapp_link import OUTCOME_LINKED, SOURCE_ASSISTED, link_whatsapp_channel
from .services.whatsapp_restrictions import (
    OUTCOME_DEACTIVATED, OUTCOME_REVOKED, deactivate_whatsapp_channel, revoke_business_whatsapp_authorization,
)
from .services.whatsapp_verification import (
    reverify_whatsapp_channel, rotate_verified_whatsapp_authorization, subscribe_whatsapp_webhook,
)

# PROD-10D3: `access_scope` del GET (aditivo). `restrictive_only` = Recepcionista
# sin acceso comercial vigente: solo revocar y desactivar.
ACCESS_FULL = 'full'
ACCESS_RESTRICTIVE_ONLY = 'restrictive_only'

LINK_FIELDS = ('waba_id', 'phone_number_id', 'access_token', 'reason')
ROTATE_FIELDS = ('access_token', 'reason')
REASON_FIELDS = ('reason',)
LINK_FIELD_MAX_LENGTH = 4096  # cota de tamaño; el servicio valida cada formato

# Errores locales → (HTTP, campo). Los no listados (conflictos) son 409.
LOCAL_ERRORS = {
    'actor_not_authorized': (403, None),
    'invalid_token': (400, 'access_token'),
    'invalid_reason': (400, 'reason'),
    'agent_instance_not_configured': (503, None),
    'agent_instance_unavailable': (503, None),
    'whatsapp_credential_unreadable': (503, None),
    'phone_platform_not_supported': (422, 'phone_number_id'),
    'whatsapp_authorization_expired': (422, 'access_token'),
    # PROD-10C2
    'channel_not_found': (404, None),
    'authorization_not_found': (404, None),
    'webhook_subscription_unconfirmed': (502, None),
    'webhook_subscribed_not_recorded': (502, None),
}
RETRYABLE_LOCAL = frozenset({
    'channel_changed_concurrently', 'webhook_subscription_unconfirmed', 'webhook_subscribed_not_recorded',
})

# Errores de Meta (ya normalizados por 10B1) → (HTTP, campo, detalle fijo).
META_ERRORS = {
    'meta_not_configured': (503, None, 'Integración con Meta no configurada.'),
    'invalid_input': (400, None, 'Datos inválidos.'),
    'token_invalid': (422, 'access_token', 'Meta rechazó el token.'),
    'token_expired': (422, 'access_token', 'El token está vencido.'),
    'token_app_mismatch': (422, 'access_token', 'El token no pertenece a la aplicación de Mi Rubro.'),
    'data_access_expired': (422, 'access_token', 'El acceso a datos del token está vencido.'),
    'permissions_missing': (422, 'access_token', 'Faltan permisos de WhatsApp en el token.'),
    'resource_scope_not_granted': (422, 'waba_id', 'El token no cubre esa WABA.'),
    'resource_scope_unverified': (422, 'waba_id', 'No se pudo comprobar el alcance del token sobre la WABA.'),
    'permission_denied': (422, 'waba_id', 'Meta negó el acceso a la WABA.'),
    'resource_not_found': (422, 'waba_id', 'Meta no encontró la WABA.'),
    'phone_number_not_in_waba': (422, 'phone_number_id', 'El número no pertenece a esa WABA.'),
    'meta_request_rejected': (422, None, 'Meta rechazó la consulta.'),
    'meta_rate_limited': (503, None, 'Meta limitó las consultas; reintentar más tarde.'),
    'meta_unavailable': (503, None, 'Meta no está disponible; reintentar más tarde.'),
    'meta_invalid_response': (502, None, 'Respuesta inesperada de Meta.'),
    'meta_error': (502, None, 'Error de Meta.'),
}


def _no_store(body: dict, status: int = 200) -> Response:
    response = Response(body, status=status)
    response['Cache-Control'] = 'no-store'
    return response


def _error(status: int, code: str, detail: str, field: str | None = None, retryable: bool = False) -> Response:
    return _no_store({'code': code, 'detail': detail, 'field': field, 'retryable': retryable}, status)


def _is_superadmin(user) -> bool:
    profile = getattr(user, 'account_profile', None)
    return bool(profile and profile.is_platform_staff and profile.internal_role == 'superadmin')


def _client_not_found() -> Response:
    return _error(404, 'client_not_found', 'Cliente no encontrado.')


def _parse_link_body(data, fields=LINK_FIELDS) -> tuple[dict | None, Response | None]:
    """Body exacto: solo `fields`, todos texto. Los errores nunca repiten valores."""
    if not isinstance(data, dict):
        return None, _error(400, 'invalid_request', 'El cuerpo debe ser un objeto JSON.')
    unexpected = sorted(set(data) - set(fields))
    if unexpected:
        return None, _error(400, 'unexpected_fields', f'Campos no admitidos: {", ".join(unexpected)}.', unexpected[0])
    for field in fields:
        value = data.get(field)
        if not isinstance(value, str) or not value or len(value) > LINK_FIELD_MAX_LENGTH:
            return None, _error(400, 'invalid_field', 'Campo requerido o inválido.', field)
    return {field: data[field] for field in fields}, None


def _service_error(exc, *, with_fields: bool = True) -> Response:
    """Errores del servicio → respuesta estable. Sin body (10C2) no se informa campo."""
    if isinstance(exc, MetaGraphError):
        status, field, detail = META_ERRORS.get(exc.code, (502, None, 'Error de Meta.'))
        return _error(status, exc.code, detail, field if with_fields else None, exc.transient)
    if exc.code == 'client_not_eligible':
        return _client_not_found()
    status, field = LOCAL_ERRORS.get(exc.code, (409, None))
    return _error(status, exc.code, str(exc), field if with_fields else None, exc.code in RETRYABLE_LOCAL)


class WhatsAppLinkThrottle(ScopedRateThrottle):
    """Throttle por usuario solo para el POST (el GET no lo consume)."""
    scope_attr = 'link_throttle_scope'


class AdminClientWhatsAppConnectionsView(APIView):
    http_method_names = ['get', 'post', 'head', 'options']
    permission_classes = [IsAuthenticated, IsPlatformStaff, HasInternalRole]
    link_throttle_scope = 'admin_whatsapp_link'

    @property
    def allowed_internal_roles(self) -> list[str]:
        # Leer: superadmin u operations. Vincular: solo superadmin.
        return ['superadmin'] if self.request.method == 'POST' else ['superadmin', 'operations']

    def get_throttles(self):
        return [WhatsAppLinkThrottle()] if self.request.method == 'POST' else []

    def get(self, request, business_id: int):
        business, scope = admin_reception_business(business_id), ACCESS_FULL
        if business is None and _is_superadmin(request.user):
            # PROD-10D3: lectura de emergencia. Solo superadmin y solo si el HQ
            # tiene canales registrados: alcanza para revocar/desactivar
            # (las únicas operaciones con el gate restrictivo). El resto de
            # operaciones y roles siguen con `admin_reception_business`.
            business = admin_restrictive_business(business_id)
            if business is not None and not AgentChannel.objects.filter(business=business).exists():
                business = None
            scope = ACCESS_RESTRICTIVE_ONLY
        if business is None:
            return _client_not_found()
        return _no_store({**admin_whatsapp_connections(business), 'access_scope': scope})

    def post(self, request, business_id: int):
        business = admin_reception_business(business_id)
        if business is None:
            return _client_not_found()
        body, invalid = _parse_link_body(request.data)
        if invalid is not None:
            return invalid
        try:
            result = link_whatsapp_channel(
                business=business, waba_id=body['waba_id'], phone_number_id=body['phone_number_id'],
                token=body['access_token'], actor=request.user, reason=body['reason'], source=SOURCE_ASSISTED,
            )
        except (WhatsAppAuthorizationError, MetaGraphError) as exc:
            return _service_error(exc)
        now = timezone.now()
        channel = AgentChannel.objects.select_related('agent_instance', 'whatsapp_authorization').get(
            pk=result.channel.pk,
        )
        return _no_store({
            'contract_version': ADMIN_WHATSAPP_CONNECTIONS_CONTRACT_VERSION,
            'business_id': business.pk,
            'outcome': result.outcome,
            'created_channel': result.created_channel,
            'created_authorization': result.created_authorization,
            'automatic_attention_enabled': result.automatic_attention_enabled,
            'evaluated_at': now.isoformat(),
            'channel': admin_whatsapp_channel(channel, now),
        }, 201 if result.outcome == OUTCOME_LINKED else 200)


def _channel_response(business, result) -> Response:
    now = timezone.now()
    channel = AgentChannel.objects.select_related('agent_instance', 'whatsapp_authorization').get(pk=result.channel.pk)
    return _no_store({
        'contract_version': ADMIN_WHATSAPP_CONNECTIONS_CONTRACT_VERSION,
        'business_id': business.pk,
        'outcome': result.outcome,
        'automatic_attention_enabled': result.automatic_attention_enabled,
        'evaluated_at': now.isoformat(),
        'channel': admin_whatsapp_channel(channel, now),
    })


class _AdminChannelOperationView(APIView):
    """PROD-10C2: operación externa sobre un canal ya vinculado. Solo superadmin,
    body vacío (la credencial es la guardada), mismo throttle que vincular."""
    http_method_names = ['post', 'options']
    permission_classes = [IsAuthenticated, IsPlatformStaff, HasInternalRole]
    allowed_internal_roles = ['superadmin']
    throttle_classes = [WhatsAppLinkThrottle]
    link_throttle_scope = 'admin_whatsapp_link'
    operation = None

    def post(self, request, business_id: int, channel_id):
        business = admin_reception_business(business_id)
        if business is None:
            return _client_not_found()
        data = request.data
        if not isinstance(data, dict):
            return _error(400, 'invalid_request', 'El cuerpo debe ser un objeto JSON vacío.')
        if data:
            fields = sorted(data)
            return _error(400, 'unexpected_fields', f'Campos no admitidos: {", ".join(fields)}.', fields[0])
        try:
            result = type(self).operation(business=business, channel_id=channel_id, actor=request.user)
        except (WhatsAppAuthorizationError, MetaGraphError) as exc:
            return _service_error(exc, with_fields=False)
        return _channel_response(business, result)


class AdminClientWhatsAppChannelVerifyView(_AdminChannelOperationView):
    """POST .../whatsapp-connections/<channel_id>/verify/"""
    operation = staticmethod(reverify_whatsapp_channel)


class AdminClientWhatsAppChannelSubscribeView(_AdminChannelOperationView):
    """POST .../whatsapp-connections/<channel_id>/subscribe-webhook/"""
    operation = staticmethod(subscribe_whatsapp_webhook)


class AdminClientWhatsAppAuthorizationRotateView(APIView):
    """POST .../whatsapp-connections/authorizations/<authorization_id>/rotate/ (PROD-10C3A)."""
    http_method_names = ['post', 'options']
    permission_classes = [IsAuthenticated, IsPlatformStaff, HasInternalRole]
    allowed_internal_roles = ['superadmin']
    throttle_classes = [WhatsAppLinkThrottle]
    link_throttle_scope = 'admin_whatsapp_link'

    def post(self, request, business_id: int, authorization_id):
        business = admin_reception_business(business_id)
        if business is None:
            return _client_not_found()
        body, invalid = _parse_link_body(request.data, ROTATE_FIELDS)
        if invalid is not None:
            return invalid
        try:
            result = rotate_verified_whatsapp_authorization(
                business=business, authorization_id=authorization_id, token=body['access_token'],
                actor=request.user, reason=body['reason'],
            )
        except (WhatsAppAuthorizationError, MetaGraphError) as exc:
            return _service_error(exc)
        now = timezone.now()
        channels = AgentChannel.objects.select_related('agent_instance', 'whatsapp_authorization').filter(
            pk__in=[c.pk for c in result.channels],
        ).order_by('created_at', 'id')
        return _no_store({
            'contract_version': ADMIN_WHATSAPP_CONNECTIONS_CONTRACT_VERSION,
            'business_id': business.pk,
            'outcome': result.outcome,
            'authorization_id': str(result.authorization.pk),
            'automatic_attention_enabled': result.automatic_attention_enabled,
            'evaluated_at': now.isoformat(),
            'channels': [admin_whatsapp_channel(channel, now) for channel in channels],
        })


def _rows(channels, now):
    pks = [c.pk for c in channels]
    rows = AgentChannel.objects.select_related('agent_instance', 'whatsapp_authorization').filter(pk__in=pks)
    return [admin_whatsapp_channel(c, now) for c in rows.order_by('created_at', 'id')]


class _AdminRestrictionView(APIView):
    """PROD-10C3B: superadmin, body `{reason}`, sin llamadas a Meta ni throttle externo."""
    http_method_names = ['post', 'options']
    permission_classes = [IsAuthenticated, IsPlatformStaff, HasInternalRole]
    allowed_internal_roles = ['superadmin']

    def run(self, business, request, **kwargs):
        raise NotImplementedError

    def post(self, request, business_id: int, **kwargs):
        business = admin_restrictive_business(business_id)
        if business is None:
            return _client_not_found()
        body, invalid = _parse_link_body(request.data, REASON_FIELDS)
        if invalid is not None:
            return invalid
        try:
            result = self.run(business, request.user, reason=body['reason'], **kwargs)
        except WhatsAppAuthorizationError as exc:
            return _service_error(exc)
        now = timezone.now()
        return _no_store({
            'contract_version': ADMIN_WHATSAPP_CONNECTIONS_CONTRACT_VERSION,
            'business_id': business.pk,
            'evaluated_at': now.isoformat(),
            **self.describe(result),
            'channels': _rows(result.channels, now),
        })


class AdminClientWhatsAppAuthorizationRevokeView(_AdminRestrictionView):
    """POST .../whatsapp-connections/authorizations/<authorization_id>/revoke/"""

    def run(self, business, actor, *, reason, authorization_id):
        return revoke_business_whatsapp_authorization(
            business=business, authorization_id=authorization_id, actor=actor, reason=reason,
        )

    @staticmethod
    def describe(result) -> dict:
        return {
            'outcome': result.outcome,
            'changed': result.outcome == OUTCOME_REVOKED,
            'authorization_id': str(result.authorization.pk),
            'revocation': {'scope': 'local', 'meta_revocation': 'not_performed'},
        }


class AdminClientWhatsAppChannelDeactivateView(_AdminRestrictionView):
    """POST .../whatsapp-connections/<channel_id>/deactivate/"""

    def run(self, business, actor, *, reason, channel_id):
        return deactivate_whatsapp_channel(business=business, channel_id=channel_id, actor=actor, reason=reason)

    @staticmethod
    def describe(result) -> dict:
        return {
            'outcome': result.outcome,
            'changed': result.outcome == OUTCOME_DEACTIVATED,
            'channel_id': str(result.channels[0].pk),
            'effects': {
                'credential_delivery': 'blocked', 'authorization_revoked': False,
                'meta_webhook_unsubscribed': False,
            },
        }
