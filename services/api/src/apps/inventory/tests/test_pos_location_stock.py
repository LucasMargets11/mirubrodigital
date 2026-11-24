"""
Bloque F — Caja ve la ubicación de venta y el físico de las demás ubicaciones.

Run with: python manage.py test apps.inventory.tests.test_pos_location_stock

HTTP real con sesión de operador por PIN (X-Employee-Token): catálogo POS,
snapshot offline y venta. Datos ficticios.
"""
import uuid
from decimal import Decimal
from unittest import mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from apps.business.models import CommercialSettings
from apps.inventory.models import ProductStock
from apps.inventory.services import (
    confirm_stock_transfer,
    create_stock_location,
    deactivate_stock_location,
    ensure_stock_record,
    get_primary_stock_location,
    rename_stock_location,
)
# Importado como módulo: no re-ejecutar sus clases dentro de esta suite.
from apps.sales.tests import test_pos_offline_bootstrap as pos

CATALOG = '/api/v1/pos/catalog/products/'
BOOTSTRAP = '/api/v1/pos/offline/bootstrap/'
SALES = '/api/v1/pos/sales/'


def _set(business, product, location, quantity, reserved='0'):
    stock = ensure_stock_record(business, product, location=location)
    stock.quantity = Decimal(quantity)
    stock.reserved_quantity = Decimal(reserved)
    stock.save(update_fields=['quantity', 'reserved_quantity', 'updated_at'])
    return stock


class PosLocationStockTests(TestCase):

    def _business(self):
        suffix = uuid.uuid4().hex[:6]
        business = pos._make_business(name=f'Caja F {suffix}', service='gestion')
        commercial = CommercialSettings.objects.for_business(business)
        commercial.allow_sell_without_stock = False
        commercial.block_sales_if_no_open_cash_session = False
        commercial.require_customer_for_sales = False
        commercial.save()
        local = rename_stock_location(
            business=business, location_id=get_primary_stock_location(business).pk, name='Local',
        )
        cashier = pos._make_employee(business, code=f'CAJA-{suffix}')
        return business, local, cashier

    def _counter(self):
        """Local 4 físicas / 1 reservada · Depósito 8 físicas · Depósito 2 sin fila."""
        business, local, cashier = self._business()
        depot = create_stock_location(business=business, name='Depósito')
        depot2 = create_stock_location(business=business, name='Depósito 2')
        lata = pos._make_product(business, name='Lata ficticia 4 L', price='1000.00')
        _set(business, lata, local, '4', reserved='1')
        _set(business, lata, depot, '8')
        return business, local, depot, depot2, lata, pos._employee_client(cashier, business)

    def _product(self, response, product):
        self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
        return next(p for p in response.data['results'] if p['id'] == str(product.pk))

    def test_counter_case_online_catalog(self):
        business, local, depot, depot2, lata, client = self._counter()
        row = self._product(client.get(CATALOG, {'search': 'lata'}), lata)
        # Reglas de venta sin cambios: lo vendible es de la ubicación de venta.
        self.assertEqual(row['stock_quantity'], '4.00')
        self.assertEqual(row['sellable_quantity'], '3.00')
        self.assertEqual(row['location_stock'], {
            'sale_location_name': 'Local',
            'others': [
                {'location_id': str(depot.pk), 'location_name': 'Depósito', 'physical_quantity': '8.00'},
                {'location_id': str(depot2.pk), 'location_name': 'Depósito 2', 'physical_quantity': '0.00'},
            ],
        })
        # Nada administrativo: sin costos, sin reservas ni disponibles ajenos.
        self.assertNotIn('cost', row)
        self.assertEqual(set(row['location_stock']['others'][0]), {'location_id', 'location_name', 'physical_quantity'})

        # Cobrar 4 con 3 vendibles: rechazo, nada vendido.
        response = client.post(SALES, {
            'items': [{'product_id': str(lata.pk), 'quantity': '4'}],
            'payments': [{'method': 'cash', 'amount': '4000.00'}],
            'client_order_id': str(uuid.uuid4()),
        }, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['error']['code'], 'OUT_OF_STOCK')
        self.assertIn('quedan 3 disponibles en Local', response.data['error']['message'])
        self.assertEqual(ProductStock.objects.get(product=lata, location=local).quantity, Decimal('4.00'))

        # Traslado de 2 del Depósito al Local (Gestión): 5 vendibles y 6 en Depósito.
        confirm_stock_transfer(
            business=business, origin_location=depot, destination_location=local,
            lines=[{'product_id': str(lata.pk), 'quantity': Decimal('2')}],
            idempotency_key=f'f-{uuid.uuid4().hex}',
        )
        row = self._product(client.get(CATALOG, {'search': 'lata'}), lata)
        self.assertEqual(row['sellable_quantity'], '5.00')
        self.assertEqual(row['location_stock']['others'][0]['physical_quantity'], '6.00')

    def test_in_stock_only_and_rename_use_business_names(self):
        business, local, depot, _depot2, lata, client = self._counter()
        solo_deposito = pos._make_product(business, name='Solo en depósito')
        _set(business, solo_deposito, depot, '5')
        rename_stock_location(business=business, location_id=local.pk, name='Mostrador')
        rename_stock_location(business=business, location_id=depot.pk, name='Galpón')
        data = client.get(CATALOG, {'in_stock_only': 'true'}).data
        names = [p['name'] for p in data['results']]
        # «Solo con stock» sigue mirando la ubicación de venta: lo del depósito no cuenta.
        self.assertIn('Lata ficticia 4 L', names)
        self.assertNotIn('Solo en depósito', names)
        row = next(p for p in data['results'] if p['name'] == 'Lata ficticia 4 L')
        self.assertEqual(row['location_stock']['sale_location_name'], 'Mostrador')
        others = {o['location_id']: o['location_name'] for o in row['location_stock']['others']}
        self.assertEqual(others[str(depot.pk)], 'Galpón')

    def test_single_location_keeps_compact_null_and_deactivated_are_hidden(self):
        business, local, cashier = self._business()
        lata = pos._make_product(business, name='Lata')
        _set(business, lata, local, '3')
        client = pos._employee_client(cashier, business)
        self.assertIsNone(self._product(client.get(CATALOG), lata)['location_stock'])
        # Un depósito desactivado no cuenta como otra ubicación.
        closed = create_stock_location(business=business, name='Viejo depósito')
        deactivate_stock_location(business=business, location_id=closed.pk)
        self.assertIsNone(self._product(client.get(CATALOG), lata)['location_stock'])

    def test_business_isolation_and_bounded_queries(self):
        business, local, depot, _depot2, lata, client = self._counter()
        other, other_local, other_cashier = self._business()
        create_stock_location(business=other, name='Depósito ajeno')
        other_lata = pos._make_product(other, name='Lata ajena')
        _set(other, other_lata, other_local, '99')
        data = client.get(CATALOG).data
        self.assertEqual([p['name'] for p in data['results']], ['Lata ficticia 4 L'])
        self.assertNotIn('Depósito ajeno', str(data))

        for index in range(6):
            product = pos._make_product(business, name=f'Producto {index}')
            _set(business, product, depot, str(index))
        client.get(CATALOG, {'limit': 2})  # precalienta
        with CaptureQueriesContext(connection) as few:
            client.get(CATALOG, {'limit': 2})
        with CaptureQueriesContext(connection) as many:
            client.get(CATALOG, {'limit': 7})
        self.assertEqual(len(few.captured_queries), len(many.captured_queries))

    def test_offline_snapshot_carries_the_breakdown(self):
        business, local, depot, _depot2, lata, client = self._counter()
        with mock.patch(pos._ENTITLEMENT_HELPER, return_value=True):
            response = client.get(BOOTSTRAP)
        self.assertEqual(response.status_code, 200, response.data)
        row = next(p for p in response.data['products'] if p['id'] == str(lata.pk))
        self.assertEqual(row['available_stock'], '3.00')
        self.assertEqual(row['location_stock']['sale_location_name'], 'Local')
        self.assertEqual(row['location_stock']['others'][0]['physical_quantity'], '8.00')

        single, single_local, cashier = self._business()
        product = pos._make_product(single, name='Lata')
        _set(single, product, single_local, '1')
        with mock.patch(pos._ENTITLEMENT_HELPER, return_value=True):
            response = pos._employee_client(cashier, single).get(BOOTSTRAP)
        row = next(p for p in response.data['products'] if p['id'] == str(product.pk))
        self.assertIn('location_stock', row)
        self.assertIsNone(row['location_stock'])
