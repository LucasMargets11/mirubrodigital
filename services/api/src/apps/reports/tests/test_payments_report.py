"""
GET /api/v1/reports/payments/ — reporte de pagos (no ranking de productos).

Fuente: líneas de pago cash.Payment, una fila por línea. Una venta dividida
aporta cada línea a su medio; nada se atribuye al medio resumido de la venta
(Sale.payment_method). Las ventas sin líneas de pago no aparecen (mismo
tratamiento que payments_breakdown de /reports/summary/).
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import Membership
from apps.business.models import Business, Subscription
from apps.cash.models import CashRegister, CashSession, Payment
from apps.sales.models import Sale, SaleItem

URL = '/api/v1/reports/payments/'
D = Decimal


class PaymentsReportTests(APITestCase):
  def setUp(self):
    self.user = get_user_model().objects.create_user(
      username='pagos-owner', email='pagos-owner@example.com', password='pass1234',
    )
    self.business = self._business('Pagos Demo')
    Membership.objects.create(user=self.user, business=self.business, role='owner')
    self.client.force_authenticate(user=self.user)
    self.client.cookies['bid'] = str(self.business.id)
    self.register = CashRegister.objects.create(business=self.business, name='Caja Pagos')
    self.session = CashSession.objects.create(
      business=self.business, register=self.register, opened_by=self.user, opening_cash_amount=D('0'),
    )
    today = timezone.now().date()
    self.params = {'from': (today - timedelta(days=2)).isoformat(), 'to': today.isoformat()}

  @staticmethod
  def _business(name: str) -> Business:
    business = Business.objects.create(name=name)
    Subscription.objects.create(business=business, plan='pro', status='active')
    return business

  def _sale(self, lines, *, business=None, session=None, summary=Sale.PaymentMethod.CASH, status_=Sale.Status.COMPLETED):
    business = business or self.business
    session = session if session is not None else self.session
    total = sum((D(amount) for _, amount in lines), D('0')) or D('100.00')
    sale = Sale.objects.create(
      business=business,
      number=Sale.objects.filter(business=business).count() + 1,
      status=status_, payment_method=summary,
      subtotal=total, discount=D('0'), total=total,
    )
    SaleItem.objects.create(
      sale=sale, product=None, product_name_snapshot='Producto',
      quantity=D('1'), unit_price=total, line_total=total,
    )
    for method, amount in lines:
      Payment.objects.create(
        business=business, sale=sale, session=session, method=method, amount=D(amount), created_by=self.user,
      )
    return sale

  def _breakdown(self, data):
    return {row['method']: row for row in data['breakdown']}

  def test_returns_payments_not_products(self):
    self._sale([('cash', '100.00')])
    resp = self.client.get(URL, self.params)
    self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
    self.assertEqual(set(resp.data), {'breakdown', 'results', 'count', 'next', 'previous'})
    self.assertNotIn('items', resp.data)
    row = resp.data['results'][0]
    self.assertEqual(row['method'], 'cash')
    self.assertEqual(row['method_label'], 'Efectivo')
    self.assertEqual(row['amount'], '100.00')

  def test_split_sale_is_broken_down_by_payment_line(self):
    # Venta dividida 300 efectivo + 500 «Otro» + 200 cuenta corriente; su medio
    # resumido es «other» (el mayor), pero cada línea va a su propio medio.
    sale = self._sale([('cash', '300.00'), ('other', '500.00'), ('account', '200.00')], summary=Sale.PaymentMethod.OTHER)
    self._sale([('cash', '50.00')])

    resp = self.client.get(URL, self.params)
    self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
    breakdown = self._breakdown(resp.data)
    self.assertEqual(breakdown['cash']['amount_total'], '350.00')
    self.assertEqual(breakdown['cash']['payments_count'], 2)
    self.assertEqual(breakdown['cash']['sales_count'], 2)
    # «Otro» y «Cuenta corriente» separados, con sus etiquetas.
    self.assertEqual(breakdown['other']['amount_total'], '500.00')
    self.assertEqual(breakdown['other']['method_label'], 'Otro')
    self.assertEqual(breakdown['account']['amount_total'], '200.00')
    self.assertEqual(breakdown['account']['method_label'], 'Cuenta corriente')
    self.assertEqual(breakdown['other']['sales_count'], 1)
    # Sin doble conteo: la suma del desglose = suma de líneas = 1.050.
    self.assertEqual(sum(D(r['amount_total']) for r in resp.data['breakdown']), D('1050.00'))
    self.assertEqual(resp.data['count'], 4)
    split_rows = [r for r in resp.data['results'] if r['sale_id'] == sale.id]
    self.assertEqual(sorted(r['method'] for r in split_rows), ['account', 'cash', 'other'])
    self.assertTrue(all(r['sale_total'] == '1000.00' for r in split_rows))

  def test_filters_keep_totals_coherent(self):
    self._sale([('cash', '300.00'), ('other', '500.00')], summary=Sale.PaymentMethod.OTHER)
    self._sale([('transfer', '70.00')], summary=Sale.PaymentMethod.TRANSFER)

    by_method = self.client.get(URL, {**self.params, 'method': 'other'})
    self.assertEqual([r['method'] for r in by_method.data['breakdown']], ['other'])
    self.assertEqual(by_method.data['count'], 1)

    by_register = self.client.get(URL, {**self.params, 'register_id': str(self.register.id)})
    self.assertEqual(by_register.data['count'], 3)
    other_register = CashRegister.objects.create(business=self.business, name='Caja 2')
    empty = self.client.get(URL, {**self.params, 'register_id': str(other_register.id)})
    self.assertEqual(empty.data['count'], 0)
    self.assertEqual(empty.data['breakdown'], [])

    # payment_method filtra por el medio resumido de la venta (contrato vigente).
    by_sale_method = self.client.get(URL, {**self.params, 'payment_method': 'transfer'})
    self.assertEqual(by_sale_method.data['count'], 1)
    self.assertEqual(by_sale_method.data['breakdown'][0]['amount_total'], '70.00')

  def test_status_and_date_rules(self):
    self._sale([('cash', '100.00')])
    cancelled = self._sale([('cash', '40.00')], status_=Sale.Status.CANCELLED)
    old = self._sale([('cash', '900.00')])
    Payment.objects.filter(sale=old).update(created_at=timezone.now() - timedelta(days=30))

    resp = self.client.get(URL, self.params)
    # Por defecto solo ventas completadas y dentro del rango (fecha del pago).
    self.assertEqual(self._breakdown(resp.data)['cash']['amount_total'], '100.00')

    with_cancelled = self.client.get(URL, {**self.params, 'status': 'completed,cancelled'})
    self.assertEqual(self._breakdown(with_cancelled.data)['cash']['amount_total'], '140.00')
    self.assertIn(cancelled.id, [r['sale_id'] for r in with_cancelled.data['results']])

  def test_scoped_to_current_business(self):
    self._sale([('cash', '100.00')])
    other = self._business('Pagos Ajenos')
    other_register = CashRegister.objects.create(business=other, name='Caja Ajena')
    other_session = CashSession.objects.create(business=other, register=other_register, opening_cash_amount=D('0'))
    self._sale([('cash', '999.00')], business=other, session=other_session)

    resp = self.client.get(URL, self.params)
    self.assertEqual(resp.data['count'], 1)
    self.assertEqual(self._breakdown(resp.data)['cash']['amount_total'], '100.00')

  def test_requires_view_reports_sales(self):
    cashier = get_user_model().objects.create_user(username='pagos-cajero', email='pagos-cajero@example.com', password='x')
    Membership.objects.create(user=cashier, business=self.business, role='cashier')
    self.client.force_authenticate(cashier)
    resp = self.client.get(URL, self.params)
    self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
