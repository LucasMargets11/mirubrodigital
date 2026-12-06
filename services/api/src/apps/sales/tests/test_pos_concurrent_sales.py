"""
Dos cajas venden a la vez por el endpoint real del POS (POST /api/v1/pos/sales/).

Run with: python manage.py test apps.sales.tests.test_pos_concurrent_sales

Cada venta corre en su propia conexión de PostgreSQL (hilos separados) y pasa
por PosSaleCreateView → PosSaleCreateSerializer → SaleCreateSerializer.create,
incluida la asignación real del número (sales/numbering.py) y el control de
disponibilidad del bloque A sobre el saldo bloqueado.

Solapamiento: la primera venta se detiene con su transacción abierta (ya tomó
la numeración, y en los casos con salida también el saldo); la conexión de
control verifica con pg_blocking_pids que la segunda la está esperando.

«Vender sin stock» desactivado en todos los casos. Datos ficticios.
"""
from __future__ import annotations

import uuid
from decimal import Decimal
from unittest import skipUnless

from django.db import connection
from django.test import TransactionTestCase, skipUnlessDBFeature

from apps.business.models import CommercialSettings
from apps.cash.models import Payment
from apps.inventory.models import ProductStock, StockMovement
from apps.inventory.services import ensure_stock_record, get_primary_stock_location
# Importados como módulo: enlazar las clases por nombre haría que el runner
# vuelva a descubrir y ejecutar sus pruebas dentro de esta suite.
from apps.inventory.tests import test_stock_document_transitions as pr32
from apps.sales.models import Sale
from apps.sales.tests import test_pos_sales as pos

URL_SALES = '/api/v1/pos/sales/'
PRICE = Decimal('150.00')


@skipUnless(connection.vendor == 'postgresql', 'Requiere PostgreSQL: pg_blocking_pids y locks consultivos.')
class PosConcurrentSalesHttpTests(TransactionTestCase):

    _race = pr32.StockDocumentTransitionRaceTests._race

    def _fixture_teardown(self):
        # Mismo workaround que PR2/PR3: el flush por TRUNCATE falla contra
        # tablas unmanaged de treasury. Cada prueba usa su propio negocio.
        pass

    def _scenario(self, *, quantity, reserved=Decimal('0')):
        suffix = uuid.uuid4().hex[:8]
        business = pos._make_business(name=f'Caja ficticia {suffix}')
        commercial = CommercialSettings.objects.for_business(business)
        commercial.allow_sell_without_stock = False
        commercial.block_sales_if_no_open_cash_session = False
        commercial.require_customer_for_sales = False
        commercial.save()
        cashiers = [pos._make_employee(business, code=f'EMP-{i}{suffix[:4]}') for i in (1, 2)]
        product = pos._make_product(business, name=f'Lata {suffix}', price=str(PRICE))
        stock = ensure_stock_record(business, product, location=get_primary_stock_location(business))
        stock.quantity = Decimal(quantity)
        stock.reserved_quantity = Decimal(reserved)
        stock.save(update_fields=['quantity', 'reserved_quantity', 'updated_at'])
        return business, cashiers, product

    def _seller(self, business, cashier, product):
        def run():
            try:
                client = pos._employee_client(cashier, business)
                response = client.post(URL_SALES, {
                    'items': [{'product_id': str(product.pk), 'quantity': '1'}],
                    'payments': [{'method': 'cash', 'amount': str(PRICE)}],
                    'client_order_id': str(uuid.uuid4()),
                }, format='json')
                if response.status_code == 201:
                    return f"created:{response.data['sale']['number']}"
                error = response.data.get('error') if hasattr(response, 'data') else None
                code = error.get('code') if isinstance(error, dict) else error
                return f'http_{response.status_code}:{code}'
            finally:
                # Cierra la conexión del hilo: no deja sesiones abiertas
                # contra la base de pruebas.
                connection.close()
        return run

    def _stock(self, business, product):
        return ProductStock.objects.get(business=business, product=product)

    def _sale_outputs(self, business, product):
        return StockMovement.objects.filter(
            business=business, product=product, movement_type=StockMovement.MovementType.OUT,
        )

    # ------------------------------------------------------------------ #

    def _assert_both_sell(self, *, prior_sale):
        business, (c1, c2), product = self._scenario(quantity='5')
        if prior_sale:
            first = self._seller(business, c1, product)()
            self.assertEqual(first, 'created:1')
        run = self._race(
            self._seller(business, c1, product), self._seller(business, c2, product), pause_on=StockMovement,
        )
        numbers = sorted(int(r.split(':')[1]) for r in run.results.values() if r.startswith('created:'))
        expected = [2, 3] if prior_sale else [1, 2]
        self.assertEqual(numbers, expected, run)
        self.assertEqual(
            sorted(Sale.objects.filter(business=business).values_list('number', flat=True)),
            ([1] if prior_sale else []) + expected,
        )
        sold = 3 if prior_sale else 2
        self.assertEqual(self._stock(business, product).quantity, Decimal('5') - sold)
        self.assertEqual(self._sale_outputs(business, product).count(), sold)
        self.assertEqual(Payment.objects.filter(business=business).count(), sold)

    @skipUnlessDBFeature('has_select_for_update')
    def test_enough_stock_both_sales_get_distinct_numbers_first_sales_of_business(self):
        self._assert_both_sell(prior_sale=False)

    @skipUnlessDBFeature('has_select_for_update')
    def test_enough_stock_both_sales_get_distinct_numbers_with_previous_sales(self):
        self._assert_both_sell(prior_sale=True)

    @skipUnlessDBFeature('has_select_for_update')
    def test_one_free_unit_exactly_one_sale_is_registered(self):
        business, (c1, c2), product = self._scenario(quantity='1')
        run = self._race(
            self._seller(business, c1, product), self._seller(business, c2, product), pause_on=StockMovement,
        )
        self.assertEqual(run.results, {'first': 'created:1', 'second': 'http_400:OUT_OF_STOCK'}, run)
        stock = self._stock(business, product)
        self.assertEqual((stock.quantity, stock.reserved_quantity), (Decimal('0'), Decimal('0')))
        self.assertEqual(Sale.objects.filter(business=business).count(), 1)
        self.assertEqual(self._sale_outputs(business, product).count(), 1)
        sale = Sale.objects.get(business=business)
        payments = list(Payment.objects.filter(business=business))
        self.assertEqual([(p.sale_id, p.amount) for p in payments], [(sale.pk, PRICE)])

    @skipUnlessDBFeature('has_select_for_update')
    def test_one_reserved_unit_no_sale_is_registered(self):
        business, (c1, c2), product = self._scenario(quantity='1', reserved='1')
        # Sin salida no hay StockMovement: la primera se detiene al insertar
        # su venta, ya con la numeración tomada, que la segunda también pide.
        run = self._race(
            self._seller(business, c1, product), self._seller(business, c2, product), pause_on=Sale,
        )
        self.assertEqual(
            run.results, {'first': 'http_400:OUT_OF_STOCK', 'second': 'http_400:OUT_OF_STOCK'}, run,
        )
        stock = self._stock(business, product)
        self.assertEqual((stock.quantity, stock.reserved_quantity), (Decimal('1'), Decimal('1')))
        self.assertFalse(Sale.objects.filter(business=business).exists())
        self.assertFalse(StockMovement.objects.filter(business=business).exists())
        self.assertFalse(Payment.objects.filter(business=business).exists())


@skipUnless(connection.vendor == 'postgresql', 'Requiere PostgreSQL: pg_blocking_pids y locks consultivos.')
class PosConcurrentSameKeyTests(TransactionTestCase):
    """Bloque TJ.1: dos solicitudes simultáneas con la misma client_order_id."""

    _race = pr32.StockDocumentTransitionRaceTests._race

    def _fixture_teardown(self):
        pass

    _scenario = PosConcurrentSalesHttpTests._scenario

    def _poster(self, business, cashier, product, key, quantity):
        def run():
            try:
                client = pos._employee_client(cashier, business)
                amount = (PRICE * Decimal(quantity)).quantize(Decimal('0.01'))
                response = client.post(URL_SALES, {
                    'items': [{'product_id': str(product.pk), 'quantity': quantity}],
                    'payments': [{'method': 'cash', 'amount': str(amount)}],
                    'client_order_id': key,
                }, format='json')
                if response.status_code == 201:
                    return 'created'
                if response.status_code == 200 and response.data.get('duplicate'):
                    return 'duplicate'
                error = response.data.get('error') if hasattr(response, 'data') else None
                code = error.get('code') if isinstance(error, dict) else error
                return f'http_{response.status_code}:{code}'
            finally:
                connection.close()
        return run

    def _assert_single_sale(self, business, product, quantity):
        self.assertEqual(Sale.objects.filter(business=business).count(), 1)
        self.assertEqual(Payment.objects.filter(business=business).count(), 1)
        outs = StockMovement.objects.filter(business=business, product=product, movement_type=StockMovement.MovementType.OUT)
        self.assertEqual(list(outs.values_list('quantity', flat=True)), [Decimal(quantity)])
        self.assertEqual(ProductStock.objects.get(business=business, product=product).quantity, Decimal('5') - Decimal(quantity))

    @skipUnlessDBFeature('has_select_for_update')
    def test_two_equivalent_requests_create_one_sale(self):
        business, (c1, c2), product = self._scenario(quantity='5')
        key = str(uuid.uuid4())
        run = self._race(
            self._poster(business, c1, product, key, '1.5'),
            self._poster(business, c2, product, key, '1.50'),
            pause_on=StockMovement,
        )
        self.assertEqual(run.results, {'first': 'created', 'second': 'duplicate'}, run)
        self._assert_single_sale(business, product, '1.5')

    @skipUnlessDBFeature('has_select_for_update')
    def test_two_different_requests_with_same_key_conflict(self):
        business, (c1, c2), product = self._scenario(quantity='5')
        key = str(uuid.uuid4())
        run = self._race(
            self._poster(business, c1, product, key, '1'),
            self._poster(business, c2, product, key, '2'),
            pause_on=StockMovement,
        )
        self.assertEqual(run.results, {'first': 'created', 'second': 'http_409:IDEMPOTENCY_CONFLICT'}, run)
        self._assert_single_sale(business, product, '1')
