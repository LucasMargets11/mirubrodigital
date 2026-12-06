"""
Idempotencia de POST /api/v1/pos/sales/ por `client_order_id` (bloques TJ / TJ.1).

Encontrar la clave no basta para declarar éxito: el reintento tiene que traer
el mismo contenido comercial que la venta registrada. Si lo trae, se devuelve
la venta existente (aunque su caja ya esté cerrada). Si no, es un conflicto
explícito (409): la venta del servidor no se toca y no se crea otra.

Comparación canónica, siempre contra datos persistidos y nunca contra el
catálogo actual:

- renglones: producto, cantidad (2 decimales) y precio unitario **solo si el
  reintento lo envía**. La venta offline no envía `unit_price`: el servidor
  usó el precio del catálogo al crearla, y reconstruirlo hoy desde el catálogo
  sería inventar el dato. Sin precio enviado, el precio no se compara;
- descuento (2 decimales; ausente = 0);
- cliente (`customer_id`; ausente = sin cliente);
- líneas de pago: medio, importe (2 decimales) y referencia (ausente = '').
  Un reintento sin `payments` (contrato heredado) se compara contra el medio
  resumido `payment_method` y exige que la venta no tenga líneas de pago.

No se comparan número, totales calculados, fechas, caja, operador, notas ni
`source`: los genera el servidor o no son contenido comercial.

Renglones y pagos se comparan como multiconjuntos (el orden no importa); 1.5 y
"1.50" son la misma cantidad. Un producto borrado deja el renglón sin producto
y la comparación da conflicto: política conservadora, no se adivina.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from rest_framework import serializers

from apps.business.models import CommercialSettings
from apps.cash.models import Payment

from .models import Sale
from .serializers import SaleCreateItemSerializer, SalePaymentLineInputSerializer

CENT = Decimal('0.01')

IDEMPOTENCY_CONFLICT = 'IDEMPOTENCY_CONFLICT'
CONFLICT_MESSAGE = (
    'Ya existe una venta registrada con esta clave y un contenido distinto. '
    'Revisá la venta antes de volver a enviarla.'
)


def _cents(value: Any) -> Decimal:
    return Decimal(value).quantize(CENT)


class _RetryContentSerializer(serializers.Serializer):
    """Lee el contenido comercial del reintento sin validar reglas del negocio.

    No consulta caja, stock ni cliente: solo forma y tipos, para poder comparar
    aunque la venta ya no pudiera crearse hoy (p. ej. caja cerrada).
    """

    items = SaleCreateItemSerializer(many=True)
    payments = SalePaymentLineInputSerializer(many=True, required=False)
    discount = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, default=Decimal('0'))
    customer_id = serializers.UUIDField(required=False, allow_null=True)
    payment_method = serializers.ChoiceField(choices=Sale.PaymentMethod.choices, required=False)


def _request_content(data, business) -> Optional[dict]:
    serializer = _RetryContentSerializer(
        data=data,
        context={'commercial_settings': CommercialSettings.objects.for_business(business)},
    )
    if not serializer.is_valid():
        return None
    vd = serializer.validated_data
    items = sorted(
        (
            str(item['product_id']),
            _cents(item['quantity']),
            _cents(item['unit_price']) if item.get('unit_price') is not None else None,
        )
        for item in vd['items']
    )
    payments = vd.get('payments')
    return {
        'items': items,
        'discount': _cents(vd.get('discount') or 0),
        'customer': str(vd['customer_id']) if vd.get('customer_id') else None,
        'payments': (
            sorted((p['method'], _cents(p['amount']), p.get('reference') or '') for p in payments)
            if payments
            else None
        ),
        'payment_method': vd.get('payment_method', Sale.PaymentMethod.CASH),
    }


def _stored_content(sale: Sale) -> dict:
    items = sorted(
        (str(item.product_id) if item.product_id else '', _cents(item.quantity), _cents(item.unit_price))
        for item in sale.items.all()
    )
    payments = sorted(
        (p.method, _cents(p.amount), p.reference or '')
        for p in Payment.objects.filter(sale=sale)
    )
    return {
        'items': items,
        'discount': _cents(sale.discount or 0),
        'customer': str(sale.customer_id) if sale.customer_id else None,
        'payments': payments,
        'payment_method': sale.payment_method,
    }


def _items_match(requested: list, stored: list) -> bool:
    if len(requested) != len(stored):
        return False
    # Sin precio enviado se ignora el precio guardado; con precio, debe coincidir.
    unpriced = sorted((product, qty) for product, qty, _ in requested)
    if unpriced != sorted((product, qty) for product, qty, _ in stored):
        return False
    if all(price is None for _, _, price in requested):
        return True
    remaining = list(stored)
    for product, qty, price in requested:
        match = next(
            (row for row in remaining if row[0] == product and row[1] == qty and (price is None or row[2] == price)),
            None,
        )
        if match is None:
            return False
        remaining.remove(match)
    return True


def compare_retry(data, sale: Sale) -> list[str]:
    """Campos en los que el reintento difiere de la venta registrada ([] = equivalente)."""
    try:
        requested = _request_content(data, sale.business)
    except (InvalidOperation, TypeError, ValueError):
        requested = None
    if requested is None:
        return ['payload']
    stored = _stored_content(sale)
    differences: list[str] = []
    if not _items_match(requested['items'], stored['items']):
        differences.append('items')
    if requested['discount'] != stored['discount']:
        differences.append('discount')
    if requested['customer'] != stored['customer']:
        differences.append('customer_id')
    if requested['payments'] is not None:
        if requested['payments'] != stored['payments']:
            differences.append('payments')
    elif stored['payments'] or requested['payment_method'] != stored['payment_method']:
        differences.append('payments')
    return differences


def conflict_payload(sale: Sale, fields: list[str]) -> dict:
    return {
        'error': {
            'code': IDEMPOTENCY_CONFLICT,
            'message': CONFLICT_MESSAGE,
            'fields': fields,
            'server_id': str(sale.pk),
        },
    }
