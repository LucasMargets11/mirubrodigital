"""Cálculo como TusFacturasAPP (página «redondeos»). Resultados escritos a mano."""
from decimal import Decimal as D

from django.test import SimpleTestCase

from apps.fiscal.calculation import Line, net_unit_price, provider_totals, round_even


class RoundEvenTests(SimpleTestCase):
    def test_half_even(self):
        self.assertEqual(round_even(D('66.165')), D('66.16'))
        self.assertEqual(round_even(D('66.115')), D('66.12'))
        self.assertEqual(round_even(D('1.9005')), D('1.90'))


class ProviderExamplesTests(SimpleTestCase):
    def test_documented_example_single_rate(self):
        # Precio final $80: neto 66,165 y ajuste −0,050 al 21 %.
        totals = provider_totals(
            [Line(D('1'), D('66.165'), '21'), Line(D('1'), D('-0.050'), '21')], discriminate_vat=True,
        )
        self.assertEqual(totals.subtotals['21'], D('66.115'))
        self.assertEqual(totals.net_total, D('66.12'))
        self.assertEqual(totals.vat['21'], D('13.88'))
        self.assertEqual(totals.total, D('80.00'))

    def test_documented_example_two_rates(self):
        totals = provider_totals(
            [Line(D('1'), D('66.165'), '21'), Line(D('1'), D('18.100'), '10.5'), Line(D('1'), D('-0.050'), '21')],
            discriminate_vat=True,
        )
        self.assertEqual(totals.vat, {'21': D('13.88'), '10.5': D('1.90')})
        self.assertEqual(totals.net_total, D('84.22'))
        self.assertEqual(totals.total, D('100.00'))


class SaleAmountsTests(SimpleTestCase):
    def test_fractional_quantity(self):
        # 1,75 × $999,99 cobrado como $1749,98 (21 %).
        price = net_unit_price(D('1749.98'), D('1.75'), '21', discriminate_vat=True)
        self.assertEqual(price, D('826.437'))
        totals = provider_totals([Line(D('1.75'), price, '21')], discriminate_vat=True)
        self.assertEqual(totals.subtotals['21'], D('1446.26475'))
        self.assertEqual(totals.net_total, D('1446.26'))
        self.assertEqual(totals.vat['21'], D('303.72'))
        self.assertEqual(totals.total, D('1749.98'))

    def test_several_rates_exempt_and_untaxed(self):
        lines = [
            Line(D('1'), net_unit_price(D('121.00'), D('1'), '21', discriminate_vat=True), '21'),
            Line(D('2'), net_unit_price(D('221.00'), D('2'), '10.5', discriminate_vat=True), '10.5'),
            Line(D('1'), net_unit_price(D('50.00'), D('1'), '-1', discriminate_vat=True), '-1'),
            Line(D('1'), net_unit_price(D('30.00'), D('1'), '-2', discriminate_vat=True), '-2'),
        ]
        self.assertEqual([line.unit_price for line in lines], [D('100.000'), D('100.000'), D('50.000'), D('30.000')])
        totals = provider_totals(lines, discriminate_vat=True)
        self.assertEqual(totals.vat, {'21': D('21.00'), '10.5': D('21.00'), '-1': D('0.00'), '-2': D('0.00')})
        self.assertEqual(totals.net_total, D('380.00'))
        self.assertEqual(totals.vat_total, D('42.00'))
        self.assertEqual(totals.total, D('422.00'))

    def test_invoice_c_final_prices(self):
        lines = [
            Line(D('1.5'), net_unit_price(D('150.00'), D('1.5'), '0', discriminate_vat=False), '0'),
            Line(D('3'), net_unit_price(D('100.00'), D('3'), '0', discriminate_vat=False), '0'),
        ]
        self.assertEqual(lines[1].unit_price, D('33.333'))
        totals = provider_totals(lines, discriminate_vat=False)
        self.assertEqual(totals.vat_total, D('0'))
        self.assertEqual(totals.total, D('250.00'))  # 249,999 → 250,00
        discounted = provider_totals(lines, discriminate_vat=False, global_discount=D('10.00'))
        self.assertEqual(discounted.total, D('240.00'))

    def test_single_rate_global_discount(self):
        lines = [Line(D('1'), D('1000.000'), '21'), Line(D('2'), D('1000.000'), '21')]
        totals = provider_totals(lines, discriminate_vat=True, global_discount=D('300.00'))
        self.assertEqual(totals.net_total, D('2700.00'))
        self.assertEqual(totals.vat['21'], D('567.00'))
        self.assertEqual(totals.total, D('3267.00'))

    def test_global_discount_requires_single_rate(self):
        with self.assertRaises(ValueError):
            provider_totals([Line(D('1'), D('1'), '21'), Line(D('1'), D('1'), '10.5')],
                            discriminate_vat=True, global_discount=D('0.10'))
