"""
Bloque CJ (A11) — filtros «Caja» y «Operador» de los reportes con evidencia persistida.

Run with: python manage.py test apps.reports.tests.test_report_register_operator_filters

Parámetros (Pagos, Ventas, Productos, Resumen y Cierres):
  register_id = UUID de CashRegister | none (sin caja registrada)
  user_id     = id numérico de un usuario de Gestión
  employee_id = UUID de un empleado POS
Valores inválidos o de otro negocio → 400. user_id y employee_id juntos → 400.

Escenario ficticio: dos cajas físicas con un empleado cada una (POS real), un
cobro de Gestión en una tercera caja, una venta POS sin sesión y un pago
histórico sin atribución.
"""
from __future__ import annotations

import json
import uuid
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import Membership
from apps.business.models import CommercialSettings, Subscription
from apps.cash.models import CashRegister, CashSession, Payment
from apps.inventory.services import ensure_stock_record, get_primary_stock_location
from apps.sales.models import Sale, SaleItem
from apps.sales.tests import test_pos_offline_bootstrap as pos

PAYMENTS = '/api/v1/reports/payments/'
SALES = '/api/v1/reports/sales/'
PRODUCTS = '/api/v1/reports/products/'
SUMMARY = '/api/v1/reports/summary/'
CLOSURES = '/api/v1/reports/cash/closures/'
OPTIONS = '/api/v1/reports/filter-options/'
POS_OPEN = '/api/v1/pos/cash/open/'
POS_CLOSE = '/api/v1/pos/cash/current/close/'
POS_SALES = '/api/v1/pos/sales/'
D = Decimal


def _body(resp):
  return json.loads(resp.content)


class RegisterOperatorFilterTests(TestCase):

  def setUp(self):
    suffix = uuid.uuid4().hex[:6]
    self.business = pos._make_business(name=f'Pinturería CJ {suffix}', service='gestion')
    Subscription.objects.create(business=self.business, plan='pro', status='active')
    commercial = CommercialSettings.objects.for_business(self.business)
    commercial.allow_sell_without_stock = False
    commercial.block_sales_if_no_open_cash_session = False
    commercial.require_customer_for_sales = False
    commercial.save()
    self.product = pos._make_product(self.business, name='Látex', price='1000.00')
    stock = ensure_stock_record(self.business, self.product, location=get_primary_stock_location(self.business))
    stock.quantity = D('100')
    stock.save(update_fields=['quantity', 'updated_at'])

    User = get_user_model()
    self.owner = User.objects.create_user(username=f'cj-owner-{suffix}', email=f'o-{suffix}@example.com', password='x-pass-1234')
    self.clerk = User.objects.create_user(
      username=f'cj-clerk-{suffix}', email=f'c-{suffix}@example.com', password='x-pass-1234', first_name='Carla',
    )
    Membership.objects.create(user=self.owner, business=self.business, role='owner')
    Membership.objects.create(user=self.clerk, business=self.business, role='manager')
    self.gestion = self._client(self.owner)

    # Dos cajas físicas, un empleado en cada una (apertura POS real con elección).
    self.reg1 = CashRegister.objects.create(business=self.business, name='Caja Local')
    self.reg2 = CashRegister.objects.create(business=self.business, name='Caja Depósito')
    self.emp1 = pos._make_employee(self.business, code=f'CJ1-{suffix}')
    self.emp2 = pos._make_employee(self.business, code=f'CJ2-{suffix}')
    self.emp3 = pos._make_employee(self.business, code=f'CJ3-{suffix}')   # vende sin caja abierta
    self.pos1 = pos._employee_client(self.emp1, self.business)
    self.pos2 = pos._employee_client(self.emp2, self.business)
    self.pos3 = pos._employee_client(self.emp3, self.business)
    self.s1 = self._open(self.pos1, self.reg1)
    self.s2 = self._open(self.pos2, self.reg2)

    self.sale1 = self._sell(self.pos1, [{'method': 'cash', 'amount': '1000.00'}])
    self.sale2 = self._sell(self.pos2, [{'method': 'cash', 'amount': '400.00'}, {'method': 'debit', 'amount': '600.00'}])
    self.sale3 = self._sell(self.pos3, [{'method': 'transfer', 'amount': '1000.00'}])   # sin sesión

    # Cobro de Gestión en una tercera caja.
    self.reg3 = CashRegister.objects.create(business=self.business, name='Caja Administración')
    self.s3 = CashSession.objects.create(
      business=self.business, register=self.reg3, opened_by=self.clerk, opening_cash_amount=D('0'),
    )
    self.sale_g = self._raw_sale([('transfer', '250.00')], session=self.s3, created_by=self.clerk, payment_user=self.clerk)
    # Histórico sin atribución en la sesión de la Caja Local.
    self.orphan = self._raw_sale([('cash', '90.00')], session=self.s1)

    today = timezone.localdate()
    self.params = {'from': (today - timedelta(days=1)).isoformat(), 'to': (today + timedelta(days=1)).isoformat()}

  # ── helpers ─────────────────────────────────────────────────────────────

  def _client(self, user):
    client = APIClient()
    client.force_authenticate(user=user)
    client.cookies['bid'] = str(self.business.id)
    return client

  def _open(self, client, register):
    resp = client.post(POS_OPEN, {'opening_cash_amount': '0.00', 'register_id': str(register.id)}, format='json')
    self.assertEqual(resp.status_code, 201, resp.data)
    return CashSession.objects.get(pk=resp.data['session']['id'])

  def _sell(self, client, payments, quantity='1'):
    total = sum(D(p['amount']) for p in payments)
    quantity = str((total / D('1000')).quantize(D('0.01')))
    resp = client.post(
      POS_SALES, {'items': [{'product_id': str(self.product.pk), 'quantity': quantity}], 'payments': payments}, format='json',
    )
    self.assertEqual(resp.status_code, 201, resp.data)
    return Sale.objects.get(pk=resp.data['sale']['id'])

  def _raw_sale(self, lines, *, session=None, created_by=None, payment_user=None):
    total = sum((D(a) for _, a in lines), D('0'))
    sale = Sale.objects.create(
      business=self.business, number=Sale.objects.filter(business=self.business).count() + 1,
      status=Sale.Status.COMPLETED, payment_method=Sale.PaymentMethod.CASH,
      subtotal=total, discount=D('0'), total=total, created_by=created_by, cash_session=session,
    )
    SaleItem.objects.create(sale=sale, product=None, product_name_snapshot='Rodillo', quantity=D('1'), unit_price=total, line_total=total)
    for method, amount in lines:
      Payment.objects.create(business=self.business, sale=sale, session=session, method=method, amount=D(amount), created_by=payment_user)
    return sale

  def _get(self, url, **params):
    resp = self.gestion.get(url, {**self.params, **params})
    self.assertEqual(resp.status_code, 200, resp.content)
    return _body(resp)

  @staticmethod
  def _total(data):
    return sum(D(b['amount_total']) for b in data['breakdown'])

  # ── Pagos ───────────────────────────────────────────────────────────────

  def test_payments_by_register(self):
    local = self._get(PAYMENTS, register_id=str(self.reg1.id))
    self.assertEqual(local['count'], 2)                       # cobro de emp1 + histórico de su sesión
    self.assertEqual(self._total(local), D('1090.00'))

    deposito = self._get(PAYMENTS, register_id=str(self.reg2.id))
    self.assertEqual(deposito['count'], 2)                    # venta dividida: dos líneas, sin duplicar
    self.assertEqual(self._total(deposito), D('1000.00'))
    self.assertEqual({b['method']: b['amount_total'] for b in deposito['breakdown']}, {'cash': '400.00', 'debit': '600.00'})

    none = self._get(PAYMENTS, register_id='none')
    self.assertEqual([r['sale_id'] for r in none['results']], [str(self.sale3.id)])

  def test_payments_by_operator(self):
    e1 = self._get(PAYMENTS, employee_id=str(self.emp1.pk))
    self.assertEqual([r['sale_id'] for r in e1['results']], [str(self.sale1.id)])   # sin el histórico
    e2 = self._get(PAYMENTS, employee_id=str(self.emp2.pk))
    self.assertEqual(e2['count'], 2)
    self.assertEqual(self._total(e2), D('1000.00'))
    self.assertTrue(all(r['operator']['id'] == str(self.emp2.pk) for r in e2['results']))
    e3 = self._get(PAYMENTS, employee_id=str(self.emp3.pk))
    self.assertEqual([r['sale_id'] for r in e3['results']], [str(self.sale3.id)])   # venta sin sesión

    clerk = self._get(PAYMENTS, user_id=str(self.clerk.pk))
    self.assertEqual([r['sale_id'] for r in clerk['results']], [str(self.sale_g.id)])
    # La dueña consulta y no registró cobros: nada se le atribuye.
    self.assertEqual(self._get(PAYMENTS, user_id=str(self.owner.pk))['count'], 0)

    page = self._get(PAYMENTS, employee_id=str(self.emp2.pk), limit=1)
    self.assertEqual((page['count'], len(page['results'])), (2, 1))
    self.assertEqual(self._total(page), D('1000.00'))         # el desglose no depende de la página

  def test_register_and_operator_combine(self):
    both = self._get(PAYMENTS, register_id=str(self.reg1.id), employee_id=str(self.emp2.pk))
    self.assertEqual(both['count'], 0)
    self.assertEqual(both['breakdown'], [])

  # ── Ventas, Productos, Resumen ──────────────────────────────────────────

  def test_sales_list_by_register_and_operator(self):
    ids = lambda data: {r['id'] for r in data['results']}
    self.assertEqual(ids(self._get(SALES, register_id=str(self.reg2.id))), {str(self.sale2.id)})
    self.assertEqual(ids(self._get(SALES, register_id='none')), {str(self.sale3.id)})
    self.assertEqual(ids(self._get(SALES, employee_id=str(self.emp1.pk))), {str(self.sale1.id)})
    self.assertEqual(ids(self._get(SALES, user_id=str(self.clerk.pk))), {str(self.sale_g.id)})
    local = self._get(SALES, register_id=str(self.reg1.id))
    self.assertEqual(ids(local), {str(self.sale1.id), str(self.orphan.id)})
    self.assertEqual(local['count'], 2)

  def test_products_and_summary_follow_the_same_filters(self):
    products = self._get(PRODUCTS, employee_id=str(self.emp2.pk))
    self.assertEqual(D(products['totals']['units']), D('1.00'))
    self.assertEqual(products['totals']['gross_sales'], '1000.00')

    summary = self._get(SUMMARY, register_id=str(self.reg2.id))
    self.assertEqual(summary['kpis']['sales_count'], 1)
    breakdown = {row['method']: row for row in summary['payments_breakdown']}
    self.assertEqual(set(breakdown), {'cash', 'debit'})

  # ── Cierres ─────────────────────────────────────────────────────────────

  def test_closures_by_register_and_operator(self):
    close = self.pos1.post(POS_CLOSE, {'closing_cash_counted': '1090.00'}, format='json')
    self.assertEqual(close.status_code, 200, close.data)

    ids = lambda data: {r['id'] for r in data['results']}
    self.assertEqual(ids(self._get(CLOSURES, register_id=str(self.reg1.id))), {str(self.s1.id)})
    self.assertEqual(ids(self._get(CLOSURES, employee_id=str(self.emp1.pk))), {str(self.s1.id)})
    self.assertEqual(ids(self._get(CLOSURES, status='all', employee_id=str(self.emp2.pk))), {str(self.s2.id)})
    self.assertEqual(ids(self._get(CLOSURES, status='all', user_id=str(self.clerk.pk))), {str(self.s3.id)})
    self.assertEqual(self._get(CLOSURES, status='all', user_id=str(self.owner.pk))['count'], 0)

  # ── Validación, aislamiento y permisos ──────────────────────────────────

  def test_invalid_or_foreign_filters_are_rejected(self):
    other = pos._make_business(name='Otra CJ', service='gestion')
    foreign_register = CashRegister.objects.create(business=other, name='Ajena')
    foreign_employee = pos._make_employee(other, code='AJENO-1')
    foreign_user = get_user_model().objects.create_user(username='cj-ajeno', email='ajeno@example.com', password='x-pass-1234')
    Membership.objects.create(user=foreign_user, business=other, role='owner')

    cases = [
      ({'register_id': 'caja-1'}, 'register_id'),
      ({'register_id': str(foreign_register.id)}, 'register_id'),
      ({'user_id': 'carla'}, 'user_id'),
      ({'user_id': str(self.emp1.pk)}, 'user_id'),                 # un UUID de empleado no es un usuario
      ({'user_id': str(foreign_user.pk)}, 'user_id'),
      ({'employee_id': str(self.clerk.pk)}, 'employee_id'),         # un id de usuario no es un empleado
      ({'employee_id': str(foreign_employee.pk)}, 'employee_id'),
      ({'user_id': str(self.clerk.pk), 'employee_id': str(self.emp1.pk)}, 'employee_id'),
    ]
    for url in (PAYMENTS, SALES, PRODUCTS, SUMMARY, CLOSURES):
      for params, key in cases:
        resp = self.gestion.get(url, {**self.params, **params})
        self.assertEqual(resp.status_code, 400, (url, params, resp.content))
        self.assertIn(key, _body(resp), (url, params))

  def test_filter_options_are_scoped_and_typed(self):
    other = pos._make_business(name='Otra CJ', service='gestion')
    CashRegister.objects.create(business=other, name='Ajena')
    pos._make_employee(other, code='AJENO-2')

    data = self._get(OPTIONS)
    self.assertEqual({r['name'] for r in data['registers']}, {'Caja Local', 'Caja Depósito', 'Caja Administración'})
    self.assertEqual({u['id'] for u in data['users']}, {str(self.owner.pk), str(self.clerk.pk)})
    self.assertEqual({e['id'] for e in data['employees']}, {str(self.emp1.pk), str(self.emp2.pk), str(self.emp3.pk)})

  def test_permissions_are_unchanged(self):
    cashier_user = get_user_model().objects.create_user(username='cj-cajera', email='cajera@example.com', password='x-pass-1234')
    Membership.objects.create(user=cashier_user, business=self.business, role='cashier')
    client = self._client(cashier_user)
    # Sin view_reports_sales: Pagos sigue prohibido aunque se filtre.
    self.assertEqual(client.get(PAYMENTS, {**self.params, 'employee_id': str(self.emp1.pk)}).status_code, 403)
    # Con view_reports_cash: cierres y opciones disponibles.
    self.assertEqual(client.get(CLOSURES, {**self.params, 'status': 'all', 'register_id': str(self.reg1.id)}).status_code, 200)
    self.assertEqual(client.get(OPTIONS).status_code, 200)
