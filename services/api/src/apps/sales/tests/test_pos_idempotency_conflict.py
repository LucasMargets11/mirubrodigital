"""
Bloque TJ.1 — misma `client_order_id`: duplicado solo si el contenido es equivalente.

Run with: python manage.py test apps.sales.tests.test_pos_idempotency_conflict

HTTP real del POS (`POST /api/v1/pos/sales/`, operador por PIN). Datos ficticios.
"""
import uuid
from decimal import Decimal

from django.test import TestCase

from apps.accounts.models import EmployeeProfile
from apps.business.models import CommercialSettings, Subscription
from apps.cash.models import CashRegister, CashSession, Payment
from apps.customers.models import Customer
from apps.inventory.models import ProductStock, StockMovement
from apps.inventory.services import ensure_stock_record, get_primary_stock_location
from apps.sales.models import Sale, SaleItem
# Importado como módulo: no re-ejecutar sus clases dentro de esta suite.
from apps.sales.tests import test_pos_offline_bootstrap as pos

SALES = '/api/v1/pos/sales/'


class PosIdempotencyConflictTests(TestCase):

    def setUp(self):
        suffix = uuid.uuid4().hex[:6]
        self.business = pos._make_business(name=f'Pinturería TJ1 {suffix}', service='gestion')
        Subscription.objects.create(business=self.business, plan='pro', status='active')
        self.commercial = CommercialSettings.objects.for_business(self.business)
        self.commercial.allow_sell_without_stock = False
        self.commercial.block_sales_if_no_open_cash_session = False
        self.commercial.require_customer_for_sales = False
        self.commercial.allow_negative_price_or_discount = False
        self.commercial.save()
        self.employee = pos._make_employee(self.business, code=f'CAJA-{suffix}')
        self.client = pos._employee_client(self.employee, self.business)
        self.membrana = pos._make_product(self.business, name='Membrana', price='1000.00')
        self.rodillo = pos._make_product(self.business, name='Rodillo', price='500.00')
        location = get_primary_stock_location(self.business)
        for product in (self.membrana, self.rodillo):
            stock = ensure_stock_record(self.business, product, location=location)
            stock.quantity = Decimal('20')
            stock.save(update_fields=['quantity', 'updated_at'])

    def _body(self, *, key, items=None, payments=None, **extra):
        body = {
            'client_order_id': key,
            'items': items if items is not None else [
                {'product_id': str(self.membrana.pk), 'quantity': '1.5'},
                {'product_id': str(self.rodillo.pk), 'quantity': '2'},
            ],
            'payments': payments if payments is not None else [
                {'method': 'cash', 'amount': '1000.00'},
                {'method': 'debit', 'amount': '1500.00'},
            ],
            'notes': 'Venta offline',
            'source': 'pos_offline',
        }
        body.update(extra)
        return body

    def _snapshot(self):
        """Todo lo que un reintento no debe tocar."""
        return {
            'sales': list(Sale.objects.filter(business=self.business).values_list('id', 'number', 'total', 'payment_method', 'customer_id', 'discount', 'updated_at')),
            'items': sorted(SaleItem.objects.filter(sale__business=self.business).values_list('product_id', 'quantity', 'unit_price')),
            'payments': sorted(Payment.objects.filter(business=self.business).values_list('method', 'amount', 'reference')),
            'movements': StockMovement.objects.filter(business=self.business).count(),
            'stock': sorted(ProductStock.objects.filter(business=self.business).values_list('product_id', 'quantity')),
        }

    def _create(self, body):
        response = self.client.post(SALES, body, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response

    # ── Equivalente ─────────────────────────────────────────────────────────

    def test_equivalent_retry_with_other_representation_and_order_is_duplicate(self):
        key = str(uuid.uuid4())
        created = self._create(self._body(key=key))
        before = self._snapshot()
        retry = self.client.post(SALES, self._body(
            key=key,
            items=[
                {'product_id': str(self.rodillo.pk), 'quantity': 2},
                {'product_id': str(self.membrana.pk), 'quantity': '1.50'},
            ],
            payments=[
                {'method': 'debit', 'amount': '1500'},
                {'method': 'cash', 'amount': 1000.0},
            ],
            notes='otra nota',  # las notas no son contenido comercial
        ), format='json')
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertTrue(retry.data['duplicate'])
        self.assertEqual(retry.data['server_id'], created.data['server_id'])
        self.assertEqual(self._snapshot(), before)

    def test_equivalent_retry_after_cash_session_closed(self):
        register = CashRegister.objects.create(business=self.business, name='Caja 1')
        session = CashSession.objects.create(
            business=self.business, register=register, opened_by_employee=self.employee,
            opened_by_name='Caja', status=CashSession.Status.OPEN, opening_cash_amount=Decimal('0'),
        )
        self.commercial.block_sales_if_no_open_cash_session = True
        self.commercial.save()
        key = str(uuid.uuid4())
        self._create(self._body(key=key))
        session.status = CashSession.Status.CLOSED
        session.save(update_fields=['status'])
        before = self._snapshot()
        retry = self.client.post(SALES, self._body(key=key), format='json')
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertTrue(retry.data['duplicate'])
        self.assertEqual(self._snapshot(), before)
        # Y con contenido distinto, con la caja cerrada, sigue siendo conflicto (no 400).
        other = self._body(key=key, payments=[{'method': 'cash', 'amount': '2500.00'}])
        self.assertEqual(self.client.post(SALES, other, format='json').status_code, 409)
        self.assertEqual(self._snapshot(), before)

    def test_unit_price_is_compared_only_when_sent(self):
        key = str(uuid.uuid4())
        self._create(self._body(key=key))  # sin unit_price: el servidor usó el catálogo
        # El catálogo cambia después: no se usa para reconstruir la venta.
        self.membrana.price = Decimal('9999.00')
        self.membrana.save(update_fields=['price'])
        self.assertEqual(self.client.post(SALES, self._body(key=key), format='json').status_code, 200)
        priced = self._body(key=key, items=[
            {'product_id': str(self.membrana.pk), 'quantity': '1.5', 'unit_price': '1000.00'},
            {'product_id': str(self.rodillo.pk), 'quantity': '2', 'unit_price': '500'},
        ])
        self.assertEqual(self.client.post(SALES, priced, format='json').status_code, 200)
        wrong = self._body(key=key, items=[
            {'product_id': str(self.membrana.pk), 'quantity': '1.5', 'unit_price': '1100.00'},
            {'product_id': str(self.rodillo.pk), 'quantity': '2'},
        ])
        response = self.client.post(SALES, wrong, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data['error']['fields'], ['items'])

    def test_legacy_single_payment_method_retry(self):
        key = str(uuid.uuid4())
        body = {'client_order_id': key, 'payment_method': 'transfer',
                'items': [{'product_id': str(self.rodillo.pk), 'quantity': '1'}]}
        self._create(body)
        self.assertEqual(self.client.post(SALES, body, format='json').status_code, 200)
        self.assertEqual(self.client.post(SALES, {**body, 'payment_method': 'cash'}, format='json').status_code, 409)
        with_lines = {**body, 'payments': [{'method': 'transfer', 'amount': '500.00'}]}
        self.assertEqual(self.client.post(SALES, with_lines, format='json').status_code, 409)

    # ── Distinto → 409, sin escrituras ──────────────────────────────────────

    def test_different_content_is_conflict_without_writes(self):
        key = str(uuid.uuid4())
        self._create(self._body(key=key))
        customer = Customer.objects.create(business=self.business, name='Cliente ficticio')
        cases = {
            'items': self._body(key=key, items=[
                {'product_id': str(self.membrana.pk), 'quantity': '1.25'},
                {'product_id': str(self.rodillo.pk), 'quantity': '2'},
            ], payments=[{'method': 'cash', 'amount': '2250.00'}]),
            'payments': self._body(key=key, payments=[
                {'method': 'cash', 'amount': '1000.00'},
                {'method': 'credit', 'amount': '1500.00'},
            ]),
            'discount': self._body(key=key, discount='100.00'),
            'customer_id': self._body(key=key, customer_id=str(customer.pk)),
        }
        before = self._snapshot()
        for field, body in cases.items():
            response = self.client.post(SALES, body, format='json')
            self.assertEqual(response.status_code, 409, (field, response.data))
            error = response.data['error']
            self.assertEqual(error['code'], 'IDEMPOTENCY_CONFLICT')
            self.assertIn(field, error['fields'])
            self.assertEqual(self._snapshot(), before, field)

    def test_missing_line_or_unparseable_retry_is_conflict(self):
        key = str(uuid.uuid4())
        self._create(self._body(key=key))
        before = self._snapshot()
        fewer = self._body(key=key, items=[{'product_id': str(self.membrana.pk), 'quantity': '1.5'}])
        self.assertEqual(self.client.post(SALES, fewer, format='json').status_code, 409)
        broken = self._body(key=key, payments=[{'method': 'card', 'amount': '2500.00'}])
        response = self.client.post(SALES, broken, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data['error']['fields'], ['payload'])
        self.assertEqual(self._snapshot(), before)

    # ── Autenticación, permisos y negocio antes de devolver datos ──────────

    def test_no_data_without_auth_or_capability(self):
        key = str(uuid.uuid4())
        self._create(self._body(key=key))
        anon = self.client.__class__()
        self.assertIn(anon.post(SALES, self._body(key=key), format='json').status_code, (401, 403))
        kitchen = pos._make_employee(self.business, code='COCINA-1', role_type=EmployeeProfile.RoleType.KITCHEN)
        response = pos._employee_client(kitchen, self.business).post(SALES, self._body(key=key), format='json')
        self.assertEqual(response.status_code, 403)
        self.assertNotIn('sale', response.data)
        self.assertNotIn('server_id', str(response.data))

    def test_same_key_in_another_business_never_sees_this_sale(self):
        key = str(uuid.uuid4())
        mine = self._create(self._body(key=key))
        other = pos._make_business(name='Otro negocio TJ1', service='gestion')
        Subscription.objects.create(business=other, plan='pro', status='active')
        settings = CommercialSettings.objects.for_business(other)
        settings.block_sales_if_no_open_cash_session = False
        settings.save()
        product = pos._make_product(other, name='Lata', price='100.00')
        stock = ensure_stock_record(other, product, location=get_primary_stock_location(other))
        stock.quantity = Decimal('5')
        stock.save(update_fields=['quantity', 'updated_at'])
        client = pos._employee_client(pos._make_employee(other, code='CAJA-OTRO'), other)
        # El contenido de este negocio en otro negocio no es «conflicto»: es otra venta.
        foreign = client.post(SALES, {
            'client_order_id': key,
            'items': [{'product_id': str(product.pk), 'quantity': '1'}],
            'payments': [{'method': 'cash', 'amount': '100.00'}],
        }, format='json')
        self.assertEqual(foreign.status_code, 201, foreign.data)
        self.assertNotEqual(foreign.data['server_id'], mine.data['server_id'])
        # Mis productos no existen en el otro negocio: 400 normal, sin datos de mi venta.
        leaked = client.post(SALES, self._body(key=str(uuid.uuid4())), format='json')
        self.assertEqual(leaked.status_code, 400)
        self.assertNotIn(mine.data['server_id'], str(leaked.data))
