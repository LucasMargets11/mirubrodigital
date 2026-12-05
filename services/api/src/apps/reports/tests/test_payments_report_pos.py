"""
Bloque PR — reportes de cobros del POS (A3 filtros de medios, A4 caja/operador).

Run with: python manage.py test apps.reports.tests.test_payments_report_pos

- `method` del reporte de Pagos filtra líneas `cash.Payment` por su medio
  canónico (los 7 de `Payment.Method`), sin atribuirle a la línea el total de
  la venta. Totales, conteo y paginación salen del conjunto filtrado.
- `payment_method` de los reportes por venta es `Sale.PaymentMethod`. Un valor
  desconocido, o `method` en un reporte por venta, responde 400.
- `operator`: usuario de Gestión (`created_by`) o empleado POS que creó la venta
  (`Sale.created_by_employee`, misma sesión). Sin evidencia → null. Nunca quien
  consulta, el dueño ni quien abrió la caja.

Datos ficticios. Las ventas POS se crean por HTTP real (`POST /api/v1/pos/sales/`).
"""
from __future__ import annotations

import json
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import EmployeeProfile, Membership
from apps.business.models import CommercialSettings, Subscription
from apps.cash.models import CashRegister, CashSession, Payment
from apps.inventory.services import ensure_stock_record, get_primary_stock_location
from apps.sales.models import Sale, SaleItem
# Importado como módulo: no re-ejecutar sus clases dentro de esta suite.
from apps.sales.tests import test_pos_offline_bootstrap as pos

PAYMENTS = '/api/v1/reports/payments/'
SALES = '/api/v1/reports/sales/'
SUMMARY = '/api/v1/reports/summary/'
PRODUCTS = '/api/v1/reports/products/'
POS_OPEN = '/api/v1/pos/cash/open/'
POS_SALES = '/api/v1/pos/sales/'
D = Decimal

LINE_METHODS = ['cash', 'debit', 'credit', 'transfer', 'wallet', 'account', 'other']


def _body(response):
  """Respuesta HTTP final (JSON renderizado), no `response.data`."""
  return json.loads(response.content)


class PaymentsReportPosTests(TestCase):

  def setUp(self):
    suffix = uuid.uuid4().hex[:6]
    self.business = pos._make_business(name=f'Pinturería PR {suffix}', service='gestion')
    Subscription.objects.create(business=self.business, plan='pro', status='active')
    commercial = CommercialSettings.objects.for_business(self.business)
    commercial.allow_sell_without_stock = False
    commercial.block_sales_if_no_open_cash_session = False
    commercial.require_customer_for_sales = False
    commercial.save()

    self.owner = get_user_model().objects.create_user(
      username=f'pr-owner-{suffix}', email=f'pr-owner-{suffix}@example.com', password='x-pass-1234',
      first_name='Dueña', last_name='Ficticia',
    )
    Membership.objects.create(user=self.owner, business=self.business, role='owner')
    self.gestion = self._client(self.owner, self.business)

    self.employee = pos._make_employee(self.business, code=f'CAJA-{suffix}')
    self.pos = pos._employee_client(self.employee, self.business)
    self.product = pos._make_product(self.business, name='Rodillo', price='1000.00')
    stock = ensure_stock_record(self.business, self.product, location=get_primary_stock_location(self.business))
    stock.quantity = D('100')
    stock.save(update_fields=['quantity', 'updated_at'])

    today = timezone.localdate()
    self.params = {'from': (today - timedelta(days=1)).isoformat(), 'to': (today + timedelta(days=1)).isoformat()}

  # ── helpers ─────────────────────────────────────────────────────────────

  @staticmethod
  def _client(user, business) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    client.cookies['bid'] = str(business.id)
    return client

  def _open_pos_session(self) -> CashSession:
    resp = self.pos.post(POS_OPEN, {'opening_cash_amount': '0.00'}, format='json')
    self.assertEqual(resp.status_code, 201, resp.data)
    return CashSession.objects.get(pk=resp.data['session']['id'])

  def _pos_sell(self, payments, quantity='1') -> Sale:
    resp = self.pos.post(
      POS_SALES,
      {'items': [{'product_id': str(self.product.pk), 'quantity': quantity}], 'payments': payments},
      format='json',
    )
    self.assertEqual(resp.status_code, 201, resp.data)
    return Sale.objects.get(pk=resp.data['sale']['id'])

  def _raw_sale(self, lines, *, business=None, session=None, created_by=None, employee=None, payment_user=None):
    """Venta escrita directo en la base (históricos o casos sin endpoint)."""
    business = business or self.business
    total = sum((D(amount) for _, amount in lines), D('0'))
    sale = Sale.objects.create(
      business=business,
      number=Sale.objects.filter(business=business).count() + 1,
      status=Sale.Status.COMPLETED,
      payment_method=Sale.PaymentMethod.CASH,
      subtotal=total, discount=D('0'), total=total,
      created_by=created_by, created_by_employee=employee, cash_session=session,
    )
    SaleItem.objects.create(
      sale=sale, product=None, product_name_snapshot='Pincel',
      quantity=D('1'), unit_price=total, line_total=total,
    )
    for method, amount in lines:
      Payment.objects.create(
        business=business, sale=sale, session=session, method=method, amount=D(amount), created_by=payment_user,
      )
    return sale

  def _rows(self, **params):
    resp = self.gestion.get(PAYMENTS, {**self.params, **params})
    self.assertEqual(resp.status_code, 200, resp.content)
    return _body(resp)

  # ── A3: filtros de medio ────────────────────────────────────────────────

  def test_every_line_method_filters_only_its_lines(self):
    self._open_pos_session()
    # Una venta por medio; los 7 medios llegan por el POS real. `account` es
    # una venta histórica (CAJA-1 rechaza ese medio en pagos nuevos): el
    # reporte la sigue leyendo y filtrando.
    for method in LINE_METHODS:
      with patch('apps.sales.serializers.is_unavailable_for_new_payment', return_value=False):
        self._pos_sell([{'method': method, 'amount': '1000.00'}])

    for method in LINE_METHODS:
      data = self._rows(method=method)
      self.assertEqual(data['count'], 1, method)
      self.assertEqual([r['method'] for r in data['results']], [method])
      self.assertEqual([b['method'] for b in data['breakdown']], [method])
      self.assertEqual(data['breakdown'][0]['amount_total'], '1000.00')

    # wallet / account / other no se mezclan entre sí.
    several = self._rows(method='wallet,other')
    self.assertEqual(sorted(r['method'] for r in several['results']), ['other', 'wallet'])
    self.assertEqual(several['count'], 2)

  def test_split_sale_filter_returns_only_matching_lines_with_their_amounts(self):
    self._open_pos_session()
    split = self._pos_sell(
      [
        {'method': 'cash', 'amount': '300.00'},
        {'method': 'wallet', 'amount': '1200.00'},
        {'method': 'other', 'amount': '500.00'},
      ],
      quantity='2',
    )
    self._pos_sell([{'method': 'cash', 'amount': '1000.00'}])

    wallet = self._rows(method='wallet')
    self.assertEqual(wallet['count'], 1)
    row = wallet['results'][0]
    self.assertEqual(row['sale_id'], str(split.id))
    self.assertEqual(row['amount'], '1200.00')          # la línea, no la venta
    self.assertEqual(row['sale_total'], '2000.00')      # solo informativo
    self.assertEqual(wallet['breakdown'], [{
      'method': 'wallet', 'method_label': 'Billetera',
      'amount_total': '1200.00', 'payments_count': 1, 'sales_count': 1,
    }])

    cash = self._rows(method='cash')
    self.assertEqual(cash['count'], 2)
    self.assertEqual(cash['breakdown'][0]['amount_total'], '1300.00')

    # Paginación sobre el conjunto filtrado.
    page = self._rows(method='cash', limit=1)
    self.assertEqual(page['count'], 2)
    self.assertEqual(len(page['results']), 1)
    self.assertIsNotNone(page['next'])

  def test_invalid_filters_are_rejected_not_ignored(self):
    cases = [
      (PAYMENTS, {'method': 'card'}, 'method'),            # card no es un medio de línea
      (PAYMENTS, {'method': 'cash,bitcoin'}, 'method'),
      (PAYMENTS, {'payment_method': 'wallet'}, 'payment_method'),
      (SALES, {'payment_method': 'wallet'}, 'payment_method'),
      (SALES, {'payment_method': 'account'}, 'payment_method'),
      (SALES, {'method': 'debit'}, 'method'),               # medio de línea en reporte por venta
      (SUMMARY, {'payment_method': 'wallet'}, 'payment_method'),
      (SUMMARY, {'method': 'wallet'}, 'method'),
      (PRODUCTS, {'payment_method': 'account'}, 'payment_method'),
    ]
    for url, params, key in cases:
      resp = self.gestion.get(url, {**self.params, **params})
      self.assertEqual(resp.status_code, 400, (url, params, resp.content))
      self.assertIn(key, _body(resp), (url, params))

  def test_sale_level_reports_keep_card_contract(self):
    self._open_pos_session()
    debit = self._pos_sell([{'method': 'debit', 'amount': '1000.00'}])
    credit = self._pos_sell([{'method': 'credit', 'amount': '1000.00'}])
    self._pos_sell([{'method': 'cash', 'amount': '1000.00'}])

    # Reporte por venta: débito y crédito son «Tarjeta» (Sale.PaymentMethod.CARD).
    resp = self.gestion.get(SALES, {**self.params, 'payment_method': 'card'})
    self.assertEqual(resp.status_code, 200, resp.content)
    data = _body(resp)
    self.assertEqual(data['count'], 2)
    self.assertEqual({r['id'] for r in data['results']}, {str(debit.id), str(credit.id)})

    # Reporte de pagos: débito y crédito separados.
    self.assertEqual(self._rows(method='debit')['count'], 1)
    self.assertEqual(self._rows(method='credit')['count'], 1)

  def test_filters_keep_business_isolation(self):
    self._open_pos_session()
    self._pos_sell([{'method': 'wallet', 'amount': '1000.00'}])
    other = pos._make_business(name='Otra Pinturería PR', service='gestion')
    Subscription.objects.create(business=other, plan='pro', status='active')
    other_session = CashSession.objects.create(business=other, opening_cash_amount=D('0'))
    self._raw_sale([('wallet', '777.00')], business=other, session=other_session)

    data = self._rows(method='wallet')
    self.assertEqual(data['count'], 1)
    self.assertEqual(data['breakdown'][0]['amount_total'], '1000.00')

  # ── A4: caja y operador ─────────────────────────────────────────────────

  def test_pos_payment_shows_employee_and_pos_session_not_viewer(self):
    session = self._open_pos_session()
    sale = self._pos_sell([{'method': 'cash', 'amount': '400.00'}, {'method': 'other', 'amount': '600.00'}])

    data = self._rows(sale_id=str(sale.id))
    self.assertEqual(data['count'], 2)
    for row in data['results']:
      self.assertEqual(row['operator'], {
        'kind': 'employee', 'id': str(self.employee.pk), 'name': 'Ana', 'code': self.employee.employee_code,
      })
      self.assertIsNone(row['cashier'])            # sin usuario de Gestión
      self.assertIsNone(row['register'])           # la apertura POS no elige caja física
      self.assertIsNone(row['terminal'])           # ni terminal
      self.assertEqual(row['cash_session']['id'], str(session.id))
      self.assertEqual(row['cash_session']['origin'], 'pos')
      self.assertEqual(row['cash_session']['opened_by_name'], 'Ana')
      # Quien consulta (la dueña) nunca aparece como operador.
      self.assertNotEqual(row['operator']['id'], str(self.owner.pk))

  def test_pos_session_with_register_shows_register(self):
    register = CashRegister.objects.create(business=self.business, name='Mostrador Local')
    resp = self.pos.post(POS_OPEN, {'opening_cash_amount': '0.00', 'register_id': str(register.id)}, format='json')
    self.assertEqual(resp.status_code, 201, resp.data)
    sale = self._pos_sell([{'method': 'debit', 'amount': '1000.00'}])
    row = self._rows(sale_id=str(sale.id))['results'][0]
    self.assertEqual(row['register'], {'id': str(register.id), 'name': 'Mostrador Local'})
    self.assertEqual(row['operator']['kind'], 'employee')

  def test_pos_sale_without_open_session_still_shows_employee(self):
    # El negocio permite vender sin caja abierta (setUp): venta y pago sin sesión.
    sale = self._pos_sell([{'method': 'cash', 'amount': '1000.00'}])
    self.assertIsNone(sale.cash_session_id)
    row = self._rows(sale_id=str(sale.id))['results'][0]
    self.assertIsNone(row['cash_session'])
    self.assertEqual(row['operator']['kind'], 'employee')
    self.assertEqual(row['operator']['id'], str(self.employee.pk))

  def test_gestion_payment_shows_the_user_who_registered_it(self):
    clerk = get_user_model().objects.create_user(
      username=f'pr-clerk-{uuid.uuid4().hex[:6]}', email='pr-clerk@example.com', password='x-pass-1234',
      first_name='Carla', last_name='Gestión',
    )
    Membership.objects.create(user=clerk, business=self.business, role='manager')
    register = CashRegister.objects.create(business=self.business, name='Caja Gestión')
    session = CashSession.objects.create(
      business=self.business, register=register, opened_by=self.owner, opening_cash_amount=D('0'),
    )
    sale = self._raw_sale([('transfer', '250.00')], session=session, created_by=clerk, payment_user=clerk)

    row = self._rows(sale_id=str(sale.id))['results'][0]
    self.assertEqual(row['operator'], {'kind': 'user', 'id': str(clerk.pk), 'name': 'Carla Gestión', 'code': None})
    self.assertEqual(row['cashier']['id'], str(clerk.pk))     # compatibilidad
    self.assertEqual(row['register']['name'], 'Caja Gestión')
    self.assertEqual(row['cash_session']['origin'], 'gestion')
    # La dueña abrió la caja y es quien consulta: no se le atribuye el cobro.
    self.assertNotEqual(row['operator']['id'], str(self.owner.pk))

  def test_history_without_evidence_is_not_recorded(self):
    session = self._open_pos_session()   # abierta por el empleado
    # Pago sin usuario y venta sin empleado: no hay evidencia de quién cobró.
    orphan = self._raw_sale([('cash', '90.00')], session=session)
    # Venta POS cuyo pago quedó en otra sesión: no se infiere el empleado.
    other_session = CashSession.objects.create(business=self.business, opening_cash_amount=D('0'))
    moved = self._raw_sale([('cash', '80.00')], session=session, employee=self.employee)
    Payment.objects.filter(sale=moved).update(session=other_session)
    # Venta con empleado borrado (FK SET_NULL).
    gone = pos._make_employee(self.business, code='CAJA-BAJA')
    removed = self._raw_sale([('cash', '70.00')], session=session, employee=gone)
    gone.delete()

    for sale in (orphan, moved, removed):
      row = self._rows(sale_id=str(sale.id))['results'][0]
      self.assertIsNone(row['operator'], sale.number)
      self.assertIsNone(row['cashier'], sale.number)
    # El abridor de la caja (el empleado) no se usa como operador del huérfano.
    self.assertEqual(Payment.objects.get(sale=orphan).session.opened_by_employee_id, self.employee.pk)

  def test_constant_queries_regardless_of_rows(self):
    self._open_pos_session()
    self._pos_sell([{'method': 'cash', 'amount': '1000.00'}])
    with CaptureQueriesContext(connection) as one:
      self._rows()

    for _ in range(4):
      self._pos_sell([{'method': 'cash', 'amount': '400.00'}, {'method': 'credit', 'amount': '600.00'}])
    gestion_session = CashSession.objects.create(
      business=self.business, register=CashRegister.objects.create(business=self.business, name='Caja G'),
      opened_by=self.owner, opening_cash_amount=D('0'),
    )
    self._raw_sale([('transfer', '10.00')], session=gestion_session, created_by=self.owner, payment_user=self.owner)
    with CaptureQueriesContext(connection) as many:
      data = self._rows()
    self.assertEqual(data['count'], 10)
    self.assertEqual(len(many), len(one), [q['sql'] for q in many.captured_queries])
