"""Transporte de emisión **exclusivo de API DEV** (resultado simulado, sin validez fiscal).

Único módulo con la ruta de `nuevo_encola`. No hay otra forma de construir un
sender real: `dev_enqueue_sender()` falla salvo con DEBUG,
`FISCAL_DEV_EMISSION_ENABLED` y ambiente DEV del negocio. Aun con el sender, el
envío exige una `DevEmissionAuthorization` vigente, de un solo uso y ligada al
hash del pedido revisado (`emission.dispatch`). Sin reintentos automáticos.

DEBUG=True no prueba que las credenciales sean de API DEV. Por eso la
autorización registra la confirmación del operador (plan API DEV activo, sin
enlace ARCA) y la conciliación pasa a revisión si en DEV aparece un CAE.
"""
from __future__ import annotations

from django.conf import settings

from . import emission
from .http_transport import https_post_json
from .models import DevEmissionAuthorization, FiscalSettings

ENQUEUE_PATH = '/facturacion/nuevo_encola'


class DevEmissionUnavailable(emission.EmissionBlocked):
    code = 'dev_emission_unavailable'


def dev_enqueue_sender(business) -> emission.Sender:
    codes = []
    if not emission.dev_emission_switch_on():
        codes.append('dev_emission_switch_off')
    fiscal = FiscalSettings.objects.filter(business=business).first()
    if fiscal is None or fiscal.environment != FiscalSettings.Environment.DEV:
        codes.append('environment_not_dev')
    if codes:
        raise DevEmissionUnavailable('El transporte DEV no está disponible.', codes=tuple(codes))
    url = settings.FISCAL_PROVIDER_BASE_URL.rstrip('/') + ENQUEUE_PATH

    def send(request: dict, timeout: float):
        return https_post_json(url, request, timeout)

    return send


def run_authorized_dev_emission(authorization_id, *, user=None) -> emission.DispatchResult:
    """Una sola solicitud, la autorizada. Nunca reintenta."""
    auth = DevEmissionAuthorization.objects.select_related('voucher', 'business').get(pk=authorization_id)
    sender = dev_enqueue_sender(auth.business)
    return emission.dispatch(auth.voucher_id, business=auth.business, sender=sender,
                             authorization_id=auth.pk, user=user)
