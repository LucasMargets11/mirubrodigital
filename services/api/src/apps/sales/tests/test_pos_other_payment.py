"""
Bloque OT — «Otro» del POS deja de registrarse como «Cuenta corriente».

Run with: python manage.py test apps.sales.tests.test_pos_other_payment

HTTP real del POS (`POST /api/v1/pos/sales/`, operador por PIN) más detalle de
venta y reporte de pagos de Gestión. Datos ficticios.
"""
import uuid
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import Membership
from apps.business.models import CommercialSettings, Subscription
from apps.cash.models import CashRegister, CashSession, Payment
from apps.cash.services import compute_session_totals
from apps.inventory.services import ensure_stock_record, get_primary_stock_location
from apps.sales.models import Sale
# Importado como módulo: no re-ejecutar sus clases dentro de esta suite.
from apps.sales.tests import test_pos_offline_bootstrap as pos

SALES = '/api/v1/pos/sales/'


class PosOtherPaymentTests(TestCase):

    def setUp(self):
        suffix = uuid.uuid4().hex[:6]
        self.business = pos._make_business(name=f'Pinturería OT {suffix}', service='gestion')
        Subscription.objects.create(business=self.business, plan='pro', status='active')
        commercial = CommercialSettings.objects.for_business(self.business)
        commercial.allow_sell_without_stock = False
        commercial.block_sales_if_no_open_cash_session = False
        commercial.require_customer_for_sales = False
        commercial.save()
        self.employee = pos._make_employee(self.business, code=f'CAJA-{suffix}')
        self.client = pos._employee_client(self.employee, self.business)
        self.product = pos._make_product(self.business, name='Rodillo', price='1000.00')
        stock = ensure_stock_record(self.business, self.product, location=get_primary_stock_location(self.business))
        stock.quantity = Decimal('20')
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

    def _sell(self, payments, client_order_id=None, quantity='1'):
        body = {
            'items': [{'product_id': str(self.product.pk), 'quantity': quantity}],
            'payments': payments,
        }
        if client_order_id:
            body['client_order_id'] = client_order_id
        return self.client.post(SALES, body, format='json')

    def _manager(self):
        user = get_user_model().objects.create_user(
            username=f'mgr-{uuid.uuid4().hex[:6]}', email=f'{uuid.uuid4().hex[:6]}@example.com', password='x-pass-1234',
        )
        Membership.objects.create(user=user, business=self.business, role='manager')
        client = APIClient()
        client.force_authenticate(user=user)
        client.cookies['bid'] = str(self.business.id)
        return client

    # ── Venta con «Otro» ────────────────────────────────────────────────────

    def test_other_is_persisted_as_other_with_its_label(self):
        response = self._sell([{'method': 'other', 'amount': '1000.00'}])
        self.assertEqual(response.status_code, 201, response.data)
        sale = Sale.objects.get(business=self.business)
        payment = Payment.objects.get(sale=sale)
        self.assertEqual(payment.method, 'other')
        self.assertEqual(payment.get_method_display(), 'Otro')
        self.assertEqual(payment.amount, Decimal('1000.00'))
        self.assertEqual(sale.payment_method, Sale.PaymentMethod.OTHER)
        self.assertEqual(sale.total, Decimal('1000.00'))
        self.assertFalse(Payment.objects.filter(business=self.business, method='account').exists())

        # Detalle de Gestión: medio de la venta y pago con nombre y monto.
        detail = self._manager().get(f'/api/v1/sales/{sale.pk}/')
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data['payment_method'], 'other')
        self.assertEqual(detail.data['payment_method_label'], 'Otro')
        self.assertEqual(
            [(p['method'], p['method_label'], p['amount']) for p in detail.data['payments']],
            [('other', 'Otro', '1000.00')],
        )

    # ── Efectivo + «Otro» y caja ─────────────────────────────────────────────

    def test_split_cash_and_other_keeps_each_line_and_cash_drawer_excludes_other(self):
        session = self._open_session('500.00')
        response = self._sell([
            {'method': 'cash', 'amount': '600.00'},
            {'method': 'other', 'amount': '400.00'},
        ])
        self.assertEqual(response.status_code, 201, response.data)
        sale = Sale.objects.get(business=self.business)
        lines = sorted((p.method, p.amount, p.session_id) for p in Payment.objects.filter(sale=sale))
        self.assertEqual(lines, [
            ('cash', Decimal('600.00'), session.pk),
            ('other', Decimal('400.00'), session.pk),
        ])
        self.assertEqual(sum(amount for _, amount, _ in lines), sale.total)
        # Medio resumido: el de mayor importe (regla existente).
        self.assertEqual(sale.payment_method, Sale.PaymentMethod.CASH)

        totals = compute_session_totals(session)
        self.assertEqual(totals['payments_by_method']['cash'], Decimal('600.00'))
        self.assertEqual(totals['payments_by_method']['other'], Decimal('400.00'))
        self.assertEqual(totals['payments_total'], Decimal('1000.00'))
        self.assertEqual(totals['cash_payments_total'], Decimal('600.00'))
        # Efectivo del cajón: inicial 500 + 600; «Otro» no suma.
        self.assertEqual(totals['cash_expected_total'], Decimal('1100.00'))

        # Reporte de Gestión con desglose por medio (ReportSummaryView): «Otro»
        # con su nombre y monto, sin descartarlo. (`reports/payments/` no se usa:
        # hoy lo pisa una segunda clase homónima en reports/views.py, defecto
        # previo documentado en ESTADO_ACTUAL_CHASCOMUS §9.)
        report = self._manager().get('/api/v1/reports/summary/')
        self.assertEqual(report.status_code, 200, report.data)
        breakdown = {
            row['method']: (row['method_label'], row['amount_total'])
            for row in report.data['payments_breakdown']
        }
        self.assertEqual(breakdown['other'], ('Otro', '400.00'))
        self.assertEqual(breakdown['cash'], ('Efectivo', '600.00'))

    # ── Offline (mismo endpoint, client_order_id) ───────────────────────────

    def test_offline_sale_with_other_is_accepted_and_retry_is_idempotent(self):
        key = str(uuid.uuid4())
        body = {
            'client_order_id': key,
            'items': [{'product_id': str(self.product.pk), 'quantity': '1.5'}],
            'payments': [{'method': 'other', 'amount': '1500.00'}],
            'notes': 'Venta offline',
            'source': 'pos_offline',
        }
        first = self.client.post(SALES, body, format='json')
        self.assertEqual(first.status_code, 201, first.data)
        retry = self.client.post(SALES, body, format='json')
        self.assertIn(retry.status_code, (200, 201), retry.data)
        self.assertTrue(retry.data['duplicate'])
        self.assertEqual(Sale.objects.filter(business=self.business).count(), 1)
        self.assertEqual(
            list(Payment.objects.filter(business=self.business).values_list('method', 'amount')),
            [('other', Decimal('1500.00'))],
        )

    # ── Compatibilidad: `account` conserva su significado ───────────────────
    # CAJA-1: un pago `account` nuevo se rechaza (no hay circuito de cuenta
    # corriente). Nunca se reinterpreta como «Otro» ni como efectivo. Los
    # históricos se arman con la regla desactivada (anteriores a CAJA-1).

    def _historical_sell(self, payments, client_order_id=None):
        with patch('apps.sales.serializers.is_unavailable_for_new_payment', return_value=False):
            return self._sell(payments, client_order_id=client_order_id)

    def _state(self):
        stock = ensure_stock_record(self.business, self.product, location=get_primary_stock_location(self.business))
        return (
            Sale.objects.filter(business=self.business).count(),
            sorted(Payment.objects.filter(business=self.business).values_list('method', 'amount')),
            stock.quantity,
        )

    def test_new_payload_with_account_is_rejected_not_reinterpreted(self):
        before = self._state()
        for client_order_id in (None, str(uuid.uuid4())):
            response = self._sell([{'method': 'account', 'amount': '1000.00'}], client_order_id=client_order_id)
            self.assertEqual(response.status_code, 400, response.data)
            self.assertEqual(response.data['error']['code'], 'PAYMENT_METHOD_UNAVAILABLE')
        # Mezclado con otro medio: tampoco.
        mixed = self._sell([{'method': 'cash', 'amount': '400.00'}, {'method': 'account', 'amount': '600.00'}])
        self.assertEqual(mixed.status_code, 400, mixed.data)
        self.assertEqual(self._state(), before)

    def test_offline_retry_of_a_historical_account_sale_is_still_recognized(self):
        key = str(uuid.uuid4())
        first = self._historical_sell([{'method': 'account', 'amount': '1000.00'}], client_order_id=key)
        self.assertEqual(first.status_code, 201, first.data)
        before = self._state()
        retry = self._sell([{'method': 'account', 'amount': '1000.00'}], client_order_id=key)
        self.assertIn(retry.status_code, (200, 201), retry.data)
        self.assertTrue(retry.data['duplicate'])
        self.assertEqual(self._state(), before)
        payment = Payment.objects.get(business=self.business)
        self.assertEqual((payment.method, payment.get_method_display()), ('account', 'Cuenta corriente'))
        self.assertEqual(Sale.objects.get(business=self.business).payment_method, Sale.PaymentMethod.OTHER)

    def test_historical_account_payment_is_untouched(self):
        historical = self._historical_sell([{'method': 'account', 'amount': '1000.00'}])
        self.assertEqual(historical.status_code, 201, historical.data)
        old = Payment.objects.get(business=self.business)
        before = (old.method, old.amount, old.created_at)
        self.assertEqual(self._sell([{'method': 'other', 'amount': '1000.00'}]).status_code, 201)
        old.refresh_from_db()
        self.assertEqual((old.method, old.amount, old.created_at), before)
        self.assertEqual(
            sorted(Payment.objects.filter(business=self.business).values_list('method', flat=True)),
            ['account', 'other'],
        )

    # ── Medios existentes ───────────────────────────────────────────────────

    def test_existing_methods_keep_their_behavior(self):
        expected = {
            'cash': Sale.PaymentMethod.CASH,
            'debit': Sale.PaymentMethod.CARD,
            'credit': Sale.PaymentMethod.CARD,
            'transfer': Sale.PaymentMethod.TRANSFER,
            'wallet': Sale.PaymentMethod.TRANSFER,
        }
        for method, sale_method in expected.items():
            response = self._sell([{'method': method, 'amount': '1000.00'}])
            self.assertEqual(response.status_code, 201, (method, response.data))
            sale = Sale.objects.get(pk=response.data['sale']['id'])
            self.assertEqual(sale.payment_method, sale_method, method)
            self.assertEqual(Payment.objects.get(sale=sale).method, method)

        invalid = self._sell([{'method': 'otro', 'amount': '1000.00'}])
        self.assertEqual(invalid.status_code, 400, invalid.data)
