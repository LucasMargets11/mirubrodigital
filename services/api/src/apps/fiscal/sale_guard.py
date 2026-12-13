"""Protección de ventas con comprobante fiscal (diseño §13.1.3 y §13.1.4).

Se llama con la venta ya bloqueada (`select_for_update`) dentro de la misma
transacción que la anula o la modifica:
- con un comprobante `sending`, `queued`, `uncertain`, `review` o `issued` la
  operación se rechaza (con factura emitida, hasta la nota de crédito, F3);
- un borrador `draft` no la impide: pasa a `discarded` en esa transacción.
"""
from __future__ import annotations

from django.core.exceptions import ValidationError
from django.utils import timezone

BLOCKING_STATUSES = ('sending', 'queued', 'uncertain', 'review', 'issued')

MESSAGES = {
    'cancel': 'La venta tiene un comprobante fiscal enviado, emitido o sin resolver: no se puede anular.',
    'update': 'La venta tiene un comprobante fiscal enviado, emitido o sin resolver: no se puede modificar.',
}


class SaleFiscallyLocked(ValidationError):
    code = 'sale_fiscally_locked'


def guard_sale_change(sale, *, action: str) -> int:
    """Rechaza o descarta borradores. Devuelve cuántos borradores descartó."""
    from .models import ElectronicVoucher

    vouchers = ElectronicVoucher.objects.select_for_update().filter(sale_id=sale.pk)
    if vouchers.filter(status__in=BLOCKING_STATUSES).exists():
        raise SaleFiscallyLocked(MESSAGES[action], code='sale_fiscally_locked')
    now = timezone.now()
    reason = 'Venta anulada.' if action == 'cancel' else 'Cambió el descuento o el total de la venta.'
    return vouchers.filter(status=ElectronicVoucher.Status.DRAFT).update(
        status=ElectronicVoucher.Status.DISCARDED, updated_at=now, discarded_at=now, discard_reason=reason,
    )
