"""
Bloque C — existencias por producto y ubicación (Stock → Inventario).

Run with: python manage.py test apps.inventory.tests.test_stock_by_location_api

Todo por HTTP real (`/api/v1/inventory/stock/by-location/`), con las
operaciones existentes para mover saldo (traslado, venta, confirmación de
pedido). Datos ficticios.
"""
import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import Membership, RolePermissionOverride
from apps.business.models import Business, CommercialSettings, Subscription
from apps.catalog.models import Product, ProductCategory
from apps.customers.models import Customer
from apps.inventory.models import ProductStock, StockLocation, StockMovement
from apps.inventory.services import (
    create_stock_location,
    deactivate_stock_location,
    ensure_stock_record,
    get_primary_stock_location,
    rename_stock_location,
)
from apps.sales.models import Order, OrderItem

BY_LOCATION = '/api/v1/inventory/stock/by-location/'
STOCK = '/api/v1/inventory/stock/'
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


def _by_name(row):
    return {entry['location_name']: entry for entry in row['locations']}


class ByLocationTestCase(APITestCase):

    def _as(self, business, role='owner'):
        suffix = uuid.uuid4().hex[:8]
        user = get_user_model().objects.create_user(
            username=f'inv-{role}-{suffix}', email=f'inv-{role}-{suffix}@example.com', password='pass1234',
        )
        Membership.objects.create(user=user, business=business, role=role)
        self.client.force_authenticate(user=user)
        self.client.cookies['bid'] = str(business.id)
        return user

    def _get(self, **params):
        response = self.client.get(BY_LOCATION, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, getattr(response, 'data', None))
        return response.data

    def _row(self, data, product):
        rows = [row for row in data['results'] if row['product']['id'] == str(product.pk)]
        self.assertEqual(len(rows), 1, 'cada producto aparece una sola vez')
        return rows[0]

    def _chascomus(self):
        """Local (principal) 3 · Depósito 10 · Depósito 2 sin fila de saldo."""
        business = _business('Chascomús ficticio')
        local = rename_stock_location(
            business=business, location_id=get_primary_stock_location(business).pk, name='Local',
        )
        depot = create_stock_location(business=business, name='Depósito')
        depot2 = create_stock_location(business=business, name='Depósito 2')
        lata = Product.objects.create(business=business, name='Lata ficticia 4 L', price=Decimal('100'))
        _set_stock(business, lata, local, '3')
        _set_stock(business, lata, depot, '10')
        return business, local, depot, depot2, lata


class ChascomusWalkthroughTests(ByLocationTestCase):

    def _assert_row(self, row, expected, total):
        self.assertEqual(row['business_physical_quantity'], total)
        got = {
            name: (e['physical_quantity'], e['reserved_quantity'], e['available_quantity'], e['sellable_quantity'])
            for name, e in _by_name(row).items()
        }
        self.assertEqual(got, expected)

    def test_breakdown_filter_transfer_sale_and_reservation(self):
        business, local, depot, depot2, lata = self._chascomus()
        user = self._as(business, 'owner')
        stock_rows = ProductStock.objects.filter(business=business).count()
        locations = StockLocation.objects.filter(business=business).count()

        # 1) Todas las ubicaciones, sin escrituras.
        with CaptureQueriesContext(connection) as queries:
            data = self._get()
        self.assertEqual(_writes(queries), [])
        self.assertEqual([loc['name'] for loc in data['locations']], ['Local', 'Depósito', 'Depósito 2'])
        self.assertTrue(data['locations'][0]['is_primary'])
        self.assertIsNone(data['location_id'])
        row = self._row(data, lata)
        self._assert_row(row, {
            'Local': ('3.00', '0.00', '3.00', '3.00'),
            'Depósito': ('10.00', '0.00', '10.00', '10.00'),
            'Depósito 2': ('0.00', '0.00', '0.00', '0.00'),
        }, '13.00')
        self.assertEqual(_by_name(row)['Depósito 2']['location_id'], str(depot2.pk))

        # 2) Solo Depósito: cambia el desglose, no el total del negocio.
        with CaptureQueriesContext(connection) as queries:
            data = self._get(location_id=str(depot.pk))
        self.assertEqual(_writes(queries), [])
        self.assertEqual(data['location_id'], str(depot.pk))
        self.assertEqual([loc['name'] for loc in data['locations']], ['Depósito'])
        self._assert_row(self._row(data, lata), {'Depósito': ('10.00', '0.00', '10.00', '10.00')}, '13.00')

        # Depósito 2 sin fila: sigue sin fila después de leer.
        self.assertEqual(ProductStock.objects.filter(business=business).count(), stock_rows)
        self.assertEqual(StockLocation.objects.filter(business=business).count(), locations)
        self.assertFalse(ProductStock.objects.filter(location=depot2).exists())

        # La lista existente conserva su significado: físico de la principal.
        legacy = self.client.get(STOCK)
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual([(r['product']['id'], r['quantity']) for r in legacy.data], [(str(lata.pk), '3.00')])

        # 3) Traslado existente: 2 del Depósito al Local → 5 y 8, total 13.
        response = self.client.post(TRANSFERS, {
            'origin_location_id': str(depot.pk),
            'destination_location_id': str(local.pk),
            'idempotency_key': f'c-{uuid.uuid4().hex}',
            'lines': [{'product_id': str(lata.pk), 'quantity': '2'}],
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self._assert_row(self._row(self._get(), lata), {
            'Local': ('5.00', '0.00', '5.00', '5.00'),
            'Depósito': ('8.00', '0.00', '8.00', '8.00'),
            'Depósito 2': ('0.00', '0.00', '0.00', '0.00'),
        }, '13.00')

        # 4) Venta de 1 desde el Local (la venta descuenta de la principal) → 4 y 8, total 12.
        response = self.client.post(SALES, {
            'payment_method': 'cash',
            'items': [{'product_id': str(lata.pk), 'quantity': '1'}],
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self._assert_row(self._row(self._get(), lata), {
            'Local': ('4.00', '0.00', '4.00', '4.00'),
            'Depósito': ('8.00', '0.00', '8.00', '8.00'),
            'Depósito 2': ('0.00', '0.00', '0.00', '0.00'),
        }, '12.00')

        # 5) Reserva de 1 en el Local (confirmación de pedido): 4 físicas,
        #    1 reservada, 3 vendibles; total físico del negocio sigue en 12.
        customer = Customer.objects.create(business=business, name='Cliente ficticio')
        order = Order.objects.create(
            business=business, number=f'O-{uuid.uuid4().hex[:6]}', customer=customer, status=Order.Status.DRAFT,
        )
        OrderItem.objects.create(
            order=order, product=lata, name_snapshot=lata.name,
            unit_price=Decimal('100'), quantity=Decimal('1'), subtotal=Decimal('100'),
        )
        response = self.client.post(f'/api/v1/sales/orders/{order.pk}/confirm/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        data = self._get()
        self._assert_row(self._row(data, lata), {
            'Local': ('4.00', '1.00', '3.00', '3.00'),
            'Depósito': ('8.00', '0.00', '8.00', '8.00'),
            'Depósito 2': ('0.00', '0.00', '0.00', '0.00'),
        }, '12.00')
        self._assert_row(
            self._row(self._get(location_id=str(local.pk)), lata),
            {'Local': ('4.00', '1.00', '3.00', '3.00')},
            '12.00',
        )
        self.assertFalse(ProductStock.objects.filter(location=depot2).exists())
        self.assertIsNotNone(user)


class ByLocationCasesTests(ByLocationTestCase):

    def test_decimals_keep_two_places_and_total_sums_every_location(self):
        business, local, depot, _depot2, _lata = self._chascomus()
        pintura = Product.objects.create(business=business, name='Pintura a granel')
        _set_stock(business, pintura, local, '2.5', reserved='0.75')
        _set_stock(business, pintura, depot, '1.25')
        self._as(business)
        row = self._row(self._get(), pintura)
        self.assertEqual(row['business_physical_quantity'], '3.75')
        self.assertEqual(
            {k: _by_name(row)['Local'][k] for k in ('physical_quantity', 'reserved_quantity', 'available_quantity', 'sellable_quantity')},
            {'physical_quantity': '2.50', 'reserved_quantity': '0.75', 'available_quantity': '1.75', 'sellable_quantity': '1.75'},
        )
        filtered = self._row(self._get(location_id=str(depot.pk)), pintura)
        self.assertEqual(filtered['business_physical_quantity'], '3.75')
        self.assertEqual(filtered['locations'][0]['physical_quantity'], '1.25')

    def test_negative_available_shows_zero_sellable(self):
        business, local, _depot, _depot2, _lata = self._chascomus()
        rodillo = Product.objects.create(business=business, name='Rodillo')
        _set_stock(business, rodillo, local, '1', reserved='3')
        self._as(business)
        entry = _by_name(self._row(self._get(), rodillo))['Local']
        self.assertEqual(
            (entry['physical_quantity'], entry['reserved_quantity'], entry['available_quantity'], entry['sellable_quantity']),
            ('1.00', '3.00', '-2.00', '0.00'),
        )

    def test_product_without_any_stock_row_appears_once_with_zeros(self):
        business, *_ = self._chascomus()
        pincel = Product.objects.create(business=business, name='Pincel sin saldo')
        self._as(business)
        row = self._row(self._get(), pincel)
        self.assertEqual(row['business_physical_quantity'], '0.00')
        self.assertEqual(len(row['locations']), 3)
        for entry in row['locations']:
            self.assertEqual(
                (entry['physical_quantity'], entry['reserved_quantity'], entry['available_quantity'], entry['sellable_quantity']),
                ('0.00', '0.00', '0.00', '0.00'),
            )
        self.assertFalse(ProductStock.objects.filter(product=pincel).exists())
        # Tampoco aparece en la lista existente (filas de saldo): por eso la ruta nueva.
        self.assertNotIn(str(pincel.pk), [r['product']['id'] for r in self.client.get(STOCK).data])

    def test_new_business_without_primary_reads_without_writing(self):
        business = _business('Nuevo')
        lata = Product.objects.create(business=business, name='Lata')
        self._as(business)
        with CaptureQueriesContext(connection) as queries:
            data = self._get()
        self.assertEqual(_writes(queries), [])
        self.assertFalse(StockLocation.objects.filter(business=business).exists())
        self.assertFalse(ProductStock.objects.filter(business=business).exists())
        self.assertEqual(data['locations'], [{'id': None, 'name': 'Local principal', 'is_primary': True}])
        row = self._row(data, lata)
        self.assertEqual(row['business_physical_quantity'], '0.00')
        self.assertEqual(row['locations'][0]['location_id'], None)
        self.assertEqual(row['locations'][0]['physical_quantity'], '0.00')

    def test_deactivated_location_is_left_out_and_cannot_be_selected(self):
        business, local, depot, depot2, lata = self._chascomus()
        deactivate_stock_location(business=business, location_id=depot2.pk)
        self._as(business)
        data = self._get()
        self.assertEqual([loc['name'] for loc in data['locations']], ['Local', 'Depósito'])
        self.assertEqual(self._row(data, lata)['business_physical_quantity'], '13.00')
        response = self.client.get(BY_LOCATION, {'location_id': str(depot2.pk)})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['error']['code'], 'LOCATION_INACTIVE')
        # El historial sigue por las rutas existentes.
        self.assertEqual(self.client.get(f'/api/v1/inventory/locations/{depot2.pk}/').status_code, 200)
        self.assertEqual(self.client.get(TRANSFERS, {'location_id': str(depot2.pk)}).status_code, 200)

    def test_business_isolation(self):
        business, local, depot, _depot2, lata = self._chascomus()
        other, o_local, o_depot, _o2, o_lata = self._chascomus()
        _set_stock(other, o_lata, o_local, '99')
        self._as(business)
        data = self._get()
        self.assertEqual([row['product']['id'] for row in data['results']], [str(lata.pk)])
        self.assertEqual(data['count'], 1)
        self.assertEqual(self._row(data, lata)['business_physical_quantity'], '13.00')
        self.assertNotIn(str(o_depot.pk), [loc['id'] for loc in data['locations']])
        self.assertEqual(self.client.get(BY_LOCATION, {'location_id': str(o_depot.pk)}).status_code, 404)
        self.assertEqual(self.client.get(BY_LOCATION, {'location_id': 'no-es-uuid'}).status_code, 404)

    def test_requires_view_stock(self):
        business, *_ = self._chascomus()
        RolePermissionOverride.objects.create(
            business=business, role='manager', service='gestion', permission='view_stock', enabled=False,
        )
        self._as(business, 'manager')
        self.assertEqual(self.client.get(BY_LOCATION).status_code, 403)
        self._as(business, 'owner')
        self.assertEqual(self.client.get(BY_LOCATION).status_code, 200)

    def test_search_category_inactive_and_ordering(self):
        business, local, *_ = self._chascomus()
        category = ProductCategory.objects.create(business=business, name='Pinturas')
        Product.objects.create(business=business, name='Azul', sku='AZ-1', category=category)
        Product.objects.create(business=business, name='Viejo', is_active=False)
        self._as(business)
        self.assertEqual([r['product']['name'] for r in self._get(search='az-')['results']], ['Azul'])
        self.assertEqual([r['product']['name'] for r in self._get(category=str(category.pk))['results']], ['Azul'])
        self.assertEqual([r['product']['name'] for r in self._get(category='null')['results']], ['Lata ficticia 4 L'])
        self.assertEqual([r['product']['name'] for r in self._get(ordering='-name')['results']], ['Lata ficticia 4 L', 'Azul'])
        self.assertIn('Viejo', [r['product']['name'] for r in self._get(include_inactive='true')['results']])


class ByLocationPaginationAndQueriesTests(ByLocationTestCase):

    def _catalog(self, products, extra_locations):
        business = _business('Paginado')
        local = get_primary_stock_location(business)
        locations = [local] + [create_stock_location(business=business, name=f'Depósito {i}') for i in range(extra_locations)]
        created = []
        for index in range(products):
            product = Product.objects.create(business=business, name=f'Producto {index:02d}')
            for offset, location in enumerate(locations):
                if (index + offset) % 3:  # algunas ubicaciones sin fila
                    _set_stock(business, product, location, f'{index + offset}.5', reserved='0.5')
            created.append(product)
        return business, locations, created

    def _count_queries(self, **params):
        with CaptureQueriesContext(connection) as queries:
            data = self._get(**params)
        self.assertEqual(_writes(queries), [])
        return len(queries.captured_queries), data

    def _expected_total(self, product):
        return sum((s.quantity for s in ProductStock.objects.filter(product=product)), Decimal('0'))

    def test_query_count_is_bounded_by_page_and_locations(self):
        small_business, _, _ = self._catalog(products=2, extra_locations=1)
        self._as(small_business)
        small, _ = self._count_queries()

        big_business, locations, products = self._catalog(products=12, extra_locations=4)
        self._as(big_business)
        big, data = self._count_queries(limit=10)
        self.assertEqual(big, small, 'la cantidad de consultas no depende de productos ni ubicaciones')
        self.assertEqual(len(data['results']), 10)
        self.assertEqual(len(data['results'][0]['locations']), 5)
        for row in data['results']:
            product = next(p for p in products if str(p.pk) == row['product']['id'])
            self.assertEqual(Decimal(row['business_physical_quantity']), self._expected_total(product))

        # Filtrar por ubicación: mismas consultas y mismos totales.
        filtered, filtered_data = self._count_queries(limit=10, location_id=str(locations[2].pk))
        self.assertEqual(filtered, small)
        self.assertEqual(
            [(r['product']['id'], r['business_physical_quantity']) for r in filtered_data['results']],
            [(r['product']['id'], r['business_physical_quantity']) for r in data['results']],
        )
        self.assertTrue(all(len(r['locations']) == 1 for r in filtered_data['results']))

    def test_paginates_by_product(self):
        business, _, products = self._catalog(products=5, extra_locations=2)
        self._as(business)
        first = self._get(limit=2)
        self.assertEqual(first['count'], 5)
        self.assertIsNone(first['previous'])
        self.assertIn('offset=2', first['next'])
        seen = []
        for offset in (0, 2, 4):
            seen += [r['product']['id'] for r in self._get(limit=2, offset=offset)['results']]
        self.assertEqual(seen, [str(p.pk) for p in sorted(products, key=lambda p: p.name)])
        self.assertEqual(StockMovement.objects.filter(business=business).count(), 0)


class PrimaryStatusTests(ByLocationTestCase):
    """Bloque E: semáforo vigente sobre el físico de la principal (enlaces del panel)."""

    def test_status_filter_and_badge_use_primary_physical(self):
        business, local, depot, _depot2, lata = self._chascomus()  # Local 3 · Depósito 10
        lata.stock_min = Decimal('5')
        lata.save(update_fields=['stock_min'])
        sin_saldo = Product.objects.create(business=business, name='Sin saldo', stock_min=Decimal('1'))
        sobra = Product.objects.create(business=business, name='Sobra', stock_min=Decimal('1'))
        _set_stock(business, sobra, local, '2.5')
        self._as(business)
        rows = {r['product']['name']: r['primary_status'] for r in self._get()['results']}
        self.assertEqual(rows, {'Lata ficticia 4 L': 'low', 'Sin saldo': 'out', 'Sobra': 'ok'})
        self.assertEqual([r['product']['name'] for r in self._get(status='low')['results']], ['Lata ficticia 4 L'])
        self.assertEqual([r['product']['name'] for r in self._get(status='out')['results']], ['Sin saldo'])
        self.assertEqual([r['product']['name'] for r in self._get(status='ok')['results']], ['Sobra'])
        # Mismo conjunto que la lista vigente (`stock/?status=low`).
        legacy = self.client.get(STOCK, {'status': 'low'}).data
        self.assertEqual([r['product']['name'] for r in legacy], ['Lata ficticia 4 L'])
        # El filtro de ubicación no cambia el estado (sigue siendo el de la principal).
        filtered = self._get(status='low', location_id=str(depot.pk))
        self.assertEqual(filtered['results'][0]['locations'][0]['physical_quantity'], '10.00')
        self.assertEqual(filtered['results'][0]['primary_status'], 'low')

    def test_status_filter_keeps_query_count(self):
        business, _local, _depot, _depot2, lata = self._chascomus()
        lata.stock_min = Decimal('5')
        lata.save(update_fields=['stock_min'])
        self._as(business)
        self._get()  # precalienta la sesión
        with CaptureQueriesContext(connection) as plain:
            self._get()
        with CaptureQueriesContext(connection) as filtered:
            data = self._get(status='low')
        self.assertEqual(len(data['results']), 1)
        self.assertEqual(len(plain.captured_queries), len(filtered.captured_queries))
        self.assertEqual(_writes(filtered), [])


class ProductIdsFilterTests(ByLocationTestCase):

    def test_product_ids_limits_to_those_products_of_the_business(self):
        business, local, depot, _depot2, lata = self._chascomus()
        otro = Product.objects.create(business=business, name='Otro')
        Product.objects.create(business=business, name='Fuera de la lista')
        foreign_business, *_rest, foreign_lata = self._chascomus()
        self._as(business)
        data = self._get(product_ids=f'{lata.pk},{otro.pk},{foreign_lata.pk},no-es-uuid', location_id=str(depot.pk))
        self.assertEqual(sorted(r['product']['name'] for r in data['results']), ['Lata ficticia 4 L', 'Otro'])
        self.assertEqual(self._row(data, lata)['locations'][0]['available_quantity'], '10.00')
        self.assertEqual(self._get(product_ids='no-es-uuid')['count'], 0)
