"""
Bloque B — API de ubicaciones y permisos operativos de stock.

Run with: python manage.py test apps.inventory.tests.test_stock_locations_api

Rutas HTTP reales (`/api/v1/inventory/...`) con permisos efectivos de rol +
RolePermissionOverride; la carrera traslado/desactivación corre en
PostgreSQL con conexiones separadas y solapamiento comprobado. Datos
ficticios.
"""
import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import Membership, RolePermissionOverride
from apps.accounts.rbac import permissions_for_service
from apps.business.models import Business, Subscription
from apps.catalog.models import Product
from apps.inventory.models import ProductStock, StockLocation, StockMovement, StockTransfer
from apps.inventory.services import (
    StockLocationError,
    confirm_stock_transfer,
    deactivate_stock_location,
    ensure_stock_record,
    get_primary_stock_location,
)
# Importado como módulo: enlazar la clase de PR3.2 por nombre haría que el
# runner la vuelva a descubrir y ejecutar dentro de esta suite.
from apps.inventory.tests import test_stock_document_transitions as pr32

LOCATIONS = '/api/v1/inventory/locations/'
MOVEMENTS = '/api/v1/inventory/movements/'
TRANSFERS = '/api/v1/inventory/transfers/'


def _business(name='Negocio ficticio'):
    business = Business.objects.create(name=f'{name} {uuid.uuid4().hex[:6]}')
    Subscription.objects.create(business=business, plan='starter', status='active')
    return business


def _set_stock(business, product, location, quantity, reserved='0'):
    stock = ensure_stock_record(business, product, location=location)
    stock.quantity = Decimal(quantity)
    stock.reserved_quantity = Decimal(reserved)
    stock.save(update_fields=['quantity', 'reserved_quantity', 'updated_at'])
    return stock


def _override(business, role, permission, enabled):
    RolePermissionOverride.objects.create(
        business=business, role=role, service='gestion', permission=permission, enabled=enabled,
    )


class LocationApiTestCase(APITestCase):

    def _as(self, business, role='manager'):
        suffix = uuid.uuid4().hex[:8]
        user = get_user_model().objects.create_user(
            username=f'loc-{role}-{suffix}', email=f'loc-{role}-{suffix}@example.com', password='pass1234',
        )
        Membership.objects.create(user=user, business=business, role=role)
        self.client.force_authenticate(user=user)
        self.client.cookies['bid'] = str(business.id)
        return user

    def _location(self, business, name):
        return StockLocation.objects.get(business=business, name=name)


class StockLocationAdministrationTests(LocationApiTestCase):

    def test_first_depot_from_a_business_that_only_uses_the_primary(self):
        business = _business()
        local = get_primary_stock_location(business)
        lata = Product.objects.create(business=business, name='Lata ficticia')
        _set_stock(business, lata, local, '3')
        self._as(business, 'manager')

        response = self.client.post(LOCATIONS, {'name': '  Depósito  '}, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data['name'], 'Depósito')
        self.assertFalse(response.data['is_primary'])
        self.assertTrue(response.data['is_active'])

        depot = StockLocation.objects.get(pk=response.data['id'])
        # Crear el depósito no genera saldos vacíos ni cambia la principal.
        self.assertFalse(ProductStock.objects.filter(location=depot).exists())
        self.assertEqual(get_primary_stock_location(business).pk, local.pk)
        self.assertEqual(ProductStock.objects.get(product=lata, location=local).quantity, Decimal('3'))

        listing = self.client.get(LOCATIONS)
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(
            [(row['name'], row['is_primary'], row['is_active']) for row in listing.data],
            [(local.name, True, True), ('Depósito', False, True)],
        )

    def test_new_business_read_does_not_write_and_first_create_materializes_primary(self):
        business = _business()
        self._as(business, 'owner')
        self.assertFalse(StockLocation.objects.filter(business=business).exists())

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(LOCATIONS)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])
        writes = [q['sql'] for q in queries.captured_queries
                  if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))
                  and 'inventory_' in q['sql']]
        self.assertEqual(writes, [])
        self.assertFalse(StockLocation.objects.filter(business=business).exists())

        response = self.client.post(LOCATIONS, {'name': 'Depósito'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        rows = list(StockLocation.objects.filter(business=business).values_list('name', 'is_primary', 'is_active'))
        self.assertCountEqual(rows, [('Local principal', True, True), ('Depósito', False, True)])

    def test_two_businesses_can_use_the_same_name_and_are_isolated(self):
        first, second = _business('Uno'), _business('Dos')
        self._as(first, 'owner')
        self.assertEqual(self.client.post(LOCATIONS, {'name': 'Depósito'}, format='json').status_code, 201)
        foreign_id = None
        self._as(second, 'owner')
        response = self.client.post(LOCATIONS, {'name': 'Depósito'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        foreign_id = response.data['id']

        self._as(first, 'owner')
        names = [row['name'] for row in self.client.get(LOCATIONS).data]
        self.assertEqual(names.count('Depósito'), 1)
        self.assertNotIn(foreign_id, [row['id'] for row in self.client.get(LOCATIONS).data])
        self.assertEqual(self.client.get(f'{LOCATIONS}{foreign_id}/').status_code, 404)
        self.assertEqual(self.client.patch(f'{LOCATIONS}{foreign_id}/', {'name': 'X'}, format='json').status_code, 404)
        self.assertEqual(self.client.post(f'{LOCATIONS}{foreign_id}/deactivate/').status_code, 404)
        self.assertTrue(StockLocation.objects.get(pk=foreign_id).is_active)
        self.assertEqual(StockLocation.objects.get(pk=foreign_id).name, 'Depósito')

    def test_rename_validation_and_duplicates(self):
        business = _business()
        local = get_primary_stock_location(business)
        self._as(business, 'manager')
        depot_id = self.client.post(LOCATIONS, {'name': 'Depósito'}, format='json').data['id']

        response = self.client.patch(f'{LOCATIONS}{depot_id}/', {'name': 'Depósito Norte'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['name'], 'Depósito Norte')

        for payload, code in (
            ({'name': local.name}, 'DUPLICATE_NAME'),
            ({'name': '   '}, 'NAME_REQUIRED'),
            ({'name': 'x' * 121}, 'NAME_TOO_LONG'),
        ):
            with self.subTest(payload=payload):
                response = self.client.patch(f'{LOCATIONS}{depot_id}/', payload, format='json')
                self.assertEqual(response.status_code, 400, response.data)
                self.assertEqual(response.data['error']['code'], code)
        response = self.client.post(LOCATIONS, {'name': 'Depósito Norte'}, format='json')
        self.assertEqual(response.data['error']['code'], 'DUPLICATE_NAME')
        response = self.client.post(LOCATIONS, {'name': ''}, format='json')
        self.assertEqual(response.data['error']['code'], 'NAME_REQUIRED')

        # Campos de estado no se aceptan por esta vía.
        response = self.client.patch(f'{LOCATIONS}{depot_id}/', {'name': 'Otro', 'is_primary': True}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('is_primary', response.data)
        self.assertFalse(StockLocation.objects.get(pk=depot_id).is_primary)

        # Renombrar la principal no cambia de dónde descuenta el POS.
        response = self.client.patch(f'{LOCATIONS}{local.pk}/', {'name': 'Local'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['is_primary'])
        self.assertEqual(get_primary_stock_location(business).pk, local.pk)
        self.assertEqual(StockLocation.objects.filter(business=business, is_primary=True).count(), 1)

    def test_primary_cannot_be_deactivated(self):
        business = _business()
        local = get_primary_stock_location(business)
        self._as(business, 'owner')
        response = self.client.post(f'{LOCATIONS}{local.pk}/deactivate/')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['error']['code'], 'PRIMARY_LOCATION')
        local.refresh_from_db()
        self.assertTrue(local.is_active)

    def test_deactivation_requires_every_stock_row_at_zero(self):
        business = _business()
        get_primary_stock_location(business)
        depot = StockLocation.objects.create(business=business, name='Depósito')
        a = Product.objects.create(business=business, name='A ficticio')
        b = Product.objects.create(business=business, name='B ficticio')
        self._as(business, 'manager')
        url = f'{LOCATIONS}{depot.pk}/deactivate/'

        # +2 y −2 suman cero, pero cada saldo cuenta por separado.
        _set_stock(business, a, depot, '2')
        _set_stock(business, b, depot, '-2')
        response = self.client.post(url)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['error']['code'], 'LOCATION_HAS_STOCK')
        self.assertEqual(response.data['error']['pending_count'], 2)

        # Físico en cero pero reserva pendiente.
        _set_stock(business, a, depot, '0', reserved='1')
        _set_stock(business, b, depot, '0')
        response = self.client.post(url)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['error']['pending'][0]['reserved_quantity'], '1.00')
        depot.refresh_from_db()
        self.assertTrue(depot.is_active)

        _set_stock(business, a, depot, '0')
        response = self.client.post(url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data['is_active'])
        self.assertEqual(self.client.post(url).status_code, 200)  # idempotente
        self.assertEqual(ProductStock.objects.filter(location=depot).count(), 2)  # filas conservadas

    def test_history_remains_available_after_deactivation(self):
        business = _business()
        local = get_primary_stock_location(business)
        lata = Product.objects.create(business=business, name='Lata ficticia')
        self._as(business, 'manager')
        depot_id = self.client.post(LOCATIONS, {'name': 'Depósito'}, format='json').data['id']
        _set_stock(business, lata, StockLocation.objects.get(pk=depot_id), '10')

        response = self.client.post(TRANSFERS, {
            'origin_location_id': depot_id, 'destination_location_id': str(local.pk),
            'idempotency_key': f'k-{uuid.uuid4().hex}', 'lines': [{'product_id': str(lata.pk), 'quantity': '10'}],
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        transfer_id = response.data['id']
        self.assertEqual(self.client.post(f'{LOCATIONS}{depot_id}/deactivate/').status_code, 200)

        detail = self.client.get(f'{LOCATIONS}{depot_id}/')
        self.assertEqual(detail.status_code, 200)
        self.assertFalse(detail.data['is_active'])
        inactive = self.client.get(LOCATIONS, {'is_active': 'false'})
        self.assertEqual([row['id'] for row in inactive.data], [depot_id])
        history = self.client.get(TRANSFERS, {'location_id': depot_id})
        self.assertEqual(history.status_code, 200)
        self.assertEqual([row['id'] for row in history.data], [transfer_id])
        self.assertEqual(history.data[0]['origin_location_name'], 'Depósito')
        self.assertEqual(StockMovement.objects.filter(location_id=depot_id).count(), 1)

        # Fuera de operaciones nuevas.
        response = self.client.post(TRANSFERS, {
            'origin_location_id': str(local.pk), 'destination_location_id': depot_id,
            'idempotency_key': f'k-{uuid.uuid4().hex}', 'lines': [{'product_id': str(lata.pk), 'quantity': '1'}],
        }, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(ProductStock.objects.get(product=lata, location=local).quantity, Decimal('10'))


class StockOperationPermissionTests(LocationApiTestCase):
    """Un negocio por actor: el plan ficticio limita los asientos."""

    def _setup(self, role, overrides=()):
        business = _business()
        local = get_primary_stock_location(business)
        depot = StockLocation.objects.create(business=business, name='Depósito')
        lata = Product.objects.create(business=business, name='Lata ficticia')
        _set_stock(business, lata, local, '5')
        _set_stock(business, lata, depot, '5')
        for permission, enabled in overrides:
            _override(business, role, permission, enabled)
        self._as(business, role)
        return SimpleNamespace(business=business, local=local, depot=depot, lata=lata)

    def _movement(self, s, movement_type, quantity='1'):
        return self.client.post(MOVEMENTS, {
            'product_id': str(s.lata.pk), 'movement_type': movement_type, 'quantity': quantity, 'note': 'ficticio',
        }, format='json')

    def _transfer(self, s):
        return self.client.post(TRANSFERS, {
            'origin_location_id': str(s.depot.pk), 'destination_location_id': str(s.local.pk),
            'idempotency_key': f'k-{uuid.uuid4().hex}', 'lines': [{'product_id': str(s.lata.pk), 'quantity': '1'}],
        }, format='json')

    def _new_location(self):
        return self.client.post(LOCATIONS, {'name': f'Depósito {uuid.uuid4().hex[:4]}'}, format='json')

    def _outcomes(self, s):
        return {
            'IN': self._movement(s, 'IN').status_code,
            'OUT': self._movement(s, 'OUT').status_code,
            'ADJUST': self._movement(s, 'ADJUST', '4').status_code,
            'WASTE': self._movement(s, 'WASTE').status_code,
            'transfer': self._transfer(s).status_code,
            'create_location': self._new_location().status_code,
            'read_locations': self.client.get(LOCATIONS).status_code,
            'read_transfers': self.client.get(TRANSFERS).status_code,
        }

    def test_read_only_operator(self):
        s = self._setup('viewer')
        self.assertEqual(self._outcomes(s), {
            'IN': 403, 'OUT': 403, 'ADJUST': 403, 'WASTE': 403, 'transfer': 403,
            'create_location': 403, 'read_locations': 200, 'read_transfers': 200,
        })

    def test_receive_only_operator(self):
        s = self._setup('staff', overrides=[('receive_stock', True)])
        self.assertEqual(self._outcomes(s), {
            'IN': 201, 'OUT': 403, 'ADJUST': 403, 'WASTE': 403, 'transfer': 403,
            'create_location': 403, 'read_locations': 200, 'read_transfers': 200,
        })
        self.assertEqual(ProductStock.objects.get(product=s.lata, location=s.local).quantity, Decimal('6'))
        self._assert_no_side_permissions(s)

    def test_transfer_only_operator(self):
        s = self._setup('staff', overrides=[('transfer_stock', True)])
        self.assertEqual(self._outcomes(s), {
            'IN': 403, 'OUT': 403, 'ADJUST': 403, 'WASTE': 403, 'transfer': 201,
            'create_location': 403, 'read_locations': 200, 'read_transfers': 200,
        })
        self._assert_no_side_permissions(s)

    def _assert_no_side_permissions(self, s):
        # Recibir o trasladar no habilitan importación, catálogo, compras ni tesorería.
        self.assertEqual(self.client.post('/api/v1/inventory/imports/', {}).status_code, 403)
        self.assertEqual(self.client.post('/api/v1/inventory/replenishments/', {}, format='json').status_code, 403)
        self.assertEqual(
            self.client.post('/api/v1/catalog/products/', {'name': 'Nuevo', 'price': '1'}, format='json').status_code,
            403,
        )
        self.assertEqual(self.client.get('/api/v1/treasury/accounts/').status_code, 403)
        perms = permissions_for_service('gestion', 'staff', s.business)
        for permission in ('manage_stock', 'manage_products', 'manage_purchases', 'view_finance',
                           'manage_finance', 'manage_stock_locations'):
            self.assertFalse(perms[permission], permission)

    # -- transición: acceso previo y denegaciones explícitas --------------- #

    def test_manager_defaults_keep_full_stock_operation(self):
        s = self._setup('manager')
        self.assertEqual(self._outcomes(s), {
            'IN': 201, 'OUT': 201, 'ADJUST': 201, 'WASTE': 201, 'transfer': 201,
            'create_location': 201, 'read_locations': 200, 'read_transfers': 200,
        })

    def test_manager_whose_business_denied_manage_stock_gains_nothing(self):
        s = self._setup('manager', overrides=[('manage_stock', False)])
        self.assertEqual(self._outcomes(s), {
            'IN': 403, 'OUT': 403, 'ADJUST': 403, 'WASTE': 403, 'transfer': 403,
            'create_location': 403, 'read_locations': 200, 'read_transfers': 200,
        })

    def test_explicit_new_permission_wins_over_inherited_denial(self):
        s = self._setup('manager', overrides=[('manage_stock', False), ('transfer_stock', True)])
        outcomes = self._outcomes(s)
        self.assertEqual((outcomes['transfer'], outcomes['IN'], outcomes['ADJUST']), (201, 403, 403))

    def test_staff_with_manage_stock_override_keeps_previous_access(self):
        # Antes de B, manage_stock habilitaba entradas, salidas, ajustes y traslados.
        s = self._setup('staff', overrides=[('manage_stock', True)])
        self.assertEqual(self._outcomes(s), {
            'IN': 201, 'OUT': 201, 'ADJUST': 201, 'WASTE': 201, 'transfer': 201,
            # Administrar ubicaciones es nuevo: no se hereda de un override.
            'create_location': 403, 'read_locations': 200, 'read_transfers': 200,
        })

    def test_explicit_denials_of_new_permissions_are_respected(self):
        s = self._setup('manager', overrides=[('manage_stock_locations', False), ('receive_stock', False)])
        outcomes = self._outcomes(s)
        self.assertEqual(
            (outcomes['create_location'], outcomes['IN'], outcomes['OUT'], outcomes['transfer']),
            (403, 403, 201, 201),
        )

    def test_effective_permission_matrix_without_overrides(self):
        business = _business()
        expected = {
            'owner': (True, True, True), 'admin': (True, True, True), 'manager': (True, True, True),
            'cashier': (False, False, False), 'staff': (False, False, False), 'viewer': (False, False, False),
        }
        for role, values in expected.items():
            perms = permissions_for_service('gestion', role, business)
            with self.subTest(role=role):
                self.assertEqual(
                    (perms['receive_stock'], perms['transfer_stock'], perms['manage_stock_locations']), values,
                )


@skipUnless(connection.vendor == 'postgresql', 'Requiere PostgreSQL: pg_blocking_pids y FOR SHARE.')
class TransferVersusDeactivationRaceTests(TransactionTestCase):
    """Traslado al depósito y desactivación del depósito en paralelo.

    El destino todavía no tiene fila de saldo: el traslado la crearía. Se
    prueban los dos órdenes con el arnés de PR3.2 (pausa con la transacción
    abierta + pg_blocking_pids).
    """

    _race = pr32.StockDocumentTransitionRaceTests._race

    def _fixture_teardown(self):
        # Mismo workaround que PR2/PR3: cada prueba usa su propio negocio.
        pass

    def _scenario(self):
        business = _business('Carrera')
        local = get_primary_stock_location(business)
        depot = StockLocation.objects.create(business=business, name='Depósito')
        lata = Product.objects.create(business=business, name='Lata ficticia')
        _set_stock(business, lata, local, '5')
        self.assertFalse(ProductStock.objects.filter(location=depot).exists())
        return SimpleNamespace(business=business, local=local, depot=depot, lata=lata)

    def _transfer(self, s):
        def run():
            try:
                confirm_stock_transfer(
                    business=Business.objects.get(pk=s.business.pk),
                    origin_location=StockLocation.objects.get(pk=s.local.pk),
                    destination_location=StockLocation.objects.get(pk=s.depot.pk),
                    lines=[{'product_id': str(s.lata.pk), 'quantity': Decimal('2')}],
                    idempotency_key=f'race-{uuid.uuid4().hex}',
                )
                return 'transferred'
            except Exception as exc:  # noqa: BLE001
                return f'rejected:{exc.messages[0] if hasattr(exc, "messages") else exc}'
            finally:
                connection.close()
        return run

    def _deactivate(self, s):
        def run():
            try:
                deactivate_stock_location(business=Business.objects.get(pk=s.business.pk), location_id=s.depot.pk)
                return 'deactivated'
            except StockLocationError as exc:
                return f'rejected:{exc.error_code}'
            finally:
                connection.close()
        return run

    @skipUnlessDBFeature('has_select_for_update')
    def test_deactivation_first_blocks_the_transfer(self):
        s = self._scenario()
        # La desactivación se detiene al guardar la ubicación (FOR UPDATE tomado).
        run = self._race(self._deactivate(s), self._transfer(s), pause_on=StockLocation)
        self.assertEqual(
            run.results,
            {'first': 'deactivated', 'second': 'rejected:Las ubicaciones del traslado deben estar activas.'},
            run,
        )
        s.depot.refresh_from_db()
        self.assertFalse(s.depot.is_active)
        self.assertFalse(ProductStock.objects.filter(location=s.depot).exists())
        self.assertFalse(StockTransfer.objects.filter(business=s.business).exists())
        self.assertEqual(ProductStock.objects.get(location=s.local).quantity, Decimal('5'))

    @skipUnlessDBFeature('has_select_for_update')
    def test_transfer_first_makes_the_deactivation_fail(self):
        s = self._scenario()
        # El traslado se detiene con sus salidas escritas (ubicaciones y saldos bloqueados).
        run = self._race(self._transfer(s), self._deactivate(s), pause_on=StockMovement)
        self.assertEqual(run.results, {'first': 'transferred', 'second': 'rejected:LOCATION_HAS_STOCK'}, run)
        s.depot.refresh_from_db()
        self.assertTrue(s.depot.is_active)
        self.assertEqual(ProductStock.objects.get(location=s.depot).quantity, Decimal('2'))
        self.assertEqual(ProductStock.objects.get(location=s.local).quantity, Decimal('3'))
