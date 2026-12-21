"""PROD-14 (PR 1) — API de Embedded Signup de WhatsApp para el comercio.

Owner/admin del comercio (`manage_agent_channels`, entitlement `reception.ai`),
Business = `request.business` con `X-Business-Id` explícito sin fallback:

  GET  /api/v1/whatsapp/embedded-signup/                         disponibilidad + valores públicos
  POST /api/v1/whatsapp/embedded-signup/attempts/                inicia (token de intento UNA vez)
  GET  /api/v1/whatsapp/embedded-signup/attempts/<id>/           estado
  POST /api/v1/whatsapp/embedded-signup/attempts/<id>/complete/  canje + verificación + vinculación
  POST /api/v1/whatsapp/embedded-signup/attempts/<id>/cancel/    CANCEL / ERROR de la ventana de Meta
  POST /api/v1/whatsapp/embedded-signup/attempts/<id>/resume/    retoma desde el último paso confirmado
  POST /api/v1/whatsapp/embedded-signup/channels/<id>/disconnect/ desconexión voluntaria (PR 3)

Con `WHATSAPP_EMBEDDED_SIGNUP_ENABLED=false` todo responde 404. Respuestas con
`Cache-Control: no-store`; nunca devuelven tokens, códigos ni digests.
Errores: `{code, detail, field, retryable}`.
"""
from __future__ import annotations

import uuid

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.accounts.permissions import HasBusinessMembership, HasEntitlement, HasPermission
from apps.business.entitlements import RECEPTION_AI_ENTITLEMENT

from .receptionist_config_views import ExplicitBusinessMatch
from .services import whatsapp_disconnection as wd
from .services import whatsapp_embedded_signup as es

_COMPLETE_FIELDS = frozenset({'attempt_token', 'code', 'event', 'waba_id', 'phone_number_id', 'meta_business_id'})
_CANCEL_FIELDS = frozenset({'attempt_token', 'event', 'current_step', 'error_code', 'meta_session_id'})


class EmbeddedSignupThrottle(ScopedRateThrottle):
    """Por usuario, solo POST."""
    scope_attr = 'signup_throttle_scope'


def _respond(body: dict, status: int = 200) -> Response:
    response = Response(body, status=status)
    response['Cache-Control'] = 'no-store'
    return response


def _error(error: es.EmbeddedSignupError) -> Response:
    return _respond(error.as_body(), error.status)


class _Base(APIView):
    permission_classes = [IsAuthenticated, ExplicitBusinessMatch, HasBusinessMembership, HasEntitlement, HasPermission]
    required_entitlement = RECEPTION_AI_ENTITLEMENT
    required_permission = 'manage_agent_channels'
    signup_throttle_scope = 'whatsapp_embedded_signup'

    def initial(self, request, *args, **kwargs):
        # La bandera apagada oculta la API antes de autenticar o tocar la base.
        if not es.embedded_signup_enabled():
            from django.http import Http404

            raise Http404
        super().initial(request, *args, **kwargs)

    def get_throttles(self):
        return [EmbeddedSignupThrottle()] if self.request.method == 'POST' else []

    def _body(self, request, allowed: frozenset[str]) -> dict:
        data = request.data
        if not isinstance(data, dict):
            raise es.EmbeddedSignupError('invalid_input', 'El cuerpo debe ser un objeto JSON.', status=400)
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise es.EmbeddedSignupError('invalid_input', 'Campo no admitido.', status=400, field=unknown[0])
        return dict(data)

    @staticmethod
    def _attempt_id(raw) -> uuid.UUID:
        try:
            return uuid.UUID(str(raw))
        except ValueError:
            raise es.EmbeddedSignupError('attempt_not_found', 'Intento inexistente para este comercio.',
                                         status=404) from None


class EmbeddedSignupReadinessView(_Base):
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        return _respond(es.readiness(request.business))


class EmbeddedSignupAttemptsView(_Base):
    http_method_names = ['post', 'options']

    def post(self, request):
        try:
            self._body(request, frozenset())
            started = es.start_attempt(business=request.business, actor=request.user)
        except es.EmbeddedSignupError as error:
            return _error(error)
        body = es.serialize(started.signup)
        body['attempt_token'] = started.attempt_token
        body['meta'] = es.readiness(request.business, with_state=False)['meta']
        return _respond(body, 201)


class EmbeddedSignupAttemptView(_Base):
    http_method_names = ['get', 'head', 'options']

    def get(self, request, attempt_id):
        try:
            signup = es.get_attempt(business=request.business, actor=request.user,
                                    attempt_id=self._attempt_id(attempt_id))
        except es.EmbeddedSignupError as error:
            return _error(error)
        return _respond(es.serialize(signup))


class EmbeddedSignupCompleteView(_Base):
    http_method_names = ['post', 'options']

    def post(self, request, attempt_id):
        try:
            data = self._body(request, _COMPLETE_FIELDS)
            outcome = es.complete_attempt(business=request.business, actor=request.user,
                                          attempt_id=self._attempt_id(attempt_id), data=data)
        except es.EmbeddedSignupError as error:
            return _error(error)
        return _respond(es.serialize(outcome.signup), es.http_status(outcome.signup, replay=outcome.replay))


class EmbeddedSignupCancelView(_Base):
    http_method_names = ['post', 'options']

    def post(self, request, attempt_id):
        try:
            data = self._body(request, _CANCEL_FIELDS)
            signup = es.cancel_attempt(business=request.business, actor=request.user,
                                       attempt_id=self._attempt_id(attempt_id), data=data)
        except es.EmbeddedSignupError as error:
            return _error(error)
        return _respond(es.serialize(signup))


class EmbeddedSignupResumeView(_Base):
    http_method_names = ['post', 'options']

    def post(self, request, attempt_id):
        try:
            self._body(request, frozenset())
            outcome = es.resume_attempt(business=request.business, actor=request.user,
                                        attempt_id=self._attempt_id(attempt_id))
        except es.EmbeddedSignupError as error:
            return _error(error)
        return _respond(es.serialize(outcome.signup), es.http_status(outcome.signup, replay=outcome.replay))


class EmbeddedSignupDisconnectView(_Base):
    """PR 3: `{"confirm": true}`. 200 terminada; 202 con la limpieza remota
    pendiente (el canal ya está desconectado en Mi Rubro). Idempotente."""
    http_method_names = ['post', 'options']

    def post(self, request, channel_id):
        try:
            data = self._body(request, frozenset({'confirm'}))
            try:
                parsed_id = uuid.UUID(str(channel_id))
            except ValueError:
                raise wd.DisconnectionError('channel_not_found', 'Número inexistente para este comercio.',
                                            status=404) from None
            outcome = wd.disconnect_channel(business=request.business, channel_id=parsed_id, actor=request.user,
                                            confirm=data.get('confirm'))
        except es.EmbeddedSignupError as error:
            return _error(error)
        except wd.DisconnectionError as error:
            return _respond(error.as_body(), error.status)
        except es.wa.WhatsAppAuthorizationError as error:
            status = 403 if error.code == 'actor_not_authorized' else 409
            return _respond({'code': error.code, 'detail': str(error), 'field': None, 'retryable': False}, status)
        disconnection = outcome.disconnection
        return _respond(wd.serialize(disconnection), 200 if disconnection.status == wd.Status.COMPLETED else 202)
