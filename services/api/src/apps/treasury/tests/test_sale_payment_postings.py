"""
Tesorería de ventas con pagos divididos (plan de puesta en marcha, T2).

Run with: python manage.py test apps.treasury.tests.test_sale_payment_postings

Una venta con líneas de pago registra en Tesorería **una transacción por
línea**, en la cuenta del medio de esa línea, vinculada a la venta y al pago.
El efectivo esperado de Caja sigue contando solo efectivo. Datos ficticios.
"""
import threading
import time
import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.test import APIClient

from apps.accounts.models import Membership
from apps.business.models import Business, CommercialSettings, Subscription
from apps.cash.models import CashSession, Payment
from apps.cash.services import compute_session_totals
from apps.catalog.models import Product
from apps.inventory.services import ensure_stock_record, get_primary_stock_location
from apps.sales.models import Sale
from apps.sales.serializers import SaleCancelSerializer, SaleCreateSerializer
from apps.treasury import sale_postings
from apps.treasury.models import Account, Transaction, TreasurySettings


def _world(*, accounts=True):
  suffix = uuid.uuid4().hex[:6]
  business = Business.objects.create(name=f'Pinturería ficticia tesorería {suffix}')
  Subscription.objects.create(business=business, plan='pro', status='active')
  commercial = CommercialSettings.objects.for_business(business)
  commercial.block_sales_if_no_open_cash_session = False
  commercial.allow_sell_without_stock = False
  commercial.save()
  user = get_user_model().objects.create_user(username=f'tes-{suffix}', email=f'tes-{suffix}@example.invalid', password='x')
  Membership.objects.create(user=user, business=business, role='owner')
  product = Product.objects.create(business=business, name='Látex ficticio', sku=f'LAT-{suffix}', price=Decimal('1000'))
  stock = ensure_stock_record(business, product, location=get_primary_stock_location(business))
  stock.quantity = Decimal('50')
  stock.save(update_fields=['quantity'])
  session = CashSession.objects.create(business=business, opened_by=user, opening_cash_amount=Decimal('100'))
  w = SimpleNamespace(business=business, user=user, product=product, session=session, accounts={})
  if accounts:
    for key, name, kind in (
      ('cash', 'Caja ficticia', Account.Type.CASH), ('bank', 'Banco ficticio', Account.Type.BANK),
      ('card', 'Tarjetas ficticias', Account.Type.CARD_FLOAT), ('mp', 'Billetera ficticia', Account.Type.MERCADOPAGO),
      ('other', 'Otros ficticios', Account.Type.OTHER),
    ):
      w.accounts[key] = Account.objects.create(business=business, name=name, type=kind)
    TreasurySettings.objects.create(
      business=business, default_cash_account=w.accounts['cash'], default_bank_account=w.accounts['bank'],
      default_card_account=w.accounts['card'], default_mercadopago_account=w.accounts['mp'],
      default_other_account=w.accounts['other'],
    )
  return w


def _sell(w, payments, *, quantity='1', session=True, **extra):
  data = {'items': [{'product_id': str(w.product.pk), 'quantity': quantity}], **extra}
  if payments is not None:
    data['payments'] = [{'method': m, 'amount': a} for m, a in payments]
  context = {'business': w.business, 'request': SimpleNamespace(user=w.user)}
  if session:
    context['cash_session'] = w.session
  serializer = SaleCreateSerializer(data=data, context=context)
  serializer.is_valid(raise_exception=True)
  return serializer.save()


def _postings(sale):
  return sorted(
    (t.account.name, t.amount, t.sale_payment.method if t.sale_payment_id else None)
    for t in Transaction.objects.filter(reference_type='sale', reference_id=str(sale.pk)).select_related('account', 'sale_payment')
  )


class SplitPaymentPostingTests(TestCase):

  def setUp(self):
    self.w = _world()

  def test_cash_400_plus_debit_600_posts_each_amount_to_its_account(self):
    sale = _sell(self.w, [('cash', '400'), ('debit', '600')])
    self.assertEqual(sorted(Payment.objects.filter(sale=sale).values_list('method', 'amount')),
                     [('cash', Decimal('400.00')), ('debit', Decimal('600.00'))])
    self.assertEqual(_postings(sale), [('Caja ficticia', Decimal('400'), 'cash'), ('Tarjetas ficticias', Decimal('600'), 'debit')])
    # Cada movimiento queda vinculado a su pago y a la venta.
    for txn in Transaction.objects.filter(reference_id=str(sale.pk)):
      self.assertEqual(txn.sale_payment.sale_id, sale.pk)
      self.assertEqual(txn.direction, Transaction.Direction.IN)
    # Caja: el cajón suma solo el efectivo.
    totals = compute_session_totals(self.w.session)
    self.assertEqual(totals['cash_expected_total'], Decimal('500'))  # 100 inicial + 400 efectivo
    self.assertEqual(sale_postings.sale_treasury_status(sale)['status'], 'posted')

  def test_single_method(self):
    sale = _sell(self.w, [('debit', '1000')])
    self.assertEqual(_postings(sale), [('Tarjetas ficticias', Decimal('1000'), 'debit')])

  def test_transfer_plus_other(self):
    sale = _sell(self.w, [('transfer', '700'), ('other', '300')])
    self.assertEqual(_postings(sale), [('Banco ficticio', Decimal('700'), 'transfer'), ('Otros ficticios', Decimal('300'), 'other')])
    self.assertEqual(compute_session_totals(self.w.session)['cash_expected_total'], Decimal('100'))

  def test_two_methods_on_the_same_account_keep_the_breakdown_without_duplicating(self):
    sale = _sell(self.w, [('debit', '250'), ('credit', '750')])
    postings = _postings(sale)
    self.assertEqual(postings, [('Tarjetas ficticias', Decimal('250'), 'debit'), ('Tarjetas ficticias', Decimal('750'), 'credit')])
    self.assertEqual(sum(p[1] for p in postings), Decimal('1000'))

  def test_change_is_never_income(self):
    # El vuelto se calcula en la pantalla: al servidor llega lo aplicado (1000).
    sale = _sell(self.w, [('cash', '1000')])
    self.assertEqual(_postings(sale), [('Caja ficticia', Decimal('1000'), 'cash')])
    # Lo entregado de más no puede registrarse como pago.
    with self.assertRaises(DRFValidationError):
      _sell(self.w, [('cash', '1500')])
    self.assertEqual(compute_session_totals(self.w.session)['cash_expected_total'], Decimal('1100'))

  def test_current_account_line_is_not_money_in(self):
    # Venta histórica (anterior a CAJA-1, que hoy rechaza `account` nuevo):
    # su línea de cuenta corriente sigue sin registrarse como ingreso.
    with patch('apps.sales.serializers.is_unavailable_for_new_payment', return_value=False):
      sale = _sell(self.w, [('cash', '400'), ('account', '600')])
    self.assertEqual(_postings(sale), [('Caja ficticia', Decimal('400'), 'cash')])
    status = sale_postings.sale_treasury_status(sale)
    self.assertEqual((status['status'], status['not_money_in']), ('posted', '600.00'))

  def test_sale_without_payment_lines_waits_for_collection(self):
    # T2b: formulario de Gestión sin líneas → sin ingreso hasta cobrar (antes:
    # una transacción por el total con el medio declarado).
    sale = _sell(self.w, None, payment_method='transfer')
    self.assertEqual(sale.treasury_circuit, Sale.TreasuryCircuit.PER_PAYMENT)
    self.assertEqual(_postings(sale), [])
    status = sale_postings.sale_treasury_status(sale)
    self.assertEqual((status['status'], status['pending_collection']), ('awaiting_collection', '1000.00'))

  def test_business_isolation(self):
    other = _world()
    # Un mapeo que apunte a una cuenta de otro negocio no se usa.
    TreasurySettings.objects.filter(business=self.w.business).update(default_card_account=other.accounts['card'])
    sale = _sell(self.w, [('cash', '400'), ('debit', '600')])
    self.assertEqual(_postings(sale), [])
    self.assertEqual(sale_postings.sale_treasury_status(sale)['status'], 'incomplete')
    self.assertFalse(Transaction.objects.filter(account=other.accounts['card']).exists())


class IncompleteConfigurationTests(TestCase):

  def test_missing_or_inactive_account_posts_nothing_and_flags_the_sale(self):
    w = _world()
    for label, change in (
      ('sin mapeo ni cuenta del tipo', lambda: (TreasurySettings.objects.filter(business=w.business).update(default_card_account=None),
                                               Account.objects.filter(pk=w.accounts['card'].pk).update(is_active=False))),
      ('cuenta inactiva', lambda: Account.objects.filter(pk=w.accounts['card'].pk).update(is_active=False)),
    ):
      with self.subTest(label):
        change()
        sale = _sell(w, [('cash', '400'), ('debit', '600')])
        self.assertEqual(_postings(sale), [])  # ni el efectivo: nada parcial
        status = sale_postings.sale_treasury_status(sale)
        self.assertEqual(status['status'], 'incomplete')
        self.assertIn('debit', status['detail'])
        # La venta, los pagos y la Caja no cambian.
        self.assertEqual(Payment.objects.filter(sale=sale).count(), 2)
        Account.objects.filter(pk=w.accounts['card'].pk).update(is_active=True)
        TreasurySettings.objects.filter(business=w.business).update(default_card_account=w.accounts['card'])

  def test_single_active_account_of_the_type_is_used_without_mapping(self):
    w = _world()
    TreasurySettings.objects.filter(business=w.business).update(default_card_account=None)
    sale = _sell(w, [('debit', '1000')])
    self.assertEqual(_postings(sale), [('Tarjetas ficticias', Decimal('1000'), 'debit')])
    # Con dos cuentas del tipo y sin mapeo, no se elige una al azar.
    Account.objects.create(business=w.business, name='Tarjetas 2', type=Account.Type.CARD_FLOAT)
    sale = _sell(w, [('debit', '1000')])
    self.assertEqual(sale_postings.sale_treasury_status(sale)['status'], 'incomplete')

  def test_business_without_treasury_is_unchanged(self):
    w = _world(accounts=False)
    sale = _sell(w, [('cash', '400'), ('debit', '600')])
    self.assertEqual(_postings(sale), [])
    self.assertEqual(sale_postings.sale_treasury_status(sale)['status'], 'not_used')
    self.assertEqual(compute_session_totals(w.session)['cash_expected_total'], Decimal('500'))


class RetryFailureAndCancelTests(TestCase):

  def setUp(self):
    self.w = _world()

  def test_reposting_is_idempotent(self):
    sale = _sell(self.w, [('cash', '400'), ('debit', '600')])
    before = _postings(sale)
    self.assertEqual(sale_postings.post_sale_payments(sale), 0)
    self.assertEqual(_postings(sale), before)

  def test_pos_and_offline_retry_does_not_duplicate(self):
    # Caja en línea y sincronización offline: mismo POST con client_order_id.
    from apps.sales.tests import test_pos_offline_bootstrap as pos
    client = pos._employee_client(pos._make_employee(self.w.business, code=f'CAJA-{uuid.uuid4().hex[:6]}'), self.w.business)
    body = {
      'client_order_id': str(uuid.uuid4()),
      'items': [{'product_id': str(self.w.product.pk), 'quantity': '1'}],
      'payments': [{'method': 'cash', 'amount': '400'}, {'method': 'debit', 'amount': '600'}],
      'source': 'pos_offline',
    }
    first = client.post('/api/v1/pos/sales/', body, format='json')
    self.assertEqual(first.status_code, 201, first.data)
    sale = Sale.objects.get(pk=first.data['sale']['id'] if 'sale' in first.data else first.data['id'])
    self.assertEqual(_postings(sale), [('Caja ficticia', Decimal('400'), 'cash'), ('Tarjetas ficticias', Decimal('600'), 'debit')])
    retry = client.post('/api/v1/pos/sales/', body, format='json')
    self.assertEqual(retry.status_code, 200, retry.data)
    self.assertTrue(retry.data['duplicate'])
    self.assertEqual(Transaction.objects.filter(business=self.w.business).count(), 2)

  def test_intermediate_failure_leaves_no_partial_distribution(self):
    real = Transaction.objects.create
    calls = []

    def flaky(**kwargs):
      calls.append(kwargs['amount'])
      if len(calls) == 2:
        raise RuntimeError('falla simulada en el segundo movimiento')
      return real(**kwargs)

    sales_before = Sale.objects.filter(business=self.w.business).count()
    with patch.object(Transaction.objects, 'create', side_effect=flaky):
      with self.assertRaises(RuntimeError):
        with transaction.atomic():
          _sell(self.w, [('cash', '400'), ('debit', '600')])
    self.assertEqual(Sale.objects.filter(business=self.w.business).count(), sales_before)
    self.assertEqual(Transaction.objects.filter(business=self.w.business).count(), 0)
    self.assertEqual(Payment.objects.filter(business=self.w.business).count(), 0)

  def test_cancelling_a_sale_is_not_a_refund(self):
    sale = _sell(self.w, [('cash', '400'), ('debit', '600')])
    before = _postings(sale)
    serializer = SaleCancelSerializer(data={'reason': 'error de carga'}, context={'sale': sale, 'user': self.w.user})
    serializer.is_valid(raise_exception=True)
    serializer.save()
    sale.refresh_from_db()
    self.assertEqual(sale.status, Sale.Status.CANCELLED)
    # Política vigente: anular revierte el stock; el cobro y su registro
    # financiero quedan como estaban. Devolver el dinero es otra operación.
    self.assertEqual(_postings(sale), before)
    self.assertEqual(Payment.objects.filter(sale=sale).count(), 2)
    self.assertEqual(sale_postings.sale_treasury_status(sale)['status'], 'posted_cancelled_sale')

  def test_gestion_http_sale_with_split_payments(self):
    client = APIClient()
    client.force_authenticate(user=self.w.user)
    client.cookies['bid'] = str(self.w.business.id)
    response = client.post('/api/v1/sales/', {
      'items': [{'product_id': str(self.w.product.pk), 'quantity': '1'}],
      'payments': [{'method': 'cash', 'amount': '400'}, {'method': 'debit', 'amount': '600'}],
    }, format='json')
    self.assertEqual(response.status_code, 201, response.data)
    self.assertEqual(response.data['treasury_status'], 'posted')
    sale = Sale.objects.get(pk=response.data['id'])
    self.assertEqual(_postings(sale), [('Caja ficticia', Decimal('400'), 'cash'), ('Tarjetas ficticias', Decimal('600'), 'debit')])


@skipUnless(connection.vendor == 'postgresql', 'Requiere PostgreSQL')
class ConcurrentPostingTests(TransactionTestCase):

  def _fixture_teardown(self):
    # Mismo workaround que test_stock_writer_lock_order (TRUNCATE con tablas
    # unmanaged de treasury). Cada prueba usa su propio negocio ficticio.
    pass

  def test_two_concurrent_postings_of_the_same_sale_write_once(self):
    w = _world()
    with patch.object(sale_postings, 'post_sale_payments', return_value=0):
      sale = _sell(w, [('cash', '400'), ('debit', '600')])  # venta sin postear todavía
    self.assertEqual(_postings(sale), [])
    barrier = threading.Barrier(2)
    results = []

    def run():
      try:
        barrier.wait(10)
        with transaction.atomic():
          results.append(sale_postings.post_sale_payments(Sale.objects.get(pk=sale.pk)))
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
    self.assertEqual(_postings(sale), [('Caja ficticia', Decimal('400'), 'cash'), ('Tarjetas ficticias', Decimal('600'), 'debit')])
