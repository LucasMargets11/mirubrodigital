"""
Bloque PR (A6) — movimiento manual «Otro» desde Caja (POS).

Run with: python manage.py test apps.cash.tests.test_pos_movement_other

El formulario del POS ofrece `other` (cash.Payment.Method.OTHER, bloque OT). El
movimiento queda registrado con ese medio, suma a `total_in`/`total_out` y no
toca el efectivo esperado (solo `cash`, bloque CP). Permisos sin cambios.
"""
from __future__ import annotations

from decimal import Decimal

from django.test import TestCase
from rest_framework import status

from apps.accounts.models import EmployeeProfile
from apps.business.models import Business, Subscription
from apps.cash.models import CashMovement, CashSession
from apps.cash.services import compute_session_totals
from apps.cash.tests.test_pos_cash import _employee_client, _make_employee

POS_OPEN = '/api/v1/pos/cash/open/'
POS_CURRENT = '/api/v1/pos/cash/current/'
POS_MOVEMENTS = '/api/v1/pos/cash/current/movements/'
D = Decimal


class PosMovementOtherTests(TestCase):

  def setUp(self):
    self.business = Business.objects.create(name='Caja Otro', default_service='gestion', status='active')
    Subscription.objects.create(business=self.business, plan='pro', status='active')
    self.cashier = _make_employee(self.business, 'EMP-OTR1', EmployeeProfile.RoleType.CASHIER)
    self.pos = _employee_client(self.cashier, self.business)
    resp = self.pos.post(POS_OPEN, {'opening_cash_amount': '1000.00'}, format='json')
    self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
    self.session = CashSession.objects.get(business=self.business, status=CashSession.Status.OPEN)

  def _totals(self):
    resp = self.pos.get(POS_CURRENT)
    self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
    return resp.data['session']['totals'] if 'session' in resp.data else resp.data['totals']

  def test_other_movement_is_recorded_and_expected_cash_is_unchanged(self):
    before = self._totals()
    self.assertEqual(D(str(before['cash_expected_total'])), D('1000.00'))

    resp = self.pos.post(
      POS_MOVEMENTS,
      {'movement_type': 'in', 'category': 'deposit', 'method': 'other', 'amount': '750.00', 'note': 'Ficticio'},
      format='json',
    )
    self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
    movement = CashMovement.objects.get(session=self.session)
    self.assertEqual(movement.method, 'other')
    self.assertEqual(movement.get_method_display(), 'Otro')
    self.assertEqual(movement.amount, D('750.00'))

    out = self.pos.post(
      POS_MOVEMENTS, {'movement_type': 'out', 'category': 'expense', 'method': 'other', 'amount': '50.00'}, format='json',
    )
    self.assertEqual(out.status_code, status.HTTP_201_CREATED, out.data)

    after = self._totals()
    self.assertEqual(D(str(after['cash_expected_total'])), D('1000.00'))
    self.assertEqual(D(str(after['cash_in'])), D('0'))
    self.assertEqual(D(str(after['cash_out'])), D('0'))
    self.assertEqual(D(str(after['total_in'])), D('750.00'))
    self.assertEqual(D(str(after['total_out'])), D('50.00'))
    self.assertEqual(compute_session_totals(self.session)['cash_expected_total'], D('1000.00'))

  def test_role_without_capability_still_cannot_register_other(self):
    server = _make_employee(self.business, 'EMP-OTR2', EmployeeProfile.RoleType.SERVER)
    resp = _employee_client(server, self.business).post(
      POS_MOVEMENTS, {'movement_type': 'in', 'method': 'other', 'amount': '99.00'}, format='json',
    )
    self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
    self.assertFalse(CashMovement.objects.filter(business=self.business).exists())
