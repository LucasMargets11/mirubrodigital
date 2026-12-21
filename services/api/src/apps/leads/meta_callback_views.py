"""PROD-14 PR 3 — Callbacks públicos de Meta (sin sesión; los autentica la firma).

  POST /api/v1/meta/deauthorize/                  Deauthorize Callback URL (form `signed_request`)
  POST /api/v1/meta/data-deletion/                Data Deletion Request URL (form `signed_request`)
  GET  /api/v1/meta/data-deletion/<code>/         estado público de una solicitud

Con `META_DATA_CALLBACKS_ENABLED=false` (por defecto) responden 404. Firma
inválida ⇒ 400 sin detalle. Nunca se loguea ni se devuelve el `signed_request`
ni el id de usuario. Ver `services.meta_callbacks`.
"""
from __future__ import annotations

import logging

from django.conf import settings
from django.http import Http404
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from .services import meta_callbacks as mc

logger = logging.getLogger('apps.leads.meta_callbacks')


def _respond(body: dict, status: int = 200) -> Response:
    response = Response(body, status=status)
    response['Cache-Control'] = 'no-store'
    return response


class _MetaCallbackView(APIView):
    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'meta_callbacks'
    parser_classes = [FormParser, MultiPartParser]

    def initial(self, request, *args, **kwargs):
        if not getattr(settings, 'META_DATA_CALLBACKS_ENABLED', False):
            raise Http404
        super().initial(request, *args, **kwargs)

    def _payload(self, request) -> dict | None:
        try:
            return mc.parse_signed_request(request.data.get('signed_request'))
        except mc.SignedRequestError as exc:
            # Solo el motivo técnico: nunca el contenido.
            logger.warning('meta_callbacks rejected reason=%s', exc)
            return None


class MetaDeauthorizeView(_MetaCallbackView):
    http_method_names = ['post']

    def post(self, request):
        payload = self._payload(request)
        if payload is None:
            return _respond({'code': 'invalid_signed_request'}, 400)
        mc.handle_deauthorize(payload)
        return _respond({'ok': True})


class MetaDataDeletionView(_MetaCallbackView):
    http_method_names = ['post']

    def post(self, request):
        payload = self._payload(request)
        if payload is None:
            return _respond({'code': 'invalid_signed_request'}, 400)
        found = mc.handle_data_deletion(payload)
        # Contrato de Meta: exactamente url + confirmation_code.
        return _respond({'url': mc.status_url(found.confirmation_code), 'confirmation_code': found.confirmation_code})


class MetaDataDeletionStatusView(_MetaCallbackView):
    http_method_names = ['get', 'head']
    parser_classes: list = []

    def get(self, request, code):
        body = mc.deletion_status(code)
        if body is None:
            return _respond({'code': 'not_found'}, 404)
        return _respond(body)
