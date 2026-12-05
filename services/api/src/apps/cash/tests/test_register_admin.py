"""
Bloque A13 — administración de cajas físicas (CashRegister) desde Gestión.

Run with: python manage.py test apps.cash.tests.test_register_admin

- GET /api/v1/cash/registers/ (`view_cash`): todas las cajas con `in_use`; no crea nada.
- POST alta, PATCH renombrar, POST deactivate/reactivate: `manage_settings`
  (owner/admin/manager). `manage_cash` (cajero) no alcanza.
- Nombre obligatorio y único por negocio (exacto, espacios colapsados).
- Sin sesión abierta para desactivar; sin borrado físico.
- Inactiva: no se ofrece ni se acepta en aperturas (POS y Gestión) pero sigue
  en los reportes.
- Concurrencia en PostgreSQL: lock de la caja antes de la sesión, en ambos
  sentidos (apertura gana / desactivación gana).
"""
from __future__ import annotations

import threading
import time
import uuid
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, transaction
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import EmployeeProfile, Membership
from apps.business.models import Business, Subscription
from apps.cash.models import CashRegister, CashSession, Payment
from apps.cash.registers import deactivate_cash_register
from apps.cash.tests.test_pos_cash import _employee_client, _make_employee

REGISTERS = '/api/v1/cash/registers/'
GESTION_OPEN = '/api/v1/cash/sessions/'
POS_OPEN = '/api/v1/pos/cash/open/'
POS_REGISTERS = '/api/v1/pos/cash/registers/'
FILTER_OPTIONS = '/api/v1/reports/filter-options/'
D = Decimal


def _business(name):
  business = Business.objects.create(name=name, default_service='gestion', status='active')
  Subscription.objects.create(business=business, plan='pro', status='active')
  return business


def _user(business, role):
  suffix = uuid.uuid4().hex[:8]
  user = get_user_model().objects.create_user(
    username=f'a13-{role}-{suffix}', email=f'a13-{role}-{suffix}@example.com', password='x-pass-1234',
  )
  Membership.objects.create(user=user, business=business, role=role)
  return user


def _client(user, business):
  client = APIClient()
  client.force_authenticate(user=user)
  client.cookies['bid'] = str(business.id)
  return client


def _detail(register_id):
  return f'{REGISTERS}{register_id}/'


class RegisterAdminTests(TestCase):

  def setUp(self):
    self.business = _business('Ferretería A13')
    self.owner = _client(_user(self.business, 'owner'), self.business)

  def _create(self, name, client=None):
    return (client or self.owner).post(REGISTERS, {'name': name}, format='json')

  def test_list_is_empty_and_never_creates(self):
    resp = self.owner.get(REGISTERS)
    self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
    self.assertEqual(resp.data, [])
    self.assertFalse(CashRegister.objects.filter(business=self.business).exists())

  def test_create_normalizes_and_rejects_blank_and_duplicate(self):
    created = self._create('  Caja   Mostrador ')
    self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.data)
    self.assertEqual(created.data['name'], 'Caja Mostrador')
    self.assertTrue(created.data['is_active'])
    self.assertFalse(created.data['in_use'])

    blank = self._create('   ')
    self.assertEqual(blank.status_code, status.HTTP_400_BAD_REQUEST)
    self.assertEqual(blank.data['error']['code'], 'NAME_REQUIRED')

    duplicate = self._create('Caja Mostrador')
    self.assertEqual(duplicate.status_code, status.HTTP_400_BAD_REQUEST)
    self.assertEqual(duplicate.data['error']['code'], 'DUPLICATE_NAME')

    too_long = self._create('x' * 129)
    self.assertEqual(too_long.data['error']['code'], 'NAME_TOO_LONG')

    # El mismo nombre en otro negocio es válido.
    other = _business('Otra A13')
    other_owner = _client(_user(other, 'owner'), other)
    self.assertEqual(self._create('Caja Mostrador', other_owner).status_code, status.HTTP_201_CREATED)
    self.assertEqual(CashRegister.objects.filter(business=self.business).count(), 1)

  def test_rename_keeps_sessions_payments_and_amounts(self):
    register = CashRegister.objects.create(business=self.business, name='Caja 1')
    session = CashSession.objects.create(
      business=self.business, register=register, opening_cash_amount=D('500.00'),
      status=CashSession.Status.CLOSED, closing_cash_counted=D('500.00'), difference_amount=D('0'),
    )
    CashRegister.objects.create(business=self.business, name='Caja 2')

    dup = self.owner.patch(_detail(register.id), {'name': 'Caja 2'}, format='json')
    self.assertEqual(dup.data['error']['code'], 'DUPLICATE_NAME')

    resp = self.owner.patch(_detail(register.id), {'name': 'Caja Local'}, format='json')
    self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
    self.assertEqual(resp.data['id'], str(register.id))
    self.assertEqual(resp.data['name'], 'Caja Local')
    session.refresh_from_db()
    self.assertEqual(session.register_id, register.id)
    self.assertEqual(session.opening_cash_amount, D('500.00'))
    self.assertEqual(session.difference_amount, D('0'))

  def test_cannot_deactivate_with_open_session_then_deactivate_and_reactivate(self):
    register = CashRegister.objects.create(business=self.business, name='Caja 1')
    session = CashSession.objects.create(business=self.business, register=register)

    listed = {r['name']: r['in_use'] for r in self.owner.get(REGISTERS).data}
    self.assertEqual(listed, {'Caja 1': True})

    busy = self.owner.post(f'{_detail(register.id)}deactivate/')
    self.assertEqual(busy.status_code, status.HTTP_400_BAD_REQUEST)
    self.assertEqual(busy.data['error']['code'], 'REGISTER_IN_USE')
    self.assertEqual(busy.data['error']['session_id'], str(session.id))
    register.refresh_from_db()
    self.assertTrue(register.is_active)

    session.status = CashSession.Status.CLOSED
    session.save(update_fields=['status'])
    off = self.owner.post(f'{_detail(register.id)}deactivate/')
    self.assertEqual(off.status_code, status.HTTP_200_OK, off.data)
    self.assertFalse(off.data['is_active'])
    # Idempotente.
    self.assertEqual(self.owner.post(f'{_detail(register.id)}deactivate/').status_code, status.HTTP_200_OK)

    on = self.owner.post(f'{_detail(register.id)}reactivate/')
    self.assertEqual(on.status_code, status.HTTP_200_OK, on.data)
    self.assertTrue(on.data['is_active'])

  def test_no_physical_delete(self):
    register = CashRegister.objects.create(business=self.business, name='Caja 1')
    resp = self.owner.delete(_detail(register.id))
    self.assertEqual(resp.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
    self.assertTrue(CashRegister.objects.filter(pk=register.pk).exists())

  def test_inactive_register_is_not_offered_nor_accepted_but_stays_in_reports(self):
    active = CashRegister.objects.create(business=self.business, name='Caja Activa')
    inactive = CashRegister.objects.create(business=self.business, name='Caja Baja', is_active=False)

    cashier = _make_employee(self.business, 'EMP-A13', EmployeeProfile.RoleType.CASHIER)
    pos = _employee_client(cashier, self.business)
    offered = [r['name'] for r in pos.get(POS_REGISTERS).data['registers']]
    self.assertEqual(offered, ['Caja Activa'])

    rejected = pos.post(POS_OPEN, {'register_id': str(inactive.id)}, format='json')
    self.assertEqual(rejected.status_code, status.HTTP_400_BAD_REQUEST)
    self.assertIn('desactivada', str(rejected.data['register_id']))

    gestion = self.owner.post(GESTION_OPEN, {'register_id': str(inactive.id)}, format='json')
    self.assertEqual(gestion.status_code, status.HTTP_400_BAD_REQUEST)
    self.assertIn('desactivada', str(gestion.data['register_id']))
    self.assertFalse(CashSession.objects.filter(business=self.business).exists())

    # Con una sola activa, el POS la usa sin preguntar (A10 intacto).
    ok = pos.post(POS_OPEN, {}, format='json')
    self.assertEqual(ok.status_code, status.HTTP_201_CREATED, ok.data)
    self.assertEqual(ok.data['session']['register']['id'], str(active.id))

    options = self.owner.get(FILTER_OPTIONS)
    self.assertEqual(options.status_code, status.HTTP_200_OK, options.data)
    self.assertIn('Caja Baja', str(options.data))

  def test_permissions_cashier_cannot_admin_but_can_list(self):
    register = CashRegister.objects.create(business=self.business, name='Caja 1')
    cashier = _client(_user(self.business, 'cashier'), self.business)
    self.assertEqual(cashier.get(REGISTERS).status_code, status.HTTP_200_OK)
    self.assertEqual(self._create('Caja 2', cashier).status_code, status.HTTP_403_FORBIDDEN)
    self.assertEqual(cashier.patch(_detail(register.id), {'name': 'X'}, format='json').status_code, status.HTTP_403_FORBIDDEN)
    self.assertEqual(cashier.post(f'{_detail(register.id)}deactivate/').status_code, status.HTTP_403_FORBIDDEN)
    self.assertEqual(cashier.post(f'{_detail(register.id)}reactivate/').status_code, status.HTTP_403_FORBIDDEN)

    manager = _client(_user(self.business, 'manager'), self.business)
    self.assertEqual(self._create('Caja 2', manager).status_code, status.HTTP_201_CREATED)
    self.assertEqual(CashRegister.objects.get(pk=register.pk).name, 'Caja 1')

  def test_business_isolation(self):
    other = _business('Ajena A13')
    foreign = CashRegister.objects.create(business=other, name='Ajena')
    CashRegister.objects.create(business=self.business, name='Propia')
    self.assertEqual([r['name'] for r in self.owner.get(REGISTERS).data], ['Propia'])
    for resp in (
      self.owner.patch(_detail(foreign.id), {'name': 'Robada'}, format='json'),
      self.owner.post(f'{_detail(foreign.id)}deactivate/'),
      self.owner.post(f'{_detail(foreign.id)}reactivate/'),
    ):
      self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)
    foreign.refresh_from_db()
    self.assertEqual((foreign.name, foreign.is_active), ('Ajena', True))


class RegisterDeactivateOpenRaceTests(TransactionTestCase):
  """La desactivación y la apertura se serializan por el lock de la caja."""

  available_apps = list(settings.INSTALLED_APPS)

  def setUp(self):
    self.business = _business('Carrera A13')
    self.owner_user = _user(self.business, 'owner')
    self.register = CashRegister.objects.create(business=self.business, name='Caja Única')
    # Una segunda caja: la apertura del POS debe elegir explícitamente.
    CashRegister.objects.create(business=self.business, name='Caja Otra')
    self.cashier = _make_employee(self.business, 'EMP-RACE', EmployeeProfile.RoleType.CASHIER)

  def tearDown(self):
    Payment.objects.filter(business=self.business).delete()
    CashSession.objects.filter(business=self.business).delete()
    super().tearDown()

  def _wait_for_lock_waiter(self, timeout=10):
    deadline = time.monotonic() + timeout
    with connection.cursor() as cursor:
      while time.monotonic() < deadline:
        cursor.execute(
          "SELECT count(*) FROM pg_stat_activity "
          "WHERE datname = current_database() AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
        )
        if cursor.fetchone()[0] > 0:
          return
        time.sleep(0.05)
    self.fail('El segundo actor nunca quedó esperando el lock de la caja.')

  def _race(self, winner, loser):
    """`winner` corre dentro de una transacción que se mantiene abierta hasta
    que `loser` queda bloqueado esperando el lock; entonces se confirma."""
    held, release = threading.Event(), threading.Event()
    results = {}

    def run_winner():
      close_old_connections()
      try:
        with transaction.atomic():
          results['winner'] = winner()
          held.set()
          release.wait(timeout=15)
      except Exception as exc:  # pragma: no cover - diagnóstico
        results['winner_error'] = exc
        held.set()
      finally:
        connection.close()

    def run_loser():
      close_old_connections()
      try:
        results['loser'] = loser()
      except Exception as exc:  # pragma: no cover - diagnóstico
        results['loser_error'] = exc
      finally:
        connection.close()

    w = threading.Thread(target=run_winner)
    w.start()
    self.assertTrue(held.wait(timeout=15))
    self.assertNotIn('winner_error', results)
    l = threading.Thread(target=run_loser)
    l.start()
    try:
      self._wait_for_lock_waiter()
    finally:
      release.set()
      w.join(timeout=20)
      l.join(timeout=20)
    self.assertNotIn('winner_error', results)
    self.assertNotIn('loser_error', results)
    return results['winner'], results['loser']

  @skipUnlessDBFeature('has_select_for_update')
  def test_open_wins_then_deactivation_is_rejected(self):
    pos = _employee_client(self.cashier, self.business)
    owner = _client(self.owner_user, self.business)
    opened, deactivated = self._race(
      lambda: pos.post(POS_OPEN, {'register_id': str(self.register.id)}, format='json'),
      lambda: owner.post(f'{_detail(self.register.id)}deactivate/'),
    )
    self.assertEqual(opened.status_code, status.HTTP_201_CREATED, opened.data)
    self.assertEqual(deactivated.status_code, status.HTTP_400_BAD_REQUEST, deactivated.data)
    self.assertEqual(deactivated.data['error']['code'], 'REGISTER_IN_USE')
    self.register.refresh_from_db()
    self.assertTrue(self.register.is_active)
    self.assertEqual(CashSession.objects.filter(register=self.register, status='open').count(), 1)

  @skipUnlessDBFeature('has_select_for_update')
  def test_deactivation_wins_then_pos_open_is_rejected(self):
    pos = _employee_client(self.cashier, self.business)
    _, opened = self._race(
      lambda: deactivate_cash_register(business=self.business, register_id=self.register.id),
      lambda: pos.post(POS_OPEN, {'register_id': str(self.register.id)}, format='json'),
    )
    self.assertEqual(opened.status_code, status.HTTP_400_BAD_REQUEST, opened.data)
    self.assertIn('desactivada', str(opened.data['register_id']))
    self.register.refresh_from_db()
    self.assertFalse(self.register.is_active)
    self.assertFalse(CashSession.objects.filter(business=self.business).exists())

  @skipUnlessDBFeature('has_select_for_update')
  def test_deactivation_wins_then_gestion_open_is_rejected(self):
    owner = _client(self.owner_user, self.business)
    _, opened = self._race(
      lambda: deactivate_cash_register(business=self.business, register_id=self.register.id),
      lambda: owner.post(GESTION_OPEN, {'register_id': str(self.register.id)}, format='json'),
    )
    self.assertEqual(opened.status_code, status.HTTP_400_BAD_REQUEST, opened.data)
    self.assertIn('desactivada', str(opened.data['register_id']))
    self.assertFalse(CashSession.objects.filter(business=self.business).exists())

  @skipUnlessDBFeature('has_select_for_update')
  def test_gestion_open_wins_then_deactivation_is_rejected(self):
    owner = _client(self.owner_user, self.business)
    other_owner = _client(_user(self.business, 'admin'), self.business)
    opened, deactivated = self._race(
      lambda: owner.post(GESTION_OPEN, {'register_id': str(self.register.id)}, format='json'),
      lambda: other_owner.post(f'{_detail(self.register.id)}deactivate/'),
    )
    self.assertEqual(opened.status_code, status.HTTP_201_CREATED, opened.data)
    self.assertEqual(deactivated.data['error']['code'], 'REGISTER_IN_USE')

  @skipUnlessDBFeature('has_select_for_update')
  def test_deactivation_wins_then_implicit_gestion_open_is_rejected(self):
    # A13.1: con una sola caja activa, Gestión la asigna sin register_id. Si la
    # desactivación gana el lock, la apertura se rechaza; no abre sin caja.
    CashRegister.objects.filter(business=self.business).exclude(pk=self.register.pk).update(is_active=False)
    owner = _client(self.owner_user, self.business)
    _, opened = self._race(
      lambda: deactivate_cash_register(business=self.business, register_id=self.register.id),
      lambda: owner.post(GESTION_OPEN, {}, format='json'),
    )
    self.assertEqual(opened.status_code, status.HTTP_400_BAD_REQUEST, opened.data)
    self.assertIn('desactivada', str(opened.data['register_id']))
    self.assertFalse(CashSession.objects.filter(business=self.business).exists())
