"""
CAJA-1 — protecciones del primer día en Caja.

Run with: python manage.py test apps.cash.tests.test_caja1_protections

1. Cerrar la caja nunca cobra deudas por omisión. Con `collect_pending_sales`
   explícito, el cierre exige la cantidad y el importe confirmados y registra
   exactamente eso, o nada.
2. «Cuenta corriente» (`account`) no se acepta en cobros nuevos por ningún
   camino que crea líneas de pago (Caja, venta nueva de POS/Gestión/offline,
   cobro de órdenes). Los históricos se leen y sus reintentos equivalentes se
   reconocen.

HTTP como las pantallas, salvo los históricos (anteriores a CAJA-1), que se
arman con la regla desactivada. Datos ficticios.
"""
import uuid
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase

from apps.cash.models import CashSession, Payment
from apps.cash.services import compute_session_totals
from apps.inventory.models import ProductStock, StockMovement
from apps.sales.models import Sale
from apps.treasury.models import Transaction
from apps.treasury.tests.test_gestion_collections import PAYMENTS, _Gestion

D = Decimal


def _snapshot(w):
  business = w.business
  return {
    'sales': Sale.objects.filter(business=business).count(),
    'payments': sorted(Payment.objects.filter(business=business).values_list('method', 'amount')),
    'treasury': sorted(Transaction.objects.filter(business=business).values_list('amount', flat=True)),
    'movements': StockMovement.objects.filter(business=business).count(),
    'stock': ProductStock.objects.get(product=w.product).quantity,
  }


class CloseNeverCollectsByDefaultTests(_Gestion, TestCase):
  """Venta de Gestión de $1.000 con $300 cobrados: deuda de $700."""

  def setUp(self):
    self.setup_world()
    self.sale = self.gestion_sale()
    self.assertEqual(self.collect(self.sale, 'cash', '300').status_code, 201)
    self.url = f'/api/v1/cash/sessions/{self.w.session.pk}/close/'

  def _close(self, body, fmt='json'):
    return self.client.post(self.url, body, format=fmt)

  def test_close_without_the_flag_keeps_the_debt_and_writes_no_payment(self):
    before = _snapshot(self.w)
    response = self._close({'closing_cash_counted': '400.00'})
    self.assertEqual(response.status_code, 200, response.data)
    self.assertIsNone(response.data['collection_summary'])
    self.w.session.refresh_from_db()
    self.assertEqual(self.w.session.status, CashSession.Status.CLOSED)
    self.assertEqual(self.w.session.difference_amount, D('0'))  # 100 inicial + 300 cobrados
    self.assertEqual(self.client.get(f'/api/v1/sales/{self.sale.pk}/').data['balance'], '700.00')
    self.assertEqual(_snapshot(self.w), before)

  def test_form_encoded_close_without_the_flag_does_not_collect(self):
    before = _snapshot(self.w)
    response = self._close({'closing_cash_counted': '400.00'}, fmt='multipart')
    self.assertEqual(response.status_code, 200, response.data)
    self.assertEqual(_snapshot(self.w), before)

  def test_flag_without_confirmation_is_rejected_without_closing(self):
    before = _snapshot(self.w)
    response = self._close({'closing_cash_counted': '1100.00', 'collect_pending_sales': True})
    self.assertEqual(response.status_code, 400, response.data)
    self.assertEqual(response.data['code'], 'PENDING_COLLECTION_NOT_CONFIRMED')
    self.w.session.refresh_from_db()
    self.assertEqual(self.w.session.status, CashSession.Status.OPEN)
    self.assertEqual(_snapshot(self.w), before)

  def test_confirmation_that_no_longer_matches_writes_nothing(self):
    before = _snapshot(self.w)
    for count, total in ((1, '500.00'), (2, '700.00')):
      response = self._close({
        'closing_cash_counted': '1100.00', 'collect_pending_sales': True,
        'confirmed_pending_count': count, 'confirmed_pending_total': total,
      })
      self.assertEqual(response.status_code, 409, response.data)
      self.assertEqual(
        (response.data['code'], response.data['pending_sales_count'], response.data['pending_sales_total']),
        ('PENDING_SALES_CHANGED', '1', '700.00'),
      )
    self.w.session.refresh_from_db()
    self.assertEqual(self.w.session.status, CashSession.Status.OPEN)
    self.assertEqual(_snapshot(self.w), before)

  def test_confirmed_collection_registers_exactly_what_was_shown_once(self):
    before = _snapshot(self.w)
    response = self._close({
      'closing_cash_counted': '1100.00', 'collect_pending_sales': True,
      'confirmed_pending_count': 1, 'confirmed_pending_total': '700.00',
    })
    self.assertEqual(response.status_code, 200, response.data)
    summary = response.data['collection_summary']
    self.assertEqual((summary['collected_count'], summary['total_collected']), (1, '700.00'))
    after = _snapshot(self.w)
    self.assertEqual(after['payments'], sorted(before['payments'] + [('cash', D('700.00'))]))
    self.assertEqual(after['treasury'], sorted(before['treasury'] + [D('700.00')]))
    self.assertEqual(self.client.get(f'/api/v1/sales/{self.sale.pk}/').data['balance'], '0.00')
    self.w.session.refresh_from_db()
    self.assertEqual((self.w.session.expected_cash_total, self.w.session.difference_amount), (D('1100'), D('0')))
    # Reintento del mismo cierre: la caja ya está cerrada y no se cobra de nuevo.
    retry = self._close({
      'closing_cash_counted': '1100.00', 'collect_pending_sales': True,
      'confirmed_pending_count': 1, 'confirmed_pending_total': '700.00',
    })
    self.assertEqual(retry.status_code, 400, retry.data)
    self.assertEqual(_snapshot(self.w), after)

  def test_explicit_bulk_collection_keeps_working(self):
    response = self.client.post(f'/api/v1/cash/sessions/{self.w.session.pk}/collect-pending/', {}, format='json')
    self.assertEqual(response.status_code, 200, response.data)
    self.assertEqual((response.data['result']['collected_count'], response.data['result']['total_collected']), (1, '700.00'))
    self.assertEqual(compute_session_totals(self.w.session)['pending_sales_count'], 0)


class AccountIsNotAcceptedForNewPaymentsTests(_Gestion, TestCase):

  def setUp(self):
    self.setup_world()

  def test_caja_collection_with_account_is_rejected_without_writes(self):
    sale = self.gestion_sale()
    before = _snapshot(self.w)
    for key in (None, str(uuid.uuid4())):
      response = self.collect(sale, 'account', '1000', key=key)
      self.assertEqual(response.status_code, 400, response.data)
      self.assertEqual(response.data['code'], 'PAYMENT_METHOD_UNAVAILABLE')
    self.assertEqual(self.client.get(f'/api/v1/sales/{sale.pk}/').data['balance'], '1000.00')
    self.assertEqual(_snapshot(self.w), before)
    self.assertEqual(compute_session_totals(self.w.session)['cash_expected_total'], D('100'))

  def test_historical_account_collection_is_read_and_its_retry_recognized(self):
    sale = self.gestion_sale()
    key = str(uuid.uuid4())
    with patch('apps.cash.serializers.is_unavailable_for_new_payment', return_value=False):
      first = self.collect(sale, 'account', '400', key=key)  # anterior a CAJA-1
    self.assertEqual(first.status_code, 201, first.data)
    before = _snapshot(self.w)
    retry = self.collect(sale, 'account', '400', key=key)
    self.assertEqual((retry.status_code, retry.data['duplicate'], retry.data['id']), (200, True, first.data['id']))
    self.assertEqual(_snapshot(self.w), before)
    detail = self.client.get(f'/api/v1/sales/{sale.pk}/').data
    self.assertEqual([(p['method'], p['method_label']) for p in detail['payments']], [('account', 'Cuenta corriente')])
    # Lo que queda se cobra con un medio real.
    self.assertEqual(self.collect(sale, 'cash', '600').status_code, 201)

  def test_new_sale_with_account_line_is_rejected_without_writes(self):
    before = _snapshot(self.w)
    response = self.client.post('/api/v1/sales/', {
      'items': [{'product_id': str(self.w.product.pk), 'quantity': '1', 'unit_price': '1000'}],
      'payments': [{'method': 'cash', 'amount': '400'}, {'method': 'account', 'amount': '600'}],
      'cash_session_id': str(self.w.session.pk),
    }, format='json')
    self.assertEqual(response.status_code, 400, response.data)
    self.assertEqual(response.data['error']['code'], 'PAYMENT_METHOD_UNAVAILABLE')
    self.assertEqual(_snapshot(self.w), before)
