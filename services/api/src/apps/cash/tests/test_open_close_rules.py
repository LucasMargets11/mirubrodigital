"""
Cierre del circuito de cajas (A13.1 y A13.2).

Run with: python manage.py test apps.cash.tests.test_open_close_rules

A13.1 — apertura desde Gestión con la misma regla que el POS
(`registers.resolve_register_for_open`):
  0 activas → sin caja · 1 → esa (aunque se omita o llegue null) · varias → elegir.
  Ocupada, inactiva o ajena → 400; nunca cae en una sesión sin caja.

A13.2 — autor del cierre:
  cierre POS → `closed_by_employee`; cierre de Gestión → `closed_by`.
  Reportes › Cierres expone `closed_by_actor` {kind, id, name, code} o null
  («No registrado»), sin inferir de quien abrió. Un reintento de cierre se
  rechaza sin tocar autor ni importes.
"""
from __future__ import annotations

import json
import uuid
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import EmployeeProfile, Membership
from apps.business.models import Business, Subscription
from apps.cash.models import CashRegister, CashSession
from apps.cash.tests.test_pos_cash import _employee_client, _make_employee

GESTION_OPEN = '/api/v1/cash/sessions/'
POS_OPEN = '/api/v1/pos/cash/open/'
POS_CLOSE = '/api/v1/pos/cash/current/close/'
CLOSURES = '/api/v1/reports/cash/closures/'
D = Decimal


def _gestion_close(session_id):
  return f'/api/v1/cash/sessions/{session_id}/close/'


def _business(name):
  business = Business.objects.create(name=name, default_service='gestion', status='active')
  Subscription.objects.create(business=business, plan='pro', status='active')
  return business


def _owner(business):
  suffix = uuid.uuid4().hex[:8]
  user = get_user_model().objects.create_user(
    username=f'a131-{suffix}', email=f'a131-{suffix}@example.com', password='x-pass-1234',
    first_name='Olga', last_name='Dueña',
  )
  Membership.objects.create(user=user, business=business, role='owner')
  client = APIClient()
  client.force_authenticate(user=user)
  client.cookies['bid'] = str(business.id)
  return user, client


class GestionOpenRegisterRuleTests(TestCase):

  def setUp(self):
    self.business = _business('Apertura Gestión A13.1')
    self.user, self.gestion = _owner(self.business)

  def _open(self, **body):
    return self.gestion.post(GESTION_OPEN, {'opening_cash_amount': '100.00', **body}, format='json')

  def _err(self, resp):
    self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, resp.data)
    self.assertIn('register_id', resp.data)
    self.assertFalse(CashSession.objects.filter(business=self.business).exists())
    return str(resp.data['register_id'])

  def test_no_registers_keeps_session_without_register(self):
    resp = self._open()
    self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
    self.assertIsNone(resp.data['register'])

  def test_single_active_register_is_assigned_when_omitted_or_null(self):
    register = CashRegister.objects.create(business=self.business, name='Mostrador')
    CashRegister.objects.create(business=self.business, name='Vieja', is_active=False)
    for body in ({}, {'register_id': None}):
      resp = self._open(**body)
      self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
      self.assertEqual(resp.data['register']['id'], str(register.id))
      session = CashSession.objects.get(pk=resp.data['id'])
      self.assertEqual(session.register_id, register.id)
      session.status = CashSession.Status.CLOSED
      session.save(update_fields=['status'])

  def test_several_active_registers_require_a_choice(self):
    first = CashRegister.objects.create(business=self.business, name='Caja 1')
    CashRegister.objects.create(business=self.business, name='Caja 2')
    for body in ({}, {'register_id': None}):
      self.assertIn('Elegí la caja', self._err(self._open(**body)))
    chosen = self._open(register_id=str(first.id))
    self.assertEqual(chosen.status_code, status.HTTP_201_CREATED, chosen.data)
    self.assertEqual(chosen.data['register']['id'], str(first.id))

  def test_busy_single_register_is_rejected_not_opened_without_register(self):
    register = CashRegister.objects.create(business=self.business, name='Única')
    cashier = _make_employee(self.business, 'EMP-A131', EmployeeProfile.RoleType.CASHIER)
    pos = _employee_client(cashier, self.business)
    self.assertEqual(pos.post(POS_OPEN, {}, format='json').status_code, status.HTTP_201_CREATED)

    for body in ({}, {'register_id': str(register.id)}):
      resp = self._open(**body)
      self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, resp.data)
      self.assertIn('ya está en uso', str(resp.data['register_id']))
    self.assertFalse(CashSession.objects.filter(business=self.business, register__isnull=True).exists())
    self.assertEqual(CashSession.objects.filter(business=self.business).count(), 1)

  def test_inactive_and_foreign_registers_are_rejected(self):
    CashRegister.objects.create(business=self.business, name='Activa')
    inactive = CashRegister.objects.create(business=self.business, name='Baja', is_active=False)
    foreign = CashRegister.objects.create(business=_business('Ajena A13.1'), name='Ajena')
    self.assertIn('desactivada', self._err(self._open(register_id=str(inactive.id))))
    self.assertIn('No encontramos', self._err(self._open(register_id=str(foreign.id))))

  def test_pos_follows_the_same_rule(self):
    register = CashRegister.objects.create(business=self.business, name='Única')
    gestion = self._open()
    self.assertEqual(gestion.status_code, status.HTTP_201_CREATED, gestion.data)
    cashier = _make_employee(self.business, 'EMP-A131B', EmployeeProfile.RoleType.CASHIER)
    resp = _employee_client(cashier, self.business).post(POS_OPEN, {}, format='json')
    self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, resp.data)
    self.assertIn(f'«{register.name}» ya está en uso', str(resp.data['register_id']))


class CloseAuthorTests(TestCase):

  def setUp(self):
    self.business = _business('Autor de cierre A13.2')
    self.user, self.gestion = _owner(self.business)
    self.cashier = _make_employee(self.business, 'EMP-CIERRE', EmployeeProfile.RoleType.CASHIER)
    self.pos = _employee_client(self.cashier, self.business)
    self.register = CashRegister.objects.create(business=self.business, name='Mostrador')
    today = timezone.localdate()
    self.params = {
      'from': (today - timedelta(days=1)).isoformat(),
      'to': (today + timedelta(days=1)).isoformat(),
      'status': 'all',
    }

  def _closures(self, **params):
    resp = self.gestion.get(CLOSURES, {**self.params, **params})
    self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.content)
    return {row['id']: row for row in json.loads(resp.content)['results']}

  def _pos_open(self):
    resp = self.pos.post(POS_OPEN, {'opening_cash_amount': '500.00'}, format='json')
    self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
    return CashSession.objects.get(pk=resp.data['session']['id'])

  def test_pos_close_records_the_employee_and_report_shows_it(self):
    session = self._pos_open()
    closed = self.pos.post(POS_CLOSE, {'closing_cash_counted': '500.00'}, format='json')
    self.assertEqual(closed.status_code, status.HTTP_200_OK, closed.data)
    session.refresh_from_db()
    self.assertEqual(session.closed_by_employee_id, self.cashier.pk)
    self.assertIsNone(session.closed_by_id)

    row = self._closures()[str(session.id)]
    self.assertIsNone(row['closed_by'])  # compatibilidad: solo usuario de Gestión
    self.assertEqual(row['closed_by_actor']['kind'], 'employee')
    self.assertEqual(row['closed_by_actor']['id'], str(self.cashier.pk))
    self.assertEqual(row['closed_by_actor']['code'], 'EMP-CIERRE')

    detail = self.gestion.get(f'{CLOSURES}{session.id}/')
    self.assertEqual(detail.status_code, status.HTTP_200_OK, detail.content)
    self.assertEqual(json.loads(detail.content)['closed_by_actor']['kind'], 'employee')

    # Filtro «Operador» de Cierres: ya usaba closed_by_employee.
    self.assertIn(str(session.id), self._closures(employee_id=str(self.cashier.pk)))

  def test_gestion_close_of_a_pos_session_records_the_user_not_the_opener(self):
    session = self._pos_open()
    resp = self.gestion.post(_gestion_close(session.id), {'closing_cash_counted': '500.00'}, format='json')
    self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
    session.refresh_from_db()
    self.assertEqual(session.closed_by_id, self.user.pk)
    self.assertIsNone(session.closed_by_employee_id)
    actor = self._closures()[str(session.id)]['closed_by_actor']
    self.assertEqual((actor['kind'], actor['id'], actor['code']), ('user', str(self.user.pk), None))

  def test_historical_close_without_evidence_is_not_recorded(self):
    session = CashSession.objects.create(
      business=self.business, register=self.register, opened_by_employee=self.cashier,
      opened_by_name='Cajera', status=CashSession.Status.CLOSED, closed_at=timezone.now(),
      closing_cash_counted=D('10.00'), expected_cash_total=D('10.00'), difference_amount=D('0'),
    )
    row = self._closures()[str(session.id)]
    self.assertIsNone(row['closed_by_actor'])  # no se infiere de quien abrió
    self.assertIsNone(row['closed_by'])

  def test_open_session_has_no_closer(self):
    session = self._pos_open()
    self.assertIsNone(self._closures()[str(session.id)]['closed_by_actor'])

  def test_retry_never_replaces_author_or_amounts(self):
    session = self._pos_open()
    self.assertEqual(
      self.pos.post(POS_CLOSE, {'closing_cash_counted': '500.00', 'closing_note': 'Primero'}, format='json').status_code,
      status.HTTP_200_OK,
    )
    session.refresh_from_db()
    snapshot = (
      session.closed_by_employee_id, session.closed_by_id, session.closed_at,
      session.closing_cash_counted, session.expected_cash_total, session.difference_amount, session.closing_note,
    )

    pos_retry = self.pos.post(POS_CLOSE, {'closing_cash_counted': '999.00'}, format='json')
    self.assertEqual(pos_retry.status_code, status.HTTP_400_BAD_REQUEST)
    gestion_retry = self.gestion.post(_gestion_close(session.id), {'closing_cash_counted': '999.00'}, format='json')
    self.assertEqual(gestion_retry.status_code, status.HTTP_400_BAD_REQUEST)

    session.refresh_from_db()
    self.assertEqual(
      (session.closed_by_employee_id, session.closed_by_id, session.closed_at,
       session.closing_cash_counted, session.expected_cash_total, session.difference_amount, session.closing_note),
      snapshot,
    )

  def test_gestion_retry_keeps_the_first_gestion_close(self):
    resp = self.gestion.post(GESTION_OPEN, {}, format='json')
    self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
    session_id = resp.data['id']
    self.assertEqual(
      self.gestion.post(_gestion_close(session_id), {'closing_cash_counted': '0.00'}, format='json').status_code,
      status.HTTP_200_OK,
    )
    _, other = _owner(self.business)
    retry = other.post(_gestion_close(session_id), {'closing_cash_counted': '50.00'}, format='json')
    self.assertEqual(retry.status_code, status.HTTP_400_BAD_REQUEST)
    session = CashSession.objects.get(pk=session_id)
    self.assertEqual((session.closed_by_id, session.closing_cash_counted), (self.user.pk, D('0.00')))
