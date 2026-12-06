"""Cliente de TusFacturasAPP para F1: **solo** consulta de numeración.

No existe método de emisión en este bloque ni variable que lo habilite. El transporte se inyecta siempre: no hay transporte de red por
defecto, así que nada en F1 puede salir a internet sin que el código que lo
llama lo provea explícitamente.

Transporte: `transport(url, payload, timeout) -> (http_status, body_text)`;
puede lanzar `TransportTimeout` o `TransportError`.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Callable

from django.conf import settings

from .models import ElectronicVoucherAttempt, FiscalPointOfSale


class TransportError(Exception):
    """Error de red sin respuesta legible."""


class TransportTimeout(TransportError):
    """No hubo respuesta en el tiempo máximo."""


Transport = Callable[[str, dict, float], tuple[int, str]]


@dataclass(frozen=True)
class NumberingResult:
    outcome: str
    last_number: int | None = None
    errors: tuple[str, ...] = ()
    attempt_id: str | None = None

    @property
    def verified(self) -> bool:
        return self.outcome == ElectronicVoucherAttempt.Outcome.OK


class TusFacturasClient:
    NUMBERING_PATH = '/facturacion/numeracion'

    def __init__(self, transport: Transport, *, base_url: str | None = None, timeout: float | None = None):
        if transport is None:
            raise ValueError('El cliente fiscal requiere un transporte explícito.')
        self._transport = transport
        self._base_url = (base_url or settings.FISCAL_PROVIDER_BASE_URL).rstrip('/')
        self._timeout = timeout or settings.FISCAL_PROVIDER_TIMEOUT_SECONDS

    def last_number(self, point_of_sale: FiscalPointOfSale, *, voucher_type: str, user=None) -> NumberingResult:
        """Último número emitido para el tipo y punto de venta. Registra un
        intento sin credenciales. Falla antes de llamar si no hay clave."""
        credentials = point_of_sale.get_credentials()
        body = {'comprobante': {'tipo': voucher_type, 'operacion': 'V', 'punto_venta': str(point_of_sale.number)}}
        request = {**credentials, **body}

        started = time.monotonic()
        http_status = None
        parsed = None
        error_detail = ''
        try:
            http_status, text = self._transport(self._base_url + self.NUMBERING_PATH, request, self._timeout)
        except TransportTimeout:
            outcome, error_detail = ElectronicVoucherAttempt.Outcome.UNVERIFIED, 'timeout'
        except TransportError as exc:
            outcome, error_detail = ElectronicVoucherAttempt.Outcome.UNVERIFIED, f'transport_error:{type(exc).__name__}'
        else:
            outcome, parsed, error_detail = self._interpret(http_status, text)
        duration_ms = int((time.monotonic() - started) * 1000)

        last = None
        errors: tuple[str, ...] = ()
        if outcome == ElectronicVoucherAttempt.Outcome.OK:
            last = int(parsed['comprobante']['numero'])
        elif outcome == ElectronicVoucherAttempt.Outcome.PROVIDER_ERROR:
            errors = tuple(str(e) for e in (parsed.get('errores') or []) if str(e).strip())

        attempt = ElectronicVoucherAttempt.objects.create(
            business_id=point_of_sale.business_id,
            point_of_sale=point_of_sale,
            operation=ElectronicVoucherAttempt.Operation.NUMBERING,
            outcome=outcome,
            http_status=http_status,
            request_redacted=body,
            response_body=_strip_secrets(parsed, credentials),
            error_detail=error_detail[:500],
            duration_ms=duration_ms,
            created_by=user if getattr(user, 'is_authenticated', False) else None,
        )
        return NumberingResult(outcome=outcome, last_number=last, errors=errors, attempt_id=str(attempt.pk))

    @staticmethod
    def _interpret(http_status: int, text: str):
        if http_status != 200:
            return ElectronicVoucherAttempt.Outcome.UNVERIFIED, None, f'http_{http_status}'
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return ElectronicVoucherAttempt.Outcome.UNVERIFIED, None, 'unreadable_response'
        if not isinstance(parsed, dict):
            return ElectronicVoucherAttempt.Outcome.UNVERIFIED, None, 'unreadable_response'
        flag = str(parsed.get('error', '')).strip().upper()
        if flag == 'S':
            return ElectronicVoucherAttempt.Outcome.PROVIDER_ERROR, parsed, 'provider_error'
        comprobante = parsed.get('comprobante')
        numero = comprobante.get('numero') if isinstance(comprobante, dict) else None
        if flag == 'N' and isinstance(numero, int) and not isinstance(numero, bool) and numero >= 0:
            return ElectronicVoucherAttempt.Outcome.OK, parsed, ''
        return ElectronicVoucherAttempt.Outcome.UNVERIFIED, parsed, 'unexpected_response'


def _strip_secrets(value, credentials: dict):
    """Elimina de la respuesta cualquier valor igual a una credencial."""
    secrets = {v for v in credentials.values() if v}
    if isinstance(value, dict):
        return {k: _strip_secrets(v, credentials) for k, v in value.items() if k not in credentials}
    if isinstance(value, list):
        return [_strip_secrets(v, credentials) for v in value]
    if isinstance(value, str) and any(secret in value for secret in secrets):
        return '[redactado]'
    return value
