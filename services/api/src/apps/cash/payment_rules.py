"""CAJA-1: medios de pago que no se aceptan en cobros nuevos.

«Cuenta corriente» (`Payment.Method.ACCOUNT`) no tiene circuito todavía: no hay
cuenta del cliente que registre la deuda. Un pago con ese medio sumaría al
pagado (la venta quedaría saldada) sin cobro real y sin ingreso en Tesorería
(`treasury.sale_postings.NOT_MONEY_IN`). Hasta que exista ese circuito, ningún
camino que crea líneas de pago lo acepta para un intento **nuevo**:

- cobro en Caja (`cash.CashPaymentCreateSerializer`);
- venta nueva con líneas de pago: POS, Gestión y sincronización offline
  (`sales.SaleCreateSerializer`, que usan `pos_views` y la vista de ventas);
- cobro de órdenes de restaurante (`orders.OrderPaySerializer`).

El cobro masivo (`cash.services.collect_pending_session_sales`) registra
siempre efectivo. Los pagos históricos con ese medio se siguen leyendo. Los
reintentos equivalentes de operaciones ya registradas se reconocen antes de
esta regla en cada camino (clave de cobro, `client_order_id` del POS). El medio
nunca se convierte en efectivo ni en «Otro».
"""
from __future__ import annotations

from rest_framework.exceptions import APIException

from .models import Payment

UNAVAILABLE_FOR_NEW_PAYMENTS = frozenset({Payment.Method.ACCOUNT})

UNAVAILABLE_CODE = 'PAYMENT_METHOD_UNAVAILABLE'
UNAVAILABLE_MESSAGE = (
  '«Cuenta corriente» todavía no está disponible: no registra la deuda del cliente. '
  'Cobrá con otro medio o dejá el saldo pendiente.'
)


class PaymentMethodUnavailable(APIException):
  """400 con cuerpo plano (`detail`, `code`, `method`), sin escrituras."""

  status_code = 400
  default_code = 'payment_method_unavailable'
  default_detail = UNAVAILABLE_MESSAGE


def is_unavailable_for_new_payment(method: str | None) -> bool:
  return method in UNAVAILABLE_FOR_NEW_PAYMENTS


def unavailable_payload(method: str) -> dict:
  return {'detail': UNAVAILABLE_MESSAGE, 'code': UNAVAILABLE_CODE, 'method': method}


def reject_unavailable_method(method: str) -> None:
  raise PaymentMethodUnavailable(unavailable_payload(method))
