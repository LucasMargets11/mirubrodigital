"""
T2.1 — ventas con Tesorería incompleta: listado y recuperación.

Run with: python manage.py test apps.treasury.tests.test_sale_treasury_recovery

HTTP con permisos reales, aislamiento entre negocios, repetición, falla a
mitad de la escritura y, en PostgreSQL, dos recuperaciones simultáneas.
Datos ficticios.
"""
import threading
import uuid
from decimal import Decimal
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIClient

from apps.accounts.models import Membership
from apps.cash.models import Payment
from apps.cash.services import compute_session_totals
from apps.inventory.models import ProductStock, StockMovement
from apps.sales.models import Sale
from apps.treasury import sale_postings
from apps.treasury.models import Account, SaleTreasuryIssue, Transaction, TreasurySettings
# Importado como módulo: no re-ejecutar sus clases dentro de esta suite.
from apps.treasury.tests import test_sale_payment_postings as base

LIST = '/api/v1/treasury/sale-issues/'


def _recover_url(sale):
  return f'{LIST}{sale.pk}/recover/'


def _client(w, role='owner', user=None):
  if user is None:
    user = get_user_model().objects.create_user(username=f'{role}-{uuid.uuid4().hex[:6]}', email=f'{role}-{uuid.uuid4().hex[:6]}@example.invalid')
    Membership.objects.create(user=user, business=w.business, role=role)
  client = APIClient(raise_request_exception=False)
  client.force_authenticate(user=user)
  client.cookies['bid'] = str(w.business.id)
  return client, user


def _break_card(w):
  Account.objects.filter(pk=w.accounts['card'].pk).update(is_active=False)


def _fix_card(w):
  Account.objects.filter(pk=w.accounts['card'].pk).update(is_active=True)


def _snapshot(w, sale):
  return {
    'sale': Sale.objects.filter(pk=sale.pk).values_list('status', 'total', 'payment_method', 'updated_at').first(),
    'payments': sorted(Payment.objects.filter(sale=sale).values_list('id', 'method', 'amount', 'session_id', 'updated_at')),
    'stock': sorted(ProductStock.objects.filter(business=w.business).values_list('id', 'quantity', 'reserved_quantity')),
    'movements': StockMovement.objects.filter(business=w.business).count(),
    'cash': compute_session_totals(w.session)['cash_expected_total'],
  }


class IncompleteSaleListingTests(TestCase):

  def setUp(self):
    self.w = base._world()
    self.owner, _ = _client(self.w)

  def test_incomplete_sale_is_marked_at_creation_and_listed_with_its_reason(self):
    _break_card(self.w)
    sale = base._sell(self.w, [('cash', '400'), ('debit', '600')])
    issue = SaleTreasuryIssue.objects.get(sale=sale)
    self.assertEqual(issue.detail, 'Sin cuenta válida para: debit.')
    response = self.owner.get(LIST)
    self.assertEqual(response.status_code, 200, response.data)
    self.assertEqual(response.data['open_count'], 1)
    row = response.data['results'][0]
    self.assertEqual((row['sale_number'], row['total'], row['treasury_status']), (sale.number, '1000.00', 'incomplete'))
    self.assertEqual(row['detail'], 'Sin cuenta válida para: debit.')
    self.assertEqual([p['method'] for p in row['payments']], ['cash', 'debit'])
    self.assertEqual(row['postings'], [])

  def test_complete_sales_historic_sales_and_businesses_without_treasury_are_not_listed(self):
    base._sell(self.w, [('cash', '1000')])                      # registrada
    with patch.object(sale_postings, 'post_sale_payments', return_value=0):
      base._sell(self.w, [('debit', '1000')])                   # «histórica» sin transacción ni marca
    no_treasury = base._world(accounts=False)
    base._sell(no_treasury, [('debit', '1000')])
    self.assertEqual(self.owner.get(LIST).data['results'], [])
    other_owner, _ = _client(no_treasury)
    self.assertEqual(other_owner.get(LIST).data['results'], [])
    self.assertFalse(SaleTreasuryIssue.objects.exists())

  def test_status_filter(self):
    self.assertEqual(self.owner.get(LIST, {'status': 'x'}).status_code, 400)
    self.assertEqual(self.owner.get(LIST, {'status': 'all'}).status_code, 200)


class RecoveryTests(TestCase):

  def setUp(self):
    self.w = base._world()
    self.owner, self.owner_user = _client(self.w)
    _break_card(self.w)
    self.sale = base._sell(self.w, [('cash', '400'), ('debit', '600')])

  def test_recover_before_fixing_is_409_without_movements_and_records_the_attempt(self):
    before = _snapshot(self.w, self.sale)
    response = self.owner.post(_recover_url(self.sale))
    self.assertEqual(response.status_code, 409, response.data)
    self.assertEqual(response.data['written'], 0)
    self.assertIn('debit', response.data['detail'])
    self.assertEqual(Transaction.objects.filter(business=self.w.business).count(), 0)
    issue = SaleTreasuryIssue.objects.get(sale=self.sale)
    self.assertIsNone(issue.resolved_at)
    self.assertEqual([(a['result'], a['written'], a['by']) for a in issue.attempts], [('incomplete', 0, self.owner_user.email)])
    self.assertEqual(_snapshot(self.w, self.sale), before)

  def test_fix_then_recover_posts_the_original_lines_once(self):
    before = _snapshot(self.w, self.sale)
    _fix_card(self.w)
    response = self.owner.post(_recover_url(self.sale))
    self.assertEqual(response.status_code, 200, response.data)
    self.assertEqual((response.data['written'], response.data['treasury_status']), (2, 'posted'))
    self.assertEqual(base._postings(self.sale), [('Caja ficticia', Decimal('400'), 'cash'), ('Tarjetas ficticias', Decimal('600'), 'debit')])
    for txn in Transaction.objects.filter(reference_id=str(self.sale.pk)):
      self.assertEqual(txn.created_by, self.owner_user)  # quién ejecutó la recuperación
      self.assertIn('registrada al recuperar', txn.description)
      self.assertEqual(txn.occurred_at, txn.sale_payment.created_at)  # fecha del cobro original
    issue = SaleTreasuryIssue.objects.get(sale=self.sale)
    self.assertEqual(issue.resolved_by, self.owner_user)
    self.assertIsNotNone(issue.resolved_at)
    # Venta, pagos, stock y caja intactos.
    self.assertEqual(_snapshot(self.w, self.sale), before)
    # Repetir: 200, nada nuevo.
    again = self.owner.post(_recover_url(self.sale))
    self.assertEqual((again.status_code, again.data['written']), (200, 0))
    self.assertEqual(Transaction.objects.filter(business=self.w.business).count(), 2)
    self.assertEqual(self.owner.get(LIST).data['open_count'], 0)
    self.assertEqual(len(self.owner.get(LIST, {'status': 'resolved'}).data['results']), 1)

  def test_recovery_revalidates_accounts_at_execution(self):
    # Se corrige el débito, pero mientras tanto se desactivó la cuenta de efectivo.
    _fix_card(self.w)
    Account.objects.filter(pk=self.w.accounts['cash'].pk).update(is_active=False)
    response = self.owner.post(_recover_url(self.sale))
    self.assertEqual(response.status_code, 409)
    self.assertIn('cash', response.data['detail'])
    self.assertEqual(Transaction.objects.filter(business=self.w.business).count(), 0)  # ni el débito: todo o nada

  def test_permissions(self):
    # Un solo usuario adicional (cupo del plan de prueba) al que se le cambia el rol.
    _fix_card(self.w)
    client, user = _client(self.w, role='cashier')
    membership = Membership.objects.get(user=user, business=self.w.business)

    def as_role(role):
      membership.role = role
      membership.save(update_fields=['role'])

    as_role('cashier')                  # view_finance sí, manage_finance no
    self.assertEqual(client.get(LIST).status_code, 200)
    self.assertEqual(client.post(_recover_url(self.sale)).status_code, 403)
    for role in ('staff', 'viewer'):    # sin view_finance
      as_role(role)
      self.assertEqual(client.get(LIST).status_code, 403, role)
      self.assertEqual(client.post(_recover_url(self.sale)).status_code, 403, role)
    self.assertEqual(Transaction.objects.filter(business=self.w.business).count(), 0)
    as_role('manager')
    self.assertEqual(client.post(_recover_url(self.sale)).status_code, 200)
    self.assertEqual(Transaction.objects.filter(business=self.w.business).count(), 2)

  def test_business_isolation(self):
    other = base._world()
    other_owner, _ = _client(other)
    _fix_card(self.w)
    self.assertEqual(other_owner.post(_recover_url(self.sale)).status_code, 404)
    self.assertEqual(other_owner.get(LIST).data['results'], [])
    self.assertEqual(Transaction.objects.count(), 0)
    self.assertIsNone(SaleTreasuryIssue.objects.get(sale=self.sale).resolved_at)

  def test_failure_mid_write_rolls_back_movements_and_the_attempt(self):
    _fix_card(self.w)
    real = Transaction.objects.create
    calls = []

    def flaky(**kwargs):
      calls.append(1)
      if len(calls) == 2:
        raise RuntimeError('falla simulada en el segundo movimiento')
      return real(**kwargs)

    with patch.object(Transaction.objects, 'create', side_effect=flaky):
      response = self.owner.post(_recover_url(self.sale))
    self.assertEqual(response.status_code, 500)
    self.assertEqual(Transaction.objects.filter(business=self.w.business).count(), 0)
    issue = SaleTreasuryIssue.objects.get(sale=self.sale)
    self.assertEqual((issue.resolved_at, issue.attempts), (None, []))
    # El reintento registra todo.
    retry = self.owner.post(_recover_url(self.sale))
    self.assertEqual((retry.status_code, retry.data['written']), (200, 2))


@skipUnless(connection.vendor == 'postgresql', 'Requiere PostgreSQL')
class ConcurrentRecoveryTests(TransactionTestCase):

  def _fixture_teardown(self):
    # Mismo workaround que test_stock_writer_lock_order (TRUNCATE con tablas
    # unmanaged de treasury). Cada prueba usa su propio negocio ficticio.
    pass

  def test_two_simultaneous_recoveries_post_once(self):
    w = base._world()
    _, user = _client(w)
    _break_card(w)
    sale = base._sell(w, [('cash', '400'), ('debit', '600')])
    _fix_card(w)
    barrier = threading.Barrier(2)
    results = []

    def run():
      try:
        barrier.wait(10)
        _issue, written, _status = sale_postings.recover_sale_posting(business=w.business, sale_id=sale.pk, user=user)
        results.append(written)
      except Exception as exc:  # noqa: BLE001
        results.append(exc)
      finally:
        connection.close()

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
      t.start()
    for t in threads:
      t.join(20)
    self.assertEqual(sorted(results, key=str), [0, 2], results)
    self.assertEqual(Transaction.objects.filter(business=w.business).count(), 2)
    issue = SaleTreasuryIssue.objects.get(sale=sale)
    self.assertEqual(len(issue.attempts), 1)  # el segundo encontró la venta ya registrada
