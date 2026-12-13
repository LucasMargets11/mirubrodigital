"""Cálculo de importes como lo hace TusFacturasAPP (página «redondeos»).

- Subtotal por alícuota = Σ cantidad × precio, sin redondear.
- IVA por alícuota = subtotal × tasa, redondeado a 2 decimales.
- Total = Σ subtotales redondeados + Σ IVA, a 2 decimales.
- Redondeo *round half even*.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal

from .constants import CENT, UNIT_PRICE_DECIMALS, VAT_RATE_FACTORS


def round_even(value: Decimal, quantum: Decimal = CENT) -> Decimal:
    return value.quantize(quantum, rounding=ROUND_HALF_EVEN)


@dataclass(frozen=True)
class Line:
    quantity: Decimal
    unit_price: Decimal  # sin IVA para A/B; final para C
    vat_rate: str        # código del proveedor ('21', '-1'…)


@dataclass(frozen=True)
class Totals:
    subtotals: dict[str, Decimal]   # sin redondear, por alícuota
    vat: dict[str, Decimal]         # redondeado, por alícuota
    net_total: Decimal
    vat_total: Decimal
    total: Decimal

    def as_dict(self) -> dict:
        return {
            'subtotals': {rate: str(value) for rate, value in self.subtotals.items()},
            'subtotals_rounded': {rate: str(round_even(value)) for rate, value in self.subtotals.items()},
            'vat': {rate: str(value) for rate, value in self.vat.items()},
            'net_total': str(self.net_total),
            'vat_total': str(self.vat_total),
            'total': str(self.total),
        }


def net_unit_price(line_amount: Decimal, quantity: Decimal, vat_rate: str, *, discriminate_vat: bool) -> Decimal:
    """Precio unitario a enviar a partir de lo cobrado en el renglón."""
    gross_unit = line_amount / quantity
    if discriminate_vat:
        gross_unit = gross_unit / (Decimal('1') + VAT_RATE_FACTORS[vat_rate])
    return round_even(gross_unit, UNIT_PRICE_DECIMALS)


def provider_totals(lines: list[Line], *, discriminate_vat: bool, global_discount: Decimal = Decimal('0')) -> Totals:
    """`global_discount` (bonificación sin IVA) solo se admite con una única
    alícuota: la preparación bloquea el resto de los casos."""
    subtotals: dict[str, Decimal] = {}
    for line in lines:
        subtotals[line.vat_rate] = subtotals.get(line.vat_rate, Decimal('0')) + line.quantity * line.unit_price
    if global_discount:
        if len(subtotals) != 1:
            raise ValueError('La bonificación global requiere una única alícuota.')
        (rate,) = subtotals
        subtotals[rate] -= global_discount

    vat: dict[str, Decimal] = {}
    for rate, subtotal in subtotals.items():
        factor = VAT_RATE_FACTORS[rate] if discriminate_vat else Decimal('0')
        vat[rate] = round_even(subtotal * factor)

    net_total = sum((round_even(value) for value in subtotals.values()), Decimal('0'))
    vat_total = sum(vat.values(), Decimal('0'))
    return Totals(
        subtotals=subtotals,
        vat=vat,
        net_total=net_total,
        vat_total=vat_total,
        total=round_even(net_total + vat_total),
    )
