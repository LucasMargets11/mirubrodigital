"""
T2b — ventas de Gestión: el ingreso se registra al cobrar.

Run with: python manage.py test apps.treasury.tests.test_gestion_collections

Reemplaza la caracterización del circuito anterior (estado §19.2). Venta
nueva de $1.000 creada por el formulario de Gestión (sin pagos), caja
inicial $100. Todo por HTTP como la pantalla, salvo las carreras (PostgreSQL)
y la venta histórica, que se arma con el circuito anterior. Datos ficticios.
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
from apps.treasury.models import Account, SaleTreasuryIssue, Transaction, TreasurySettings
# Importado como módulo: no re-ejecutar sus clases dentro de esta suite.
from apps.treasury.tests import test_sale_payment_postings as base

PAYMENTS = '/api/v1/cash/payments/'


def _client_for(w, user=None):
  client = APIClient(raise_request_exception=False)
  client.force_authenticate(user=user or w.user)
  client.cookies['bid'] = str(w.business.id)
  return client


class _Gestion:

  def setup_world(self):
    self.w = base._world()  # caja inicial $100; cuentas mapeadas por medio
    self.client = _client_for(self.w)

  def gestion_sale(self, payment_method='cash'):
    # Mismo cuerpo que «Nueva venta» de Gestión: medio declarado, sin `payments`.
    response = self.client.post('/api/v1/sales/', {
      'payment_method': payment_method,
      'items': [{'product_id': str(self.w.product.pk), 'quantity': '1', 'unit_price': '1000'}],
      'cash_session_id': str(self.w.session.pk),
    }, format='json')
    assert response.status_code == 201, response.data
    return Sale.objects.get(pk=response.data['id'])

  def legacy_sale(self, payment_method):
    # Venta «histórica»: queda en el circuito anterior y recibe el ingreso por
    # el total con la misma señal que lo hacía antes de T2b.
    from apps.treasury.signals import create_transaction_from_sale
    sale = self.gestion_sale(payment_method)
    Sale.objects.filter(pk=sale.pk).update(treasury_circuit=Sale.TreasuryCircuit.LEGACY_TOTAL)
    sale.refresh_from_db()
    create_transaction_from_sale(Sale, sale, created=False)
    return sale

  def collect(self, sale, method, amount, key=None, client=None):
    body = {'sale_id': str(sale.pk), 'session_id': str(self.w.session.pk), 'method': method, 'amount': amount}
    if key:
      body['client_payment_id'] = key
    return (client or self.client).post(PAYMENTS, body, format='json')

  def treasury(self, sale):
    return sorted(
      (t.account.name, t.amount) for t in Transaction.objects.filter(reference_id=str(sale.pk)).select_related('account')
    )

  def state(self, sale):
    detail = self.client.get(f'/api/v1/sales/{sale.pk}/').data
    return {
      'pending': detail['balance'],
      'treasury': self.treasury(sale),
      'cash_expected': compute_session_totals(self.w.session)['cash_expected_total'],
    }


class AcceptanceTests(_Gestion, TestCase):

  def setUp(self):
    self.setup_world()

  def test_unpaid_then_300_cash_then_700_debit(self):
    stock_before = ProductStock.objects.get(product=self.w.product).quantity
    sale = self.gestion_sale('cash')
    movements_after_sale = StockMovement.objects.filter(business=self.w.business).count()

    # 1. Sin cobrar: pendiente $1.000, Tesorería sin ingresos, efectivo esperado $100.
    self.assertEqual(sale.treasury_circuit, Sale.TreasuryCircuit.PER_PAYMENT)
    self.assertEqual(self.state(sale), {'pending': '1000.00', 'treasury': [], 'cash_expected': Decimal('100')})
    self.assertEqual(self.client.get(f'/api/v1/sales/{sale.pk}/').data['treasury_status'], 'awaiting_collection')

    # 2. Cobro de $300 en efectivo.
    response = self.collect(sale, 'cash', '300')
    self.assertEqual(response.status_code, 201, response.data)
    self.assertEqual(self.state(sale), {
      'pending': '700.00', 'treasury': [('Caja ficticia', Decimal('300'))], 'cash_expected': Decimal('400'),
    })

    # 3. Cobro de $700 en débito.
    response = self.collect(sale, 'debit', '700')
    self.assertEqual(response.status_code, 201, response.data)
    self.assertEqual(self.state(sale), {
      'pending': '0.00',
      'treasury': [('Caja ficticia', Decimal('300')), ('Tarjetas ficticias', Decimal('700'))],
      'cash_expected': Decimal('400'),
    })
    # Fecha real de cobro y vínculo con cada pago; cobrar no toca el stock.
    for txn in Transaction.objects.filter(reference_id=str(sale.pk)):
      self.assertEqual(txn.occurred_at, txn.sale_payment.created_at)
      self.assertGreater(txn.occurred_at, sale.created_at)
    self.assertEqual(StockMovement.objects.filter(business=self.w.business).count(), movements_after_sale)
    self.assertEqual(ProductStock.objects.get(product=self.w.product).quantity, stock_before - 1)
    self.assertEqual(self.client.get(f'/api/v1/sales/{sale.pk}/').data['treasury_status'], 'posted')

  def test_retries_never_duplicate_or_overcollect(self):
    sale = self.gestion_sale()
    key = str(uuid.uuid4())
    first = self.collect(sale, 'cash', '300', key=key)
    self.assertEqual(first.status_code, 201, first.data)
    retry = self.collect(sale, 'cash', '300', key=key)
    self.assertEqual((retry.status_code, retry.data['duplicate'], retry.data['id']), (200, True, first.data['id']))
    # Misma clave con otro contenido → conflicto (409).
    self.assertEqual(self.collect(sale, 'cash', '200', key=key).status_code, 409)
    # Por encima del saldo → rechazo.
    over = self.collect(sale, 'debit', '701')
    self.assertEqual(over.status_code, 400)
    self.assertIn('saldo pendiente', str(over.data))
    full_key = str(uuid.uuid4())
    self.assertEqual(self.collect(sale, 'debit', '700', key=full_key).status_code, 201)
    # Reintento del cobro que saldó la venta: se reconoce aunque el saldo ya sea 0.
    self.assertEqual(self.collect(sale, 'debit', '700', key=full_key).status_code, 200)
    self.assertEqual(self.collect(sale, 'cash', '1').status_code, 400)  # ya saldada
    self.assertEqual(Payment.objects.filter(sale=sale).count(), 2)
    self.assertEqual(self.treasury(sale), [('Caja ficticia', Decimal('300')), ('Tarjetas ficticias', Decimal('700'))])

  def test_debit_left_unregistered_then_recovered_adds_only_700(self):
    sale = self.gestion_sale()
    self.assertEqual(self.collect(sale, 'cash', '300').status_code, 201)
    cash_txn = Transaction.objects.get(reference_id=str(sale.pk))
    Account.objects.filter(pk=self.w.accounts['card'].pk).update(is_active=False)
    # El cobro se conserva aunque falte la cuenta.
    response = self.collect(sale, 'debit', '700')
    self.assertEqual(response.status_code, 201, response.data)
    self.assertEqual(self.client.get(f'/api/v1/sales/{sale.pk}/').data['balance'], '0.00')
    detail = self.client.get(f'/api/v1/sales/{sale.pk}/').data
    self.assertEqual((detail['treasury_status'], detail['treasury_detail']), ('incomplete', 'Sin cuenta válida para: debit.'))
    issues = self.client.get('/api/v1/treasury/sale-issues/').data['results']
    self.assertEqual([i['sale_number'] for i in issues], [sale.number])
    self.assertEqual(self.treasury(sale), [('Caja ficticia', Decimal('300'))])
    # Corregir y recuperar: solo los $700 nuevos; los $300 quedan intactos.
    Account.objects.filter(pk=self.w.accounts['card'].pk).update(is_active=True)
    recovered = self.client.post(f'/api/v1/treasury/sale-issues/{sale.pk}/recover/')
    self.assertEqual((recovered.status_code, recovered.data['written']), (200, 1))
    self.assertEqual(self.treasury(sale), [('Caja ficticia', Decimal('300')), ('Tarjetas ficticias', Decimal('700'))])
    cash_txn_after = Transaction.objects.get(pk=cash_txn.pk)
    self.assertEqual((cash_txn_after.amount, cash_txn_after.description, cash_txn_after.created_at), (cash_txn.amount, cash_txn.description, cash_txn.created_at))

  def test_a_new_unregistered_collection_reopens_a_resolved_sale(self):
    sale = self.gestion_sale()
    TreasurySettings.objects.filter(business=self.w.business).update(default_card_account=None)
    Account.objects.filter(pk=self.w.accounts['card'].pk).update(is_active=False)
    self.collect(sale, 'debit', '200')
    Account.objects.filter(pk=self.w.accounts['card'].pk).update(is_active=True)
    self.assertEqual(self.client.post(f'/api/v1/treasury/sale-issues/{sale.pk}/recover/').status_code, 200)
    Account.objects.filter(pk=self.w.accounts['card'].pk).update(is_active=False)
    self.collect(sale, 'credit', '300')  # queda sin registrar
    issue = SaleTreasuryIssue.objects.get(sale=sale)
    self.assertIsNone(issue.resolved_at)
    self.assertEqual([a['result'] for a in issue.attempts], ['posted', 'reopened'])
    Account.objects.filter(pk=self.w.accounts['card'].pk).update(is_active=True)
    recovered = self.client.post(f'/api/v1/treasury/sale-issues/{sale.pk}/recover/')
    self.assertEqual(recovered.data['written'], 1)  # solo el cobro nuevo
    self.assertEqual(self.treasury(sale), [('Tarjetas ficticias', Decimal('200')), ('Tarjetas ficticias', Decimal('300'))])

  def test_bulk_collection_when_closing_the_register(self):
    sale = self.gestion_sale('transfer')
    partly = self.gestion_sale('cash')
    self.assertEqual(self.collect(partly, 'debit', '400').status_code, 201)
    response = self.client.post(f'/api/v1/cash/sessions/{self.w.session.pk}/close/', {
      'closing_cash_counted': '1700', 'collect_pending_sales': True,
      # CAJA-1: lo que el usuario confirmó (2 ventas, $1.600).
      'confirmed_pending_count': 2, 'confirmed_pending_total': '1600.00',
    }, format='json')
    self.assertEqual(response.status_code, 200, response.data)
    # Cada venta: un cobro masivo en efectivo por su saldo y su ingreso en Caja.
    self.assertEqual(self.treasury(sale), [('Caja ficticia', Decimal('1000'))])
    self.assertEqual(self.treasury(partly), [('Caja ficticia', Decimal('600')), ('Tarjetas ficticias', Decimal('400'))])
    self.assertEqual(Payment.objects.filter(sale__in=[sale, partly], method='cash').count(), 2)
    self.w.session.refresh_from_db()
    self.assertEqual(self.w.session.expected_cash_total, Decimal('1700'))  # 100 + 1000 + 600

  def test_historic_sale_with_upfront_income_gets_no_second_income(self):
    # Venta del circuito anterior: ingreso por el total al venderse (señal).
    historic = self.legacy_sale('cash')
    self.assertEqual(historic.treasury_circuit, Sale.TreasuryCircuit.LEGACY_TOTAL)
    self.assertEqual(self.treasury(historic), [('Caja ficticia', Decimal('1000'))])
    # Se cobra después en Caja: el cobro queda, el ingreso no se repite.
    self.assertEqual(self.collect(historic, 'debit', '1000').status_code, 201)
    self.assertEqual(self.treasury(historic), [('Caja ficticia', Decimal('1000'))])
    self.assertEqual(self.client.get(f'/api/v1/sales/{historic.pk}/').data['treasury_status'], 'legacy_total')
    self.assertFalse(SaleTreasuryIssue.objects.filter(sale=historic).exists())
    # Cobro masivo al cerrar: tampoco.
    other = self.legacy_sale('transfer')
    self.client.post(f'/api/v1/cash/sessions/{self.w.session.pk}/close/', {'closing_cash_counted': '1100', 'collect_pending_sales': True}, format='json')
    self.assertEqual(self.treasury(other), [('Banco ficticio', Decimal('1000'))])

  def test_permissions_and_business_isolation(self):
    sale = self.gestion_sale()
    helper = get_user_model().objects.create_user(username=f'h-{uuid.uuid4().hex[:6]}', email=f'h-{uuid.uuid4().hex[:6]}@example.invalid')
    membership = Membership.objects.create(user=helper, business=self.w.business, role='staff')
    helper_client = _client_for(self.w, helper)
    self.assertEqual(self.collect(sale, 'cash', '300', client=helper_client).status_code, 403)  # sin manage_cash
    membership.role = 'cashier'
    membership.save(update_fields=['role'])
    self.assertEqual(self.collect(sale, 'cash', '300', client=helper_client).status_code, 201)
    other = base._world()
    stranger = _client_for(other)
    response = stranger.post(PAYMENTS, {'sale_id': str(sale.pk), 'method': 'cash', 'amount': '100', 'session_id': str(other.session.pk)}, format='json')
    self.assertEqual(response.status_code, 400)
    self.assertEqual(Payment.objects.filter(sale=sale).count(), 1)
    self.assertFalse(Transaction.objects.filter(business=other.business).exists())

  def test_failure_mid_collection_leaves_neither_payment_nor_income(self):
    sale = self.gestion_sale()
    with patch.object(Transaction.objects, 'create', side_effect=RuntimeError('falla simulada')):
      response = self.collect(sale, 'cash', '300')
    self.assertEqual(response.status_code, 500)
    self.assertFalse(Payment.objects.filter(sale=sale).exists())
    self.assertEqual(self.treasury(sale), [])
    self.assertEqual(self.collect(sale, 'cash', '300').status_code, 201)
    self.assertEqual(self.treasury(sale), [('Caja ficticia', Decimal('300'))])

  def test_cancellation_policy_unchanged(self):
    sale = self.gestion_sale()
    self.collect(sale, 'cash', '300')
    response = self.client.post(f'/api/v1/sales/{sale.pk}/cancel/', {'reason': 'error'}, format='json')
    self.assertIn(response.status_code, (200, 201), response.data)
    self.assertEqual(self.treasury(sale), [('Caja ficticia', Decimal('300'))])  # anular no devuelve
    self.assertEqual(self.collect(sale, 'cash', '100').status_code, 400)  # no se cobra una venta anulada


class PaymentKeyIdempotencyTests(_Gestion, TestCase):
  """Clave de idempotencia del cobro (client_payment_id), por HTTP."""

  def setUp(self):
    self.setup_world()
    self.sale = self.gestion_sale()
    self.key = str(uuid.uuid4())
    first = self.collect(self.sale, 'cash', '300', key=self.key)
    assert first.status_code == 201, first.data
    self.payment = Payment.objects.get(pk=first.data['id'])

  def _writes(self):
    return {
      'payments': sorted(Payment.objects.values_list('id', 'amount', 'method', 'updated_at')),
      'transactions': sorted(Transaction.objects.values_list('id', 'amount')),
      'sales': sorted(Sale.objects.values_list('id', 'updated_at')),
      'issues': SaleTreasuryIssue.objects.count(),
    }

  def test_same_sale_amount_and_method_returns_the_existing_payment_without_writes(self):
    before = self._writes()
    response = self.collect(self.sale, 'cash', '300', key=self.key)
    self.assertEqual(response.status_code, 200, response.data)
    self.assertEqual((response.data['id'], response.data['duplicate']), (str(self.payment.pk), True))
    self.assertEqual(self._writes(), before)

  def test_another_sale_amount_or_method_is_409_without_writes(self):
    other_sale = self.gestion_sale()
    before = self._writes()
    for label, sale, method, amount in (
      ('otra venta', other_sale, 'cash', '300'),
      ('otro importe', self.sale, 'cash', '299'),
      ('otro medio', self.sale, 'debit', '300'),
    ):
      with self.subTest(label):
        response = self.collect(sale, method, amount, key=self.key)
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data['code'], 'PAYMENT_KEY_CONFLICT')
        self.assertNotIn('duplicate', response.data)  # no se presenta como cobro exitoso
        self.assertEqual(self._writes(), before)

  def test_keys_never_reach_payments_of_another_business(self):
    other = base._world()
    other_client = _client_for(other)
    other_sale_response = other_client.post('/api/v1/sales/', {
      'payment_method': 'cash', 'items': [{'product_id': str(other.product.pk), 'quantity': '1', 'unit_price': '1000'}],
      'cash_session_id': str(other.session.pk),
    }, format='json')
    other_sale = Sale.objects.get(pk=other_sale_response.data['id'])
    # La misma clave en otro negocio es otra clave: crea su propio cobro, no devuelve el ajeno.
    own = other_client.post(PAYMENTS, {'sale_id': str(other_sale.pk), 'session_id': str(other.session.pk),
                                       'method': 'cash', 'amount': '300', 'client_payment_id': self.key}, format='json')
    self.assertEqual(own.status_code, 201, own.data)
    self.assertNotEqual(own.data['id'], str(self.payment.pk))
    # Con la venta ajena: la venta no existe para ese negocio.
    foreign = other_client.post(PAYMENTS, {'sale_id': str(self.sale.pk), 'session_id': str(other.session.pk),
                                           'method': 'cash', 'amount': '300', 'client_payment_id': self.key}, format='json')
    self.assertEqual(foreign.status_code, 400)
    # Y no puede listar los pagos del otro negocio.
    listed = other_client.get(PAYMENTS, {'sale_id': str(self.sale.pk)})
    self.assertEqual(listed.status_code, 200)
    self.assertEqual(listed.data['results'] if isinstance(listed.data, dict) else listed.data, [])
    self.payment.refresh_from_db()
    self.assertEqual((self.payment.business_id, self.payment.amount), (self.w.business.pk, Decimal('300.00')))

  def test_lost_response_reconciliation_leaves_one_payment_one_income_and_700(self):
    # El modal reenvía el mismo contenido con la misma clave para verificar
    # un cobro cuya respuesta se perdió (ya registrado en setUp).
    verify = self.collect(self.sale, 'cash', '300', key=self.key)
    self.assertEqual((verify.status_code, verify.data['duplicate']), (200, True))
    # Un intento de cambiar el contenido con esa clave no escribe nada.
    self.assertEqual(self.collect(self.sale, 'debit', '500', key=self.key).status_code, 409)
    self.assertEqual(list(Payment.objects.filter(sale=self.sale).values_list('method', 'amount')), [('cash', Decimal('300.00'))])
    self.assertEqual(self.treasury(self.sale), [('Caja ficticia', Decimal('300'))])
    self.assertEqual(self.client.get(f'/api/v1/sales/{self.sale.pk}/').data['balance'], '700.00')

  def test_a_collection_is_recognized_after_its_register_is_closed(self):
    close = self.client.post(f'/api/v1/cash/sessions/{self.w.session.pk}/close/', {'closing_cash_counted': '400'}, format='json')
    self.assertEqual(close.status_code, 200, close.data)
    before = self._writes()
    retry = self.collect(self.sale, 'cash', '300', key=self.key)
    self.assertEqual((retry.status_code, retry.data['duplicate'], retry.data['id']), (200, True, str(self.payment.pk)))
    self.assertEqual(self._writes(), before)
    # Un cobro nuevo (otra clave) sí exige una caja abierta.
    self.assertEqual(self.collect(self.sale, 'cash', '100', key=str(uuid.uuid4())).status_code, 400)


@skipUnless(connection.vendor == 'postgresql', 'Requiere PostgreSQL')
class ConcurrentCollectionTests(_Gestion, TransactionTestCase):

  def _fixture_teardown(self):
    # Mismo workaround que test_stock_writer_lock_order (TRUNCATE con tablas
    # unmanaged de treasury). Cada prueba usa su propio negocio ficticio.
    pass

  def setUp(self):
    self.setup_world()

  def _race(self, bodies):
    barrier = threading.Barrier(len(bodies))
    results = []

    def run(body):
      try:
        barrier.wait(10)
        client = _client_for(self.w)
        results.append(client.post(PAYMENTS, body, format='json').status_code)
      except Exception as exc:  # noqa: BLE001
        results.append(exc)
      finally:
        connection.close()

    threads = [threading.Thread(target=run, args=(b,)) for b in bodies]
    for t in threads:
      t.start()
    for t in threads:
      t.join(20)
    return sorted(results, key=str)

  def test_two_simultaneous_collections_cannot_exceed_the_balance(self):
    sale = self.gestion_sale()
    body = {'sale_id': str(sale.pk), 'session_id': str(self.w.session.pk), 'method': 'debit', 'amount': '700'}
    self.collect(sale, 'cash', '300')
    self.assertEqual(self._race([body, dict(body)]), [201, 400])
    self.assertEqual(sorted(Payment.objects.filter(sale=sale).values_list('amount', flat=True)), [Decimal('300'), Decimal('700')])
    self.assertEqual(self.treasury(sale), [('Caja ficticia', Decimal('300')), ('Tarjetas ficticias', Decimal('700'))])

  def test_two_simultaneous_retries_with_the_same_key_create_one_payment(self):
    sale = self.gestion_sale()
    body = {'sale_id': str(sale.pk), 'session_id': str(self.w.session.pk), 'method': 'cash', 'amount': '300',
            'client_payment_id': str(uuid.uuid4())}
    self.assertEqual(self._race([body, dict(body)]), [200, 201])
    self.assertEqual(Payment.objects.filter(sale=sale).count(), 1)
    self.assertEqual(self.treasury(sale), [('Caja ficticia', Decimal('300'))])


class CircuitBackfillMigrationTests(_Gestion, TestCase):
  """treasury/0012: qué ventas existentes pasan al circuito nuevo."""

  def setUp(self):
    self.setup_world()

  def test_only_sales_with_per_line_postings_or_a_flag_move_to_the_new_circuit(self):
    import importlib

    from django.apps import apps as django_apps

    migration = importlib.import_module('apps.treasury.migrations.0012_backfill_sale_treasury_circuit')
    per_line = base._sell(self.w, [('cash', '1000')])                         # T2: con movimiento por línea
    Account.objects.filter(pk=self.w.accounts['card'].pk).update(is_active=False)
    flagged = base._sell(self.w, [('debit', '1000')])                         # T2.1: marcada, sin movimiento
    Account.objects.filter(pk=self.w.accounts['card'].pk).update(is_active=True)
    legacy = self.legacy_sale('cash')                                         # ingreso anticipado
    no_movement = self.gestion_sale('cash')                                   # sin movimientos ni marca
    Sale.objects.filter(pk__in=[per_line.pk, flagged.pk, no_movement.pk]).update(treasury_circuit=Sale.TreasuryCircuit.LEGACY_TOTAL)
    migration.forwards(django_apps, None)
    circuits = dict(Sale.objects.filter(pk__in=[per_line.pk, flagged.pk, legacy.pk, no_movement.pk]).values_list('pk', 'treasury_circuit'))
    self.assertEqual(circuits[per_line.pk], 'per_payment')
    self.assertEqual(circuits[flagged.pk], 'per_payment')
    self.assertEqual(circuits[legacy.pk], 'legacy_total')
    # La ausencia de movimientos no prueba el circuito: queda en el anterior.
    self.assertEqual(circuits[no_movement.pk], 'legacy_total')
    migration.backwards(django_apps, None)
    self.assertEqual(set(Sale.objects.filter(business=self.w.business).values_list('treasury_circuit', flat=True)), {'legacy_total'})
