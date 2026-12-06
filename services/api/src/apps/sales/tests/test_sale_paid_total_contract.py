"""
Bloque PR (A5) — `paid_total` y `balance` con el contrato monetario de la venta.

Run with: python manage.py test apps.sales.tests.test_sale_paid_total_contract

`total`, `subtotal` y `discount` salen como texto con dos decimales
(DecimalField de DRF). `paid_total` y `balance` eran SerializerMethodField que
devolvían Decimal y llegaban al JSON como número (`1200.0`). Se compara la
respuesta HTTP final (`response.content`), no `response.data`. El cálculo de lo
pagado no cambia.
"""
from __future__ import annotations

import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import Membership
from apps.business.models import Business, Subscription
from apps.cash.models import CashSession, Payment
from apps.sales.models import Sale, SaleItem

D = Decimal
SALES_LIST = '/api/v1/sales/'
REPORT_SALES = '/api/v1/reports/sales/'


class SalePaidTotalContractTests(TestCase):

  def setUp(self):
    self.business = Business.objects.create(name='Pinturería Contrato', default_service='gestion', status='active')
    Subscription.objects.create(business=self.business, plan='pro', status='active')
    self.user = get_user_model().objects.create_user(
      username='contrato-owner', email='contrato-owner@example.com', password='x-pass-1234',
    )
    Membership.objects.create(user=self.user, business=self.business, role='owner')
    self.client = APIClient()
    self.client.force_authenticate(user=self.user)
    self.client.cookies['bid'] = str(self.business.id)
    self.session = CashSession.objects.create(business=self.business, opened_by=self.user, opening_cash_amount=D('0'))

    self.unpaid = self._sale('1200.00', [])
    self.single = self._sale('1200.00', [('cash', '1200.00')])
    self.split = self._sale('1000.00', [('cash', '300.50'), ('debit', '200.00'), ('other', '100.00')])

  def _sale(self, total, lines):
    total = D(total)
    sale = Sale.objects.create(
      business=self.business,
      number=Sale.objects.filter(business=self.business).count() + 1,
      status=Sale.Status.COMPLETED, payment_method=Sale.PaymentMethod.CASH,
      subtotal=total, discount=D('0'), total=total, cash_session=self.session,
    )
    SaleItem.objects.create(
      sale=sale, product=None, product_name_snapshot='Látex',
      quantity=D('1'), unit_price=total, line_total=total,
    )
    for method, amount in lines:
      Payment.objects.create(business=self.business, sale=sale, session=self.session, method=method, amount=D(amount))
    return sale

  EXPECTED = {
    # nombre: (total, paid_total, balance)
    'unpaid': ('1200.00', '0.00', '1200.00'),
    'single': ('1200.00', '1200.00', '0.00'),
    'split': ('1000.00', '600.50', '399.50'),
  }

  def _assert_rows(self, rows_by_id):
    for name, (total, paid, balance) in self.EXPECTED.items():
      row = rows_by_id[str(getattr(self, name).id)]
      self.assertEqual(row['total'], total, name)
      # Texto, siempre dos decimales, incluso "0.00".
      self.assertEqual(row['paid_total'], paid, name)
      self.assertEqual(row['balance'], balance, name)
      self.assertIsInstance(row['paid_total'], str, name)
      self.assertIsInstance(row['balance'], str, name)

  def test_sales_list_http_response(self):
    resp = self.client.get(SALES_LIST)
    self.assertEqual(resp.status_code, 200, resp.content)
    body = json.loads(resp.content)
    rows = body['results'] if isinstance(body, dict) else body
    self._assert_rows({row['id']: row for row in rows})

  def test_sale_detail_http_response(self):
    for name, (_, paid, balance) in self.EXPECTED.items():
      resp = self.client.get(f'{SALES_LIST}{getattr(self, name).id}/')
      self.assertEqual(resp.status_code, 200, resp.content)
      body = json.loads(resp.content)
      self.assertEqual((body['paid_total'], body['balance']), (paid, balance), name)

  def test_reports_sales_list_http_response(self):
    resp = self.client.get(REPORT_SALES, {'status': 'completed'})
    self.assertEqual(resp.status_code, 200, resp.content)
    self._assert_rows({row['id']: row for row in json.loads(resp.content)['results']})

  def test_calculation_unchanged_and_records_untouched(self):
    before = list(Payment.objects.order_by('id').values_list('id', 'amount', 'method'))
    self.client.get(SALES_LIST)
    self.client.get(REPORT_SALES)
    self.assertEqual(list(Payment.objects.order_by('id').values_list('id', 'amount', 'method')), before)
