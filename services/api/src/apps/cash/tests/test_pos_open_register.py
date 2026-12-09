"""
Bloque CJ (A10) — la apertura de caja del POS queda vinculada a su caja física.

Run with: python manage.py test apps.cash.tests.test_pos_open_register

Cajas autorizadas = CashRegister activas del negocio (no hay asignación por
empleado ni Terminal ligada al dispositivo):
  - ninguna → sesión sin caja (operatoria anterior);
  - una → se usa sin preguntar;
  - varias → hay que elegir; sin elección, 400.
Se valida negocio, actividad y que la caja no tenga otra sesión abierta. La
venta hereda la caja por su sesión; el cálculo del efectivo no cambia.
"""
from __future__ import annotations

from decimal import Decimal

from django.test import TestCase
from rest_framework import status

from apps.accounts.models import EmployeeProfile
from apps.business.models import Business, Subscription
from apps.cash.models import CashRegister, CashSession
from apps.cash.services import compute_session_totals
from apps.cash.tests.test_pos_cash import _employee_client, _make_employee

POS_OPEN = '/api/v1/pos/cash/open/'
POS_CURRENT = '/api/v1/pos/cash/current/'
POS_CLOSE = '/api/v1/pos/cash/current/close/'
POS_REGISTERS = '/api/v1/pos/cash/registers/'
D = Decimal


class PosOpenRegisterTests(TestCase):

  def setUp(self):
    self.business = self._business('Caja Física CJ')
    self.cashier = _make_employee(self.business, 'EMP-CJ1', EmployeeProfile.RoleType.CASHIER)
    self.pos = _employee_client(self.cashier, self.business)

  @staticmethod
  def _business(name):
    business = Business.objects.create(name=name, default_service='gestion', status='active')
    Subscription.objects.create(business=business, plan='pro', status='active')
    return business

  def _open(self, client=None, **body):
    return (client or self.pos).post(POS_OPEN, {'opening_cash_amount': '500.00', **body}, format='json')

  def test_no_registers_keeps_session_without_register(self):
    resp = self._open()
    self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
    self.assertIsNone(resp.data['session']['register'])
    self.assertIsNone(CashSession.objects.get(business=self.business).register_id)

  def test_single_register_is_used_without_asking(self):
    register = CashRegister.objects.create(business=self.business, name='Mostrador')
    CashRegister.objects.create(business=self.business, name='Vieja', is_active=False)
    resp = self._open()
    self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
    self.assertEqual(resp.data['session']['register'], {'id': str(register.id), 'name': 'Mostrador'})

  def test_several_registers_require_a_choice(self):
    first = CashRegister.objects.create(business=self.business, name='Caja 1')
    CashRegister.objects.create(business=self.business, name='Caja 2')

    missing = self._open()
    self.assertEqual(missing.status_code, status.HTTP_400_BAD_REQUEST)
    self.assertIn('register_id', missing.data)
    self.assertFalse(CashSession.objects.filter(business=self.business).exists())

    chosen = self._open(register_id=str(first.id))
    self.assertEqual(chosen.status_code, status.HTTP_201_CREATED, chosen.data)
    self.assertEqual(CashSession.objects.get(business=self.business).register_id, first.id)

  def test_choice_is_validated_on_the_server(self):
    CashRegister.objects.create(business=self.business, name='Caja 1')
    inactive = CashRegister.objects.create(business=self.business, name='Baja', is_active=False)
    other = self._business('Otra CJ')
    foreign = CashRegister.objects.create(business=other, name='Ajena')

    for register in (inactive, foreign):
      resp = self._open(register_id=str(register.id))
      self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, register.name)
      self.assertIn('register_id', resp.data)
    self.assertFalse(CashSession.objects.filter(business=self.business).exists())

  def test_register_in_use_is_rejected_and_listed_as_in_use(self):
    first = CashRegister.objects.create(business=self.business, name='Caja 1')
    second = CashRegister.objects.create(business=self.business, name='Caja 2')
    self.assertEqual(self._open(register_id=str(first.id)).status_code, status.HTTP_201_CREATED)

    other_cashier = _make_employee(self.business, 'EMP-CJ2', EmployeeProfile.RoleType.CASHIER)
    other_pos = _employee_client(other_cashier, self.business)
    listing = other_pos.get(POS_REGISTERS)
    self.assertEqual(listing.status_code, status.HTTP_200_OK, listing.data)
    self.assertEqual(
      [(r['name'], r['in_use']) for r in listing.data['registers']],
      [('Caja 1', True), ('Caja 2', False)],
    )

    busy = self._open(other_pos, register_id=str(first.id))
    self.assertEqual(busy.status_code, status.HTTP_400_BAD_REQUEST)
    self.assertIn('register_id', busy.data)
    ok = self._open(other_pos, register_id=str(second.id))
    self.assertEqual(ok.status_code, status.HTTP_201_CREATED, ok.data)

  def test_registers_listing_requires_open_capability_and_is_scoped(self):
    CashRegister.objects.create(business=self.business, name='Caja 1')
    other = self._business('Otra CJ')
    CashRegister.objects.create(business=other, name='Ajena')
    names = [r['name'] for r in self.pos.get(POS_REGISTERS).data['registers']]
    self.assertEqual(names, ['Caja 1'])

    server = _make_employee(self.business, 'EMP-CJ3', EmployeeProfile.RoleType.SERVER)
    resp = _employee_client(server, self.business).get(POS_REGISTERS)
    self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

  def test_open_and_close_keep_expected_cash_rule(self):
    register = CashRegister.objects.create(business=self.business, name='Mostrador')
    self.assertEqual(self._open().status_code, status.HTTP_201_CREATED)
    session = CashSession.objects.get(business=self.business, status=CashSession.Status.OPEN)
    self.assertEqual(session.register_id, register.id)
    self.assertEqual(compute_session_totals(session)['cash_expected_total'], D('500.00'))

    close = self.pos.post(POS_CLOSE, {'closing_cash_counted': '500.00'}, format='json')
    self.assertEqual(close.status_code, status.HTTP_200_OK, close.data)
    session.refresh_from_db()
    self.assertEqual(session.status, CashSession.Status.CLOSED)
    self.assertEqual(session.register_id, register.id)
    self.assertEqual(session.expected_cash_total, D('500.00'))
    self.assertEqual(session.difference_amount, D('0.00'))
    # Cerrada, la caja vuelve a estar libre.
    listing = self.pos.get(POS_REGISTERS).data['registers']
    self.assertEqual([r['in_use'] for r in listing], [False])
