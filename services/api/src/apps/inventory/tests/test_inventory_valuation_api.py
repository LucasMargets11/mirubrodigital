"""
Bloque VAL — valorización física del inventario por ubicación.

Run with: python manage.py test apps.inventory.tests.test_inventory_valuation_api

Todo por HTTP real (`/api/v1/inventory/valuation/`), moviendo saldo con las
operaciones existentes (traslado, venta, confirmación de pedido). Datos
ficticios.
"""
import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import Membership
from apps.business.models import Business, CommercialSettings, Subscription
from apps.catalog.models import Product
from apps.customers.models import Customer
from apps.inventory.models import ProductStock, StockLocation
from apps.inventory.services import (
    create_stock_location,
    deactivate_stock_location,
    ensure_stock_record,
    get_primary_stock_location,
    rename_stock_location,
)
from apps.sales.models import Order, OrderItem

VALUATION = '/api/v1/inventory/valuation/'
TRANSFERS = '/api/v1/inventory/transfers/'
SALES = '/api/v1/sales/'


def _business(name='Negocio ficticio'):
    business = Business.objects.create(name=f'{name} {uuid.uuid4().hex[:6]}')
    Subscription.objects.create(business=business, plan='starter', status='active')
    commercial = CommercialSettings.objects.for_business(business)
    commercial.block_sales_if_no_open_cash_session = False
    commercial.allow_sell_without_stock = False
    commercial.save()
    return business


def _set_stock(business, product, location, quantity, reserved='0'):
    stock = ensure_stock_record(business, product, location=location)
    stock.quantity = Decimal(quantity)
    stock.reserved_quantity = Decimal(reserved)
    stock.save(update_fields=['quantity', 'reserved_quantity', 'updated_at'])
    return stock


def _writes(queries):
    return [
        q['sql'] for q in queries.captured_queries
        if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))
    ]


class ValuationTestCase(APITestCase):

    def _as(self, business, role='owner'):
        suffix = uuid.uuid4().hex[:8]
        user = get_user_model().objects.create_user(
            username=f'val-{role}-{suffix}', email=f'val-{role}-{suffix}@example.com', password='pass1234',
        )
        Membership.objects.create(user=user, business=business, role=role)
        self.client.force_authenticate(user=user)
        self.client.cookies['bid'] = str(business.id)
        return user

    def _get(self, **params):
        params.setdefault('active', 'all')
        response = self.client.get(VALUATION, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, getattr(response, 'data', None))
        return response.data

    def _row(self, data, product):
        rows = [row for row in data['items'] if row['product_id'] == str(product.pk)]
        self.assertEqual(len(rows), 1, 'cada producto aparece una sola vez')
        return rows[0]

    def _by_location(self, data):
        return {
            entry['location_name']: (entry['total_cost_value'], entry['total_sale_value'])
            for entry in data['by_location']
        }

    def _totals(self, data):
        return (data['totals']['total_cost_value'], data['totals']['total_sale_value'])

    def _assert_coherent(self, data):
        """Σ desglose = total (centavo a centavo, en Decimal)."""
        cost = sum((Decimal(e['total_cost_value']) for e in data['by_location']), Decimal('0'))
        sale = sum((Decimal(e['total_sale_value']) for e in data['by_location']), Decimal('0'))
        self.assertEqual(cost, Decimal(data['totals']['total_cost_value']))
        self.assertEqual(sale, Decimal(data['totals']['total_sale_value']))

    def _chascomus(self):
        """Local (principal) 3 · Depósito 10 · costo 100 · precio 150."""
        business = _business('Chascomús ficticio')
        local = rename_stock_location(
            business=business, location_id=get_primary_stock_location(business).pk, name='Local',
        )
        depot = create_stock_location(business=business, name='Depósito')
        lata = Product.objects.create(
            business=business, name='Lata ficticia 4 L', cost=Decimal('100'), price=Decimal('150'),
        )
        _set_stock(business, lata, local, '3')
        _set_stock(business, lata, depot, '10')
        return business, local, depot, lata


class AcceptanceWalkthroughTests(ValuationTestCase):

    def test_business_location_transfer_sale_and_reservation(self):
        business, local, depot, lata = self._chascomus()
        self._as(business, 'owner')
        stock_rows = ProductStock.objects.filter(business=business).count()
        locations = StockLocation.objects.filter(business=business).count()

        # Todo el negocio: 1.300 a costo, 1.950 a precio; desglose por ubicación.
        with CaptureQueriesContext(connection) as queries:
            data = self._get()
        self.assertEqual(_writes(queries), [])
        self.assertEqual(data['scope'], {
            'type': 'business', 'location_id': None, 'location_name': None, 'active_locations_count': 2,
        })
        self.assertEqual(self._totals(data), ('1300.00', '1950.00'))
        self.assertEqual(data['totals']['total_potential_profit'], '650.00')
        self.assertEqual(self._by_location(data), {
            'Local': ('300.00', '450.00'), 'Depósito': ('1000.00', '1500.00'),
        })
        self._assert_coherent(data)
        row = self._row(data, lata)
        self.assertEqual((row['qty'], row['cost_value'], row['sale_value']), ('13.00', '1300.00', '1950.00'))

        # Cada ubicación por separado.
        data = self._get(location_id=str(local.pk))
        self.assertEqual(data['scope']['type'], 'location')
        self.assertEqual(data['scope']['location_name'], 'Local')
        self.assertEqual(self._totals(data), ('300.00', '450.00'))
        self.assertEqual(self._row(data, lata)['qty'], '3.00')
        self.assertEqual(list(self._by_location(data)), ['Local'])
        data = self._get(location_id=str(depot.pk))
        self.assertEqual(self._totals(data), ('1000.00', '1500.00'))

        # Leer no crea ubicaciones ni saldos.
        self.assertEqual(ProductStock.objects.filter(business=business).count(), stock_rows)
        self.assertEqual(StockLocation.objects.filter(business=business).count(), locations)

        # Traslado 2 Depósito → Local: cambian las ubicaciones, no el total.
        response = self.client.post(TRANSFERS, {
            'origin_location_id': str(depot.pk),
            'destination_location_id': str(local.pk),
            'idempotency_key': f'v-{uuid.uuid4().hex}',
            'lines': [{'product_id': str(lata.pk), 'quantity': '2'}],
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        data = self._get()
        self.assertEqual(self._by_location(data), {
            'Local': ('500.00', '750.00'), 'Depósito': ('800.00', '1200.00'),
        })
        self.assertEqual(self._totals(data), ('1300.00', '1950.00'))
        self._assert_coherent(data)

        # Venta de 1 del Local: 4 + 8 = 12 → 1.200 / 1.800.
        response = self.client.post(SALES, {
            'payment_method': 'cash',
            'items': [{'product_id': str(lata.pk), 'quantity': '1'}],
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        data = self._get()
        self.assertEqual(self._row(data, lata)['qty'], '12.00')
        self.assertEqual(self._totals(data), ('1200.00', '1800.00'))
        self.assertEqual(self._by_location(data), {
            'Local': ('400.00', '600.00'), 'Depósito': ('800.00', '1200.00'),
        })

        # Reservar 1 (confirmación de pedido) no cambia la valorización física.
        customer = Customer.objects.create(business=business, name='Cliente ficticio')
        order = Order.objects.create(
            business=business, number=f'O-{uuid.uuid4().hex[:6]}', customer=customer, status=Order.Status.DRAFT,
        )
        OrderItem.objects.create(
            order=order, product=lata, name_snapshot=lata.name,
            unit_price=Decimal('150'), quantity=Decimal('1'), subtotal=Decimal('150'),
        )
        response = self.client.post(f'/api/v1/sales/orders/{order.pk}/confirm/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(ProductStock.objects.get(product=lata, location=local).reserved_quantity, Decimal('1'))
        data = self._get()
        self.assertEqual(self._totals(data), ('1200.00', '1800.00'))
        self.assertEqual(self._row(data, lata)['qty'], '12.00')


class ValuationCasesTests(ValuationTestCase):

    def test_fractional_quantities_and_cents_use_aggregate_quantity(self):
        business, local, depot, _ = self._chascomus()
        self._as(business, 'owner')
        # Producto = ROUND(4,00 × 33,33) = 133,32 (no 83,33 + 50,00 = 133,33).
        # Reparto: pisos 83,32 + 49,99 = 133,31; falta 1 centavo; restos
        # 0,005 y 0,005 empatan → la principal: Local 83,33 · Depósito 49,99.
        diluyente = Product.objects.create(
            business=business, name='Diluyente ficticio', cost=Decimal('10.01'), price=Decimal('33.33'),
        )
        _set_stock(business, diluyente, local, '2.5')
        _set_stock(business, diluyente, depot, '1.5')
        data = self._get(q='Diluyente')
        row = self._row(data, diluyente)
        self.assertEqual(row['qty'], '4.00')
        self.assertEqual(row['sale_value'], '133.32')
        # Costo = ROUND(4 × 10,01) = 40,04 → Local 25,03 · Depósito 15,01.
        self.assertEqual(row['cost_value'], '40.04')
        self.assertEqual(row['potential_profit'], '93.28')
        self.assertEqual(self._by_location(data), {
            'Local': ('25.03', '83.33'), 'Depósito': ('15.01', '49.99'),
        })
        self.assertEqual(self._totals(data), ('40.04', '133.32'))
        self._assert_coherent(data)
        # Cada ubicación consultada sola devuelve su parte del reparto.
        local_row = self._row(self._get(q='Diluyente', location_id=str(local.pk)), diluyente)
        depot_row = self._row(self._get(q='Diluyente', location_id=str(depot.pk)), diluyente)
        self.assertEqual((local_row['cost_value'], local_row['sale_value']), ('25.03', '83.33'))
        self.assertEqual((depot_row['cost_value'], depot_row['sale_value']), ('15.01', '49.99'))

    def test_product_without_stock_row_appears_with_zero(self):
        business, local, depot, lata = self._chascomus()
        self._as(business, 'owner')
        nuevo = Product.objects.create(business=business, name='Rodillo ficticio', cost=Decimal('5'), price=Decimal('9'))
        with CaptureQueriesContext(connection) as queries:
            data = self._get()
        self.assertEqual(_writes(queries), [])
        row = self._row(data, nuevo)
        self.assertEqual((row['qty'], row['sale_value'], row['cost_value']), ('0.00', '0.00', '0.00'))
        self.assertFalse(ProductStock.objects.filter(product=nuevo).exists())
        self.assertEqual(self._totals(data), ('1300.00', '1950.00'))
        # hide_zero lo saca de la lista sin cambiar los totales.
        data = self._get(hide_zero='true')
        self.assertEqual([r['product_id'] for r in data['items']], [str(lata.pk)])
        self.assertEqual(self._totals(data), ('1300.00', '1950.00'))

    def test_zero_cost_and_price_are_flagged_not_invented(self):
        business, local, _, _ = self._chascomus()
        self._as(business, 'owner')
        sin_costo = Product.objects.create(business=business, name='Pincel sin costo', price=Decimal('20'))
        sin_precio = Product.objects.create(business=business, name='Lija sin precio', cost=Decimal('4'))
        _set_stock(business, sin_costo, local, '2')
        _set_stock(business, sin_precio, local, '3')
        data = self._get()
        row = self._row(data, sin_costo)
        self.assertEqual((row['cost'], row['cost_value'], row['sale_value']), ('0.00', '0.00', '40.00'))
        self.assertTrue(row['missing_cost'])
        self.assertFalse(row['missing_price'])
        row = self._row(data, sin_precio)
        self.assertEqual((row['cost_value'], row['sale_value']), ('12.00', '0.00'))
        self.assertTrue(row['missing_price'])
        self.assertIsNone(row['margin_pct'])
        self.assertEqual(data['anomalies']['missing_cost_items_count'], 1)
        self.assertEqual(data['anomalies']['missing_price_items_count'], 1)
        self.assertEqual(self._totals(data), ('1312.00', '1990.00'))

    def test_negative_stock_subtracts_and_is_reported(self):
        business, local, depot, lata = self._chascomus()
        self._as(business, 'owner')
        _set_stock(business, lata, local, '-2')
        data = self._get()
        # -2 + 10 = 8 → 800 / 1.200; el Local resta.
        self.assertEqual(self._by_location(data), {
            'Local': ('-200.00', '-300.00'), 'Depósito': ('1000.00', '1500.00'),
        })
        self.assertEqual(self._totals(data), ('800.00', '1200.00'))
        self.assertFalse(self._row(data, lata)['negative_stock'])  # el negocio queda en 8
        self.assertEqual(data['anomalies']['negative_items_count'], 0)

        data = self._get(location_id=str(local.pk))
        row = self._row(data, lata)
        self.assertEqual((row['qty'], row['sale_value']), ('-2.00', '-300.00'))
        self.assertTrue(row['negative_stock'])
        self.assertEqual(data['anomalies']['negative_items_count'], 1)
        self.assertEqual(data['anomalies']['negative_sale_value'], '-300.00')
        self.assertEqual(data['anomalies']['negative_cost_value'], '-200.00')
        self.assertEqual(self._totals(data), ('-200.00', '-300.00'))
        # hide_zero conserva el negativo; only_in_stock (contrato previo) lo saca.
        self.assertEqual(len(self._get(location_id=str(local.pk), hide_zero='true')['items']), 1)
        self.assertEqual(self._get(location_id=str(local.pk), only_in_stock='true')['items'], [])

    def test_pagination_and_filters_keep_totals_of_the_whole_set(self):
        business, local, depot, lata = self._chascomus()
        self._as(business, 'owner')
        for index in range(30):
            product = Product.objects.create(
                business=business, name=f'Esmalte ficticio {index:02d}', cost=Decimal('1.10'), price=Decimal('2.25'),
            )
            _set_stock(business, product, depot, '1')
        data = self._get(limit=10, offset=0, sort='name_asc')
        self.assertEqual(len(data['items']), 10)
        self.assertEqual(data['pagination'], {'count': 31, 'limit': 10, 'offset': 0})
        self.assertEqual(data['totals']['items_count'], 31)
        # 1.300 + 30 × 1,10 = 1.333 · 1.950 + 30 × 2,25 = 2.017,50
        self.assertEqual(self._totals(data), ('1333.00', '2017.50'))
        last = self._get(limit=10, offset=30, sort='name_asc')
        self.assertEqual([r['name'] for r in last['items']], ['Lata ficticia 4 L'])
        self.assertEqual(self._totals(last), ('1333.00', '2017.50'))
        # Búsqueda: los totales y el desglose son del conjunto filtrado.
        data = self._get(q='Esmalte', location_id=str(depot.pk))
        self.assertEqual(data['totals']['items_count'], 30)
        self.assertEqual(self._totals(data), ('33.00', '67.50'))
        data = self._get(q='Esmalte')
        self.assertEqual(self._by_location(data), {'Local': ('0.00', '0.00'), 'Depósito': ('33.00', '67.50')})
        self._assert_coherent(data)

    def test_inactive_products_follow_the_active_filter(self):
        business, local, _, lata = self._chascomus()
        self._as(business, 'owner')
        viejo = Product.objects.create(
            business=business, name='Producto discontinuado', cost=Decimal('10'), price=Decimal('20'), is_active=False,
        )
        _set_stock(business, viejo, local, '1')
        everything = self._get(active='all')
        self.assertEqual(self._totals(everything), ('1310.00', '1970.00'))
        self.assertEqual(everything['anomalies']['inactive_with_stock_count'], 1)
        self.assertFalse(self._row(everything, viejo)['is_active'])
        self.assertEqual(self._totals(self._get(active='true')), ('1300.00', '1950.00'))
        self.assertEqual(self._totals(self._get(active='false')), ('10.00', '20.00'))
        # Sin parámetro: contrato previo (solo activos).
        response = self.client.get(VALUATION)
        self.assertEqual(response.data['totals']['total_sale_value'], '1950.00')

    def test_deactivated_location_is_out_of_scope_and_not_selectable(self):
        business, local, depot, lata = self._chascomus()
        self._as(business, 'owner')
        vacio = create_stock_location(business=business, name='Depósito viejo')
        deactivate_stock_location(business=business, location_id=vacio.pk)
        data = self._get()
        self.assertEqual(list(self._by_location(data)), ['Local', 'Depósito'])
        self.assertEqual(data['scope']['active_locations_count'], 2)
        response = self.client.get(VALUATION, {'location_id': str(vacio.pk)})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['error']['code'], 'LOCATION_INACTIVE')

    def test_business_isolation(self):
        business, local, depot, lata = self._chascomus()
        other, other_local, other_depot, other_lata = self._chascomus()
        _set_stock(other, other_lata, other_depot, '999')
        self._as(business, 'owner')
        data = self._get()
        self.assertEqual([r['product_id'] for r in data['items']], [str(lata.pk)])
        self.assertEqual(self._totals(data), ('1300.00', '1950.00'))
        self.assertNotIn(str(other_depot.pk), [e['location_id'] for e in data['by_location']])
        for foreign in (str(other_depot.pk), str(uuid.uuid4()), 'no-es-uuid'):
            response = self.client.get(VALUATION, {'location_id': foreign})
            self.assertEqual(response.status_code, 404, foreign)
            self.assertNotIn('items', response.data)

    def test_cost_fields_require_manage_products(self):
        business, local, depot, lata = self._chascomus()
        Product.objects.create(business=business, name='Pincel sin costo', price=Decimal('20'))
        self._as(business, 'staff')  # view_stock sin manage_products
        data = self._get(sort='profit_desc')
        self.assertEqual(data['totals']['total_sale_value'], '1950.00')
        self.assertIsNone(data['totals']['total_cost_value'])
        self.assertIsNone(data['totals']['total_potential_profit'])
        self.assertIsNone(data['anomalies']['missing_cost_items_count'])
        self.assertIsNone(data['anomalies']['negative_cost_value'])
        for entry in data['by_location']:
            self.assertIsNone(entry['total_cost_value'])
            self.assertIsNone(entry['total_potential_profit'])
        for row in data['items']:
            for key in ('cost', 'cost_value', 'potential_profit', 'margin_pct', 'missing_cost'):
                self.assertNotIn(key, row)
        self._as(business, 'cashier')  # sin view_stock
        self.assertEqual(self.client.get(VALUATION).status_code, 403)

    def test_single_location_business(self):
        business = _business('Una sola ubicación')
        local = get_primary_stock_location(business)
        product = Product.objects.create(business=business, name='Lata', cost=Decimal('100'), price=Decimal('150'))
        _set_stock(business, product, local, '3')
        self._as(business, 'owner')
        data = self._get()
        self.assertEqual(data['scope']['active_locations_count'], 1)
        self.assertEqual(len(data['by_location']), 1)
        self.assertEqual(self._totals(data), ('300.00', '450.00'))

    def test_new_business_without_locations_reads_without_writing(self):
        business = _business('Sin ubicaciones')
        Product.objects.create(business=business, name='Lata', cost=Decimal('100'), price=Decimal('150'))
        self._as(business, 'owner')
        with CaptureQueriesContext(connection) as queries:
            data = self._get()
        self.assertEqual(_writes(queries), [])
        self.assertFalse(StockLocation.objects.filter(business=business).exists())
        self.assertEqual(data['by_location'], [])
        self.assertEqual(self._totals(data), ('0.00', '0.00'))
        self.assertEqual(data['items'][0]['qty'], '0.00')

    def test_query_count_does_not_grow_with_products_or_locations(self):
        business, local, depot, lata = self._chascomus()
        self._as(business, 'owner')
        with CaptureQueriesContext(connection) as small:
            self._get()
        extra = create_stock_location(business=business, name='Depósito 3')
        for index in range(20):
            product = Product.objects.create(business=business, name=f'P {index}', cost=Decimal('1'), price=Decimal('2'))
            _set_stock(business, product, local, '1')
            _set_stock(business, product, extra, '2')
        with CaptureQueriesContext(connection) as large:
            data = self._get()
        self.assertEqual(len(data['items']), 21)
        self.assertEqual(len(large.captured_queries), len(small.captured_queries))


class RoundingConservationTests(ValuationTestCase):
    """Un traslado no cambia cantidad ni costo: tampoco puede cambiar el valor."""

    def _cent_product(self):
        business = _business('Centavos')
        local = rename_stock_location(
            business=business, location_id=get_primary_stock_location(business).pk, name='Local',
        )
        depot = create_stock_location(business=business, name='Depósito')
        tornillo = Product.objects.create(
            business=business, name='Tornillo ficticio', cost=Decimal('0.01'), price=Decimal('0.01'),
        )
        self._as(business, 'owner')
        return business, local, depot, tornillo

    def _transfer(self, origin, destination, product, quantity):
        response = self.client.post(TRANSFERS, {
            'origin_location_id': str(origin.pk),
            'destination_location_id': str(destination.pk),
            'idempotency_key': f'r-{uuid.uuid4().hex}',
            'lines': [{'product_id': str(product.pk), 'quantity': quantity}],
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)

    def test_half_and_half_keeps_total_after_transfer(self):
        business, local, depot, tornillo = self._cent_product()
        _set_stock(business, tornillo, local, '0.50')
        _set_stock(business, tornillo, depot, '0.50')

        before = self._get()
        # Total físico 1,00 × 0,01 = 0,01 (no 0,01 + 0,01).
        self.assertEqual(self._totals(before), ('0.01', '0.01'))
        self.assertEqual(self._row(before, tornillo)['cost_value'], '0.01')
        # El centavo va a una sola ubicación (empate → la principal).
        self.assertEqual(self._by_location(before), {'Local': ('0.01', '0.01'), 'Depósito': ('0.00', '0.00')})
        self._assert_coherent(before)
        # Consultar cada ubicación devuelve su parte del reparto.
        self.assertEqual(self._totals(self._get(location_id=str(local.pk))), ('0.01', '0.01'))
        self.assertEqual(self._totals(self._get(location_id=str(depot.pk))), ('0.00', '0.00'))
        self.assertEqual(self._row(self._get(location_id=str(depot.pk)), tornillo)['qty'], '0.50')

        self._transfer(depot, local, tornillo, '0.50')
        after = self._get()
        self.assertEqual(self._totals(after), ('0.01', '0.01'))
        self.assertEqual(self._by_location(after), {'Local': ('0.01', '0.01'), 'Depósito': ('0.00', '0.00')})
        self._assert_coherent(after)

    def test_negative_balance_keeps_total_after_transfer(self):
        business, local, depot, tornillo = self._cent_product()
        _set_stock(business, tornillo, local, '-0.50')
        _set_stock(business, tornillo, depot, '1.50')

        before = self._get()
        # Total físico 1,00 → 0,01. El negativo no se oculta: Local resta.
        self.assertEqual(self._row(before, tornillo)['qty'], '1.00')
        self.assertEqual(self._totals(before), ('0.01', '0.01'))
        self._assert_coherent(before)
        local_view = self._get(location_id=str(local.pk))
        row = self._row(local_view, tornillo)
        self.assertEqual(row['qty'], '-0.50')
        self.assertTrue(row['negative_stock'])
        self.assertEqual(local_view['anomalies']['negative_items_count'], 1)
        parts = [
            Decimal(self._get(location_id=str(loc.pk))['totals']['total_cost_value'])
            for loc in (local, depot)
        ]
        self.assertEqual(sum(parts), Decimal('0.01'))

        self._transfer(depot, local, tornillo, '0.50')
        self.assertEqual(ProductStock.objects.get(product=tornillo, location=local).quantity, Decimal('0.00'))
        after = self._get()
        self.assertEqual(self._totals(after), ('0.01', '0.01'))
        self.assertEqual(self._by_location(after), {'Local': ('0.00', '0.00'), 'Depósito': ('0.01', '0.01')})
        self._assert_coherent(after)

    def test_many_locations_distribute_cents_deterministically(self):
        business, local, depot, tornillo = self._cent_product()
        third = create_stock_location(business=business, name='Anexo')
        # 0,3 + 0,3 + 0,4 = 1,00 × 0,01 → 0,01; restos 0,003/0,003/0,004:
        # el centavo va al mayor resto (Depósito), no a la principal.
        _set_stock(business, tornillo, local, '0.30')
        _set_stock(business, tornillo, third, '0.30')
        _set_stock(business, tornillo, depot, '0.40')
        data = self._get()
        self.assertEqual(self._totals(data), ('0.01', '0.01'))
        self.assertEqual(self._by_location(data), {
            'Local': ('0.00', '0.00'), 'Anexo': ('0.00', '0.00'), 'Depósito': ('0.01', '0.01'),
        })
        for _ in range(3):
            self.assertEqual(self._by_location(self._get()), self._by_location(data))
