"""
Bloque TJ — la venta offline registra Débito o Crédito, nunca `card`.

Run with: python manage.py test apps.sales.tests.test_pos_offline_card_payment

HTTP real del POS (`POST /api/v1/pos/sales/`, operador por PIN) con el mismo
cuerpo que arma `posCreateSaleFromOffline` en el frontend. Datos ficticios.
"""
import uuid
from decimal import Decimal

from django.test import TestCase

from apps.business.models import CommercialSettings, Subscription
from apps.cash.models import CashRegister, CashSession, Payment
from apps.cash.services import compute_session_totals
from apps.inventory.models import ProductStock, StockMovement
from apps.inventory.services import ensure_stock_record, get_primary_stock_location
from apps.sales.models import Sale
# Importado como módulo: no re-ejecutar sus clases dentro de esta suite.
from apps.sales.tests import test_pos_offline_bootstrap as pos

SALES = '/api/v1/pos/sales/'
BOOTSTRAP = '/api/v1/pos/offline/bootstrap/'


class PosOfflineCardPaymentTests(TestCase):

    def setUp(self):
        suffix = uuid.uuid4().hex[:6]
        self.business = pos._make_business(name=f'Pinturería TJ {suffix}', service='gestion')
        Subscription.objects.create(business=self.business, plan='pro', status='active')
        self.commercial = CommercialSettings.objects.for_business(self.business)
        self.commercial.allow_sell_without_stock = False
        self.commercial.block_sales_if_no_open_cash_session = False
        self.commercial.require_customer_for_sales = False
        self.commercial.save()
        self.employee = pos._make_employee(self.business, code=f'CAJA-{suffix}')
        self.client = pos._employee_client(self.employee, self.business)
        self.product = pos._make_product(self.business, name='Membrana', price='1000.00')
        self.location = get_primary_stock_location(self.business)
        stock = ensure_stock_record(self.business, self.product, location=self.location)
        stock.quantity = Decimal('10')
        stock.save(update_fields=['quantity', 'updated_at'])

    def _open_session(self, opening='500.00'):
        register = CashRegister.objects.create(business=self.business, name='Caja 1')
        return CashSession.objects.create(
            business=self.business,
            register=register,
            opened_by_employee=self.employee,
            opened_by_name='Caja',
            status=CashSession.Status.OPEN,
            opening_cash_amount=Decimal(opening),
        )

    def _offline_body(self, method, *, key=None, quantity='1.5', amount='1500.00'):
        # Mismo cuerpo que posCreateSaleFromOffline (apps/web/src/lib/api/pos.ts).
        return {
            'client_order_id': key or str(uuid.uuid4()),
            'items': [{'product_id': str(self.product.pk), 'quantity': quantity}],
            'payments': [{'method': method, 'amount': amount}],
            'notes': 'Venta offline',
            'source': 'pos_offline',
        }

    def _stock(self):
        return ProductStock.objects.get(product=self.product, location=self.location).quantity

    def _outs(self):
        return StockMovement.objects.filter(product=self.product, movement_type='OUT').count()

    # ── Ventas nuevas ───────────────────────────────────────────────────────

    def test_offline_debit_and_credit_are_recorded_with_exact_quantity_and_total(self):
        session = self._open_session('500.00')
        for method in ('debit', 'credit'):
            body = self._offline_body(method)
            response = self.client.post(SALES, body, format='json')
            self.assertEqual(response.status_code, 201, (method, response.data))
            self.assertFalse(response.data['duplicate'])
            sale = Sale.objects.get(pk=response.data['server_id'])
            self.assertEqual(str(sale.client_order_id), body['client_order_id'])
            self.assertEqual(sale.total, Decimal('1500.00'))
            self.assertEqual(sale.items.get().quantity, Decimal('1.50'))
            payment = Payment.objects.get(sale=sale)
            self.assertEqual((payment.method, payment.amount), (method, Decimal('1500.00')))
            # Resumen heredado de la venta: «Tarjeta» para ambos (regla existente).
            self.assertEqual(sale.payment_method, Sale.PaymentMethod.CARD)

        self.assertEqual(self._stock(), Decimal('7.00'))
        totals = compute_session_totals(session)
        self.assertEqual(totals['payments_by_method']['debit'], Decimal('1500.00'))
        self.assertEqual(totals['payments_by_method']['credit'], Decimal('1500.00'))
        # Débito y crédito no entran al cajón.
        self.assertEqual(totals['cash_payments_total'], Decimal('0'))
        self.assertEqual(totals['cash_expected_total'], Decimal('500.00'))

    def test_retry_of_debit_sale_does_not_duplicate_sale_payment_or_stock(self):
        body = self._offline_body('debit')
        self.assertEqual(self.client.post(SALES, body, format='json').status_code, 201)
        retry = self.client.post(SALES, body, format='json')
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertTrue(retry.data['duplicate'])
        self.assertEqual(Sale.objects.filter(business=self.business).count(), 1)
        self.assertEqual(Payment.objects.filter(business=self.business).count(), 1)
        self.assertEqual(self._outs(), 1)
        self.assertEqual(self._stock(), Decimal('8.50'))

    # ── Pendiente antiguo `card` ────────────────────────────────────────────

    def test_legacy_card_is_rejected_without_side_effects(self):
        response = self.client.post(SALES, self._offline_body('card'), format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('payments', response.data)
        self.assertFalse(Sale.objects.filter(business=self.business).exists())
        self.assertFalse(Payment.objects.filter(business=self.business).exists())
        self.assertEqual(self._outs(), 0)
        self.assertEqual(self._stock(), Decimal('10.00'))

    def test_legacy_card_classified_keeps_its_key_and_syncs_once(self):
        key = str(uuid.uuid4())
        rejected = self.client.post(SALES, self._offline_body('card', key=key), format='json')
        self.assertEqual(rejected.status_code, 400)
        # El operador eligió Crédito: misma clave, mismos renglones e importes.
        classified = self._offline_body('credit', key=key)
        created = self.client.post(SALES, classified, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        again = self.client.post(SALES, classified, format='json')
        self.assertTrue(again.data['duplicate'])
        sale = Sale.objects.get(business=self.business)
        self.assertEqual(str(sale.client_order_id), key)
        self.assertEqual(
            list(Payment.objects.filter(sale=sale).values_list('method', 'amount')),
            [('credit', Decimal('1500.00'))],
        )
        self.assertEqual(self._outs(), 1)

    # ── Reconciliación de una venta ya aceptada ─────────────────────────────

    def test_lost_response_is_reconciled_even_if_payload_no_longer_validates(self):
        session = self._open_session()
        self.commercial.block_sales_if_no_open_cash_session = True
        self.commercial.save()
        body = self._offline_body('debit')
        self.assertEqual(self.client.post(SALES, body, format='json').status_code, 201)
        # Respuesta perdida; mientras tanto se cierra la caja. Antes de TJ el
        # reintento daba 400 CASH_SESSION_REQUIRED y la venta quedaba «fallida».
        session.status = CashSession.Status.CLOSED
        session.save(update_fields=['status'])
        retry = self.client.post(SALES, body, format='json')
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertTrue(retry.data['duplicate'])
        self.assertEqual(Sale.objects.filter(business=self.business).count(), 1)
        self.assertEqual(self._outs(), 1)

    def test_duplicate_key_with_other_payment_is_a_conflict_without_writes(self):
        key = str(uuid.uuid4())
        self.assertEqual(self.client.post(SALES, self._offline_body('debit', key=key), format='json').status_code, 201)
        for method in ('credit', 'card'):
            response = self.client.post(SALES, self._offline_body(method, key=key), format='json')
            self.assertEqual(response.status_code, 409, (method, response.data))
            self.assertEqual(response.data['error']['code'], 'IDEMPOTENCY_CONFLICT')
        self.assertEqual(
            list(Payment.objects.filter(business=self.business).values_list('method', flat=True)),
            ['debit'],
        )
        self.assertEqual(self._outs(), 1)

    def test_duplicate_key_is_scoped_to_the_business(self):
        key = str(uuid.uuid4())
        other = pos._make_business(name='Otro negocio TJ', service='gestion')
        Subscription.objects.create(business=other, plan='pro', status='active')
        other_employee = pos._make_employee(other, code='CAJA-OTRO')
        other_product = pos._make_product(other, name='Rodillo', price='1000.00')
        stock = ensure_stock_record(other, other_product, location=get_primary_stock_location(other))
        stock.quantity = Decimal('5')
        stock.save(update_fields=['quantity', 'updated_at'])
        other_settings = CommercialSettings.objects.for_business(other)
        other_settings.block_sales_if_no_open_cash_session = False
        other_settings.save()
        other_client = pos._employee_client(other_employee, other)
        foreign = other_client.post(SALES, {
            'client_order_id': key,
            'items': [{'product_id': str(other_product.pk), 'quantity': '1'}],
            'payments': [{'method': 'cash', 'amount': '1000.00'}],
        }, format='json')
        self.assertEqual(foreign.status_code, 201, foreign.data)
        mine = self.client.post(SALES, self._offline_body('debit', key=key), format='json')
        self.assertEqual(mine.status_code, 201, mine.data)
        self.assertFalse(mine.data['duplicate'])

    def test_invalid_client_order_id_still_fails_validation(self):
        body = self._offline_body('debit', key='no-es-un-uuid')
        response = self.client.post(SALES, body, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('client_order_id', response.data)

    # ── Snapshot y otros medios ─────────────────────────────────────────────

    def test_bootstrap_publishes_debit_and_credit_not_card(self):
        response = self.client.get(BOOTSTRAP)
        self.assertEqual(response.status_code, 200, response.data)
        codes = [m['code'] for m in response.data['payment_methods']]
        self.assertEqual(codes, ['cash', 'transfer', 'debit', 'credit', 'other'])
        valid = {value for value, _ in Payment.Method.choices}
        self.assertTrue(set(codes) <= valid)

    def test_other_offline_methods_keep_their_behavior(self):
        session = self._open_session('500.00')
        for method in ('cash', 'transfer', 'other'):
            response = self.client.post(SALES, self._offline_body(method, quantity='1', amount='1000.00'), format='json')
            self.assertEqual(response.status_code, 201, (method, response.data))
            self.assertEqual(Payment.objects.get(sale_id=response.data['server_id']).method, method)
        totals = compute_session_totals(session)
        self.assertEqual(totals['cash_expected_total'], Decimal('1500.00'))
