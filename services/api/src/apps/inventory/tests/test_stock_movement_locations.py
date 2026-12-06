"""
Bloque D — ubicación en movimientos manuales y compras.

Run with: python manage.py test apps.inventory.tests.test_stock_movement_locations

Rutas HTTP reales (`/api/v1/inventory/movements/`, `replenishments/`, la
consulta de C `stock/by-location/`); la carrera entrada/desactivación corre en
PostgreSQL con conexiones separadas y solapamiento comprobado. Datos
ficticios.
"""
import uuid
from decimal import Decimal
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import TransactionTestCase, skipUnlessDBFeature
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import Membership, RolePermissionOverride
from apps.business.models import Business, CommercialSettings, Subscription
from apps.catalog.models import Product
from apps.inventory.models import ProductStock, StockLocation, StockMovement, StockReplenishment
from apps.inventory.services import (
    StockLocationError,
    confirm_stock_transfer,
    create_stock_location,
    create_stock_replenishment,
    deactivate_stock_location,
    ensure_stock_record,
    get_primary_stock_location,
    register_stock_movement,
    rename_stock_location,
)
# Importado como módulo: enlazar la clase de PR3.2 por nombre haría que el
# runner la vuelva a descubrir y ejecutar dentro de esta suite.
from apps.inventory.tests import test_stock_document_transitions as pr32
from apps.treasury.models import Account, Expense, Payment, Transaction

MOVEMENTS = '/api/v1/inventory/movements/'
REPLENISHMENTS = '/api/v1/inventory/replenishments/'
BY_LOCATION = '/api/v1/inventory/stock/by-location/'


def _business(name='Negocio ficticio'):
    business = Business.objects.create(name=f'{name} {uuid.uuid4().hex[:6]}')
    Subscription.objects.create(business=business, plan='starter', status='active')
    commercial = CommercialSettings.objects.for_business(business)
    commercial.block_sales_if_no_open_cash_session = False
    commercial.save()
    return business


def _set_stock(business, product, location, quantity, reserved='0'):
    stock = ensure_stock_record(business, product, location=location)
    stock.quantity = Decimal(quantity)
    stock.reserved_quantity = Decimal(reserved)
    stock.save(update_fields=['quantity', 'reserved_quantity', 'updated_at'])
    return stock


def _account(business):
    return Account.objects.create(
        business=business, name='Caja ficticia', type='cash', currency='ARS', opening_balance=Decimal('100000'),
    )


def _snapshot(business):
    """Conteos de todo lo que una operación rechazada no debe tocar."""
    return {
        'stocks': sorted(
            (str(s.product_id), str(s.location_id), s.quantity, s.reserved_quantity)
            for s in ProductStock.objects.filter(business=business)
        ),
        'movements': StockMovement.objects.filter(business=business).count(),
        'replenishments': sorted(
            (str(r.pk), r.status) for r in StockReplenishment.objects.filter(business=business)
        ),
        'transactions': sorted(
            (t.pk, t.status) for t in Transaction.objects.filter(business=business)
        ),
        'expenses': sorted((e.pk, e.status) for e in Expense.objects.filter(business=business)),
        'payments': sorted((p.pk, p.status) for p in Payment.objects.filter(business=business)),
        'locations': sorted(
            (str(l.pk), l.name, l.is_active) for l in StockLocation.objects.filter(business=business)
        ),
    }


class MovementLocationTestCase(APITestCase):

    def _as(self, business, role='owner'):
        suffix = uuid.uuid4().hex[:8]
        user = get_user_model().objects.create_user(
            username=f'mov-{role}-{suffix}', email=f'mov-{role}-{suffix}@example.com', password='pass1234',
        )
        Membership.objects.create(user=user, business=business, role=role)
        self.client.force_authenticate(user=user)
        self.client.cookies['bid'] = str(business.id)
        return user

    def _scenario(self):
        """Local (principal) 3 · Depósito 0 sin fila de saldo."""
        business = _business('Chascomús ficticio')
        local = rename_stock_location(
            business=business, location_id=get_primary_stock_location(business).pk, name='Local',
        )
        depot = create_stock_location(business=business, name='Depósito')
        lata = Product.objects.create(business=business, name='Lata ficticia 4 L', price=Decimal('100'))
        _set_stock(business, lata, local, '3')
        return SimpleNamespace(business=business, local=local, depot=depot, lata=lata, account=_account(business))

    def _movement(self, s, movement_type, quantity, location=None, **extra):
        payload = {'product_id': str(s.lata.pk), 'movement_type': movement_type, 'quantity': str(quantity), **extra}
        if location is not None:
            payload['location_id'] = str(location.pk) if hasattr(location, 'pk') else location
        return self.client.post(MOVEMENTS, payload, format='json')

    def _purchase(self, s, quantity, location=None, unit_cost='100', **extra):
        payload = {
            'supplier_name': 'Proveedor ficticio',
            'invoice_number': f'A-{uuid.uuid4().hex[:6]}',
            'account_id': s.account.pk,
            'items': [{'product_id': str(s.lata.pk), 'quantity': str(quantity), 'unit_cost': unit_cost}],
            **extra,
        }
        if location is not None:
            payload['location_id'] = str(location.pk) if hasattr(location, 'pk') else location
        return self.client.post(REPLENISHMENTS, payload, format='json')

    def _void(self, replenishment_id):
        return self.client.post(f'{REPLENISHMENTS}{replenishment_id}/void/', {'reason': 'Error de carga'}, format='json')

    def _inventory(self, s):
        """(Local, Depósito, total) leído por la consulta de C."""
        response = self.client.get(BY_LOCATION)
        self.assertEqual(response.status_code, 200, response.data)
        row = next(r for r in response.data['results'] if r['product']['id'] == str(s.lata.pk))
        by_name = {e['location_name']: e['physical_quantity'] for e in row['locations']}
        return by_name[s.local.name], by_name[s.depot.name], row['business_physical_quantity']

    def _physical(self, s, location):
        stock = ProductStock.objects.filter(product=s.lata, location=location).first()
        return stock.quantity if stock else None


class ChascomusEntryPurchaseVoidTests(MovementLocationTestCase):

    def test_manual_entry_then_purchase_then_void(self):
        s = self._scenario()
        self._as(s.business, 'owner')
        self.assertEqual(self._inventory(s), ('3.00', '0.00', '3.00'))

        # 1) Entrada manual de 10 en Depósito: un ingreso físico, ningún egreso.
        before = _snapshot(s.business)
        response = self._movement(s, 'IN', '10', s.depot, note='Remito ficticio')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['location_id'], str(s.depot.pk))
        self.assertEqual(response.data['location_name'], 'Depósito')
        self.assertEqual(self._inventory(s), ('3.00', '10.00', '13.00'))
        after = _snapshot(s.business)
        self.assertEqual(after['movements'], before['movements'] + 1)
        for key in ('transactions', 'expenses', 'payments', 'replenishments'):
            self.assertEqual(after[key], before[key], key)

        # 2) Compra distinta de 4 con destino Depósito: un IN de 4 + efectos financieros.
        response = self._purchase(s, '4', s.depot)
        self.assertEqual(response.status_code, 201, response.data)
        replenishment_id = response.data['id']
        self.assertEqual(
            response.data['destination_location'],
            {'id': str(s.depot.pk), 'name': 'Depósito', 'is_active': True, 'historical': False},
        )
        self.assertEqual([i['location_id'] for i in response.data['items']], [str(s.depot.pk)])
        self.assertEqual(self._inventory(s), ('3.00', '14.00', '17.00'))
        ins = StockMovement.objects.filter(replenishment_id=replenishment_id, movement_type='IN')
        self.assertEqual([(m.quantity, m.location_id) for m in ins], [(Decimal('4.00'), s.depot.pk)])
        tx = Transaction.objects.get(reference_type='stock_replenishment', reference_id=replenishment_id)
        self.assertEqual((tx.direction, tx.amount, tx.status), (Transaction.Direction.OUT, Decimal('400.0000'), Transaction.Status.POSTED))
        expense = Expense.objects.get(source_type='stock_replenishment', source_id=replenishment_id)
        self.assertEqual(expense.status, Expense.Status.PAID)
        self.assertEqual(Payment.objects.filter(expense=expense, status=Payment.Status.COMPLETED).count(), 1)

        # 3) Anular: revierte en Depósito y la parte financiera.
        response = self._void(replenishment_id)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['status'], 'voided')
        self.assertEqual(self._inventory(s), ('3.00', '10.00', '13.00'))
        reversal = StockMovement.objects.get(replenishment_id=replenishment_id, movement_type='OUT')
        self.assertEqual((reversal.quantity, reversal.location_id, reversal.reason), (Decimal('4.00'), s.depot.pk, 'replenishment_void'))
        tx.refresh_from_db()
        expense.refresh_from_db()
        self.assertEqual(tx.status, Transaction.Status.VOIDED)
        self.assertEqual(expense.status, Expense.Status.CANCELLED)
        self.assertFalse(Payment.objects.filter(expense=expense, status=Payment.Status.COMPLETED).exists())

        # Anulación repetida: igual que antes, sin nuevas reversas.
        movements = StockMovement.objects.filter(business=s.business).count()
        response = self._void(replenishment_id)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(StockMovement.objects.filter(business=s.business).count(), movements)
        self.assertEqual(self._inventory(s), ('3.00', '10.00', '13.00'))

        # Historial por ubicación con la ubicación efectiva.
        history = self.client.get(MOVEMENTS, {'location_id': str(s.depot.pk)})
        self.assertEqual(history.status_code, 200)
        self.assertEqual(
            sorted((m['movement_type'], m['quantity'], m['location_name']) for m in history.data),
            [('IN', '10.00', 'Depósito'), ('IN', '4.00', 'Depósito'), ('OUT', '4.00', 'Depósito')],
        )
        self.assertTrue(all(m['location_id'] == str(s.depot.pk) for m in history.data))

    def test_purchase_of_ten_in_depot_adds_stock_once(self):
        s = self._scenario()
        self._as(s.business, 'owner')
        response = self._purchase(s, '10', s.depot)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self._inventory(s), ('3.00', '10.00', '13.00'))
        self.assertEqual(StockMovement.objects.filter(business=s.business, movement_type='IN').count(), 1)
        self.assertEqual(Transaction.objects.filter(business=s.business, reference_type='stock_replenishment').count(), 1)
        self.assertEqual(Expense.objects.filter(business=s.business, source_type='stock_replenishment').count(), 1)


class MovementLocationRulesTests(MovementLocationTestCase):

    def test_omitted_location_keeps_primary_behavior(self):
        s = self._scenario()
        self._as(s.business, 'owner')
        response = self._movement(s, 'IN', '2')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['location_id'], str(s.local.pk))
        response = self._movement(s, 'OUT', '1', location=None, location_id=None)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self._physical(s, s.local), Decimal('4.00'))
        self.assertIsNone(self._physical(s, s.depot))

        response = self._purchase(s, '5')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['destination_location']['id'], str(s.local.pk))
        self.assertFalse(response.data['destination_location']['historical'])
        self.assertEqual(self._inventory(s), ('9.00', '0.00', '9.00'))

    def test_invalid_foreign_or_inactive_location_rejected_without_writes(self):
        s = self._scenario()
        other = _business('Otro')
        foreign = create_stock_location(business=other, name='Depósito')
        closed = create_stock_location(business=s.business, name='Depósito cerrado')
        deactivate_stock_location(business=s.business, location_id=closed.pk)
        self._as(s.business, 'owner')
        before = _snapshot(s.business)
        for bad in (str(uuid.uuid4()), str(foreign.pk), str(closed.pk), 'no-es-uuid'):
            for movement_type in ('IN', 'OUT', 'WASTE', 'ADJUST'):
                response = self._movement(s, movement_type, '1', bad)
                self.assertEqual(response.status_code, 400, (bad, movement_type, response.data))
                self.assertIn('location_id', response.data)
            response = self._purchase(s, '1', bad)
            self.assertEqual(response.status_code, 400, (bad, response.data))
            self.assertIn('location_id', response.data)
        self.assertEqual(_snapshot(s.business), before)
        self.assertFalse(ProductStock.objects.filter(location=closed).exists())
        self.assertFalse(ProductStock.objects.filter(location=foreign).exists())

    def test_each_type_applies_only_in_the_chosen_location_with_its_semantics(self):
        s = self._scenario()
        self._as(s.business, 'owner')
        self.assertEqual(self._movement(s, 'IN', '10', s.depot).status_code, 201)
        # Ajuste absoluto: fija el físico de Depósito en 7.
        response = self._movement(s, 'ADJUST', '7', s.depot, note='Conteo')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self._inventory(s), ('3.00', '7.00', '10.00'))
        # Decimales: merma 1,5 · salida 0,25 · entrada 0,75 · ajuste 6,40.
        self.assertEqual(self._movement(s, 'WASTE', '1.5', s.depot).status_code, 201)
        self.assertEqual(self._physical(s, s.depot), Decimal('5.50'))
        self.assertEqual(self._movement(s, 'OUT', '0.25', s.depot).status_code, 201)
        self.assertEqual(self._physical(s, s.depot), Decimal('5.25'))
        self.assertEqual(self._movement(s, 'IN', '0.75', s.depot).status_code, 201)
        self.assertEqual(self._physical(s, s.depot), Decimal('6.00'))
        self.assertEqual(self._movement(s, 'ADJUST', '6.4', s.depot).status_code, 201)
        self.assertEqual(self._inventory(s), ('3.00', '6.40', '9.40'))
        self.assertEqual(self._physical(s, s.local), Decimal('3.00'))
        # Política actual: una salida sin físico suficiente se rechaza, sin escrituras.
        before = _snapshot(s.business)
        response = self._movement(s, 'OUT', '7', s.depot)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(_snapshot(s.business), before)
        self.assertTrue(
            all(m.location_id == s.depot.pk for m in StockMovement.objects.filter(business=s.business))
        )

    def test_receive_only_operator(self):
        s = self._scenario()
        RolePermissionOverride.objects.create(
            business=s.business, role='staff', service='gestion', permission='receive_stock', enabled=True,
        )
        self._as(s.business, 'staff')
        response = self._movement(s, 'IN', '10', s.depot)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self._physical(s, s.depot), Decimal('10.00'))
        for movement_type in ('OUT', 'WASTE', 'ADJUST'):
            response = self._movement(s, movement_type, '1', s.depot)
            self.assertEqual(response.status_code, 403, (movement_type, response.data))
            self.assertEqual(response.data['required_permission'], 'manage_stock')
        self.assertEqual(self._purchase(s, '1', s.depot).status_code, 403)
        self.assertEqual(self._physical(s, s.depot), Decimal('10.00'))
        self.assertFalse(StockReplenishment.objects.filter(business=s.business).exists())


class PurchaseVoidLocationTests(MovementLocationTestCase):

    def test_void_reverts_in_original_location_after_rename(self):
        s = self._scenario()
        self._as(s.business, 'owner')
        response = self._purchase(s, '4', s.depot)
        self.assertEqual(response.status_code, 201, response.data)
        rename_stock_location(business=s.business, location_id=s.depot.pk, name='Depósito Norte')
        response = self._void(response.data['id'])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self._physical(s, s.depot), Decimal('0.00'))
        self.assertEqual(self._physical(s, s.local), Decimal('3.00'))

    def test_historical_purchase_without_location_reverts_in_primary(self):
        s = self._scenario()
        replenishment = create_stock_replenishment(
            business=s.business, supplier_name='Proveedor viejo', account=s.account,
            items=[{'product_id': str(s.lata.pk), 'quantity': Decimal('2.5'), 'unit_cost': Decimal('10')}],
        )
        # Dato previo a PR3: el IN no registró ubicación.
        StockMovement.objects.filter(replenishment=replenishment).update(location=None)
        self.assertEqual(self._physical(s, s.local), Decimal('5.50'))
        _set_stock(s.business, s.lata, s.depot, '8')
        self._as(s.business, 'owner')

        detail = self.client.get(f'{REPLENISHMENTS}{replenishment.pk}/')
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(
            detail.data['destination_location'],
            {'id': str(s.local.pk), 'name': 'Local', 'is_active': True, 'historical': True},
        )
        self.assertEqual(detail.data['items'][0]['location_id'], None)

        response = self._void(replenishment.pk)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self._inventory(s), ('3.00', '8.00', '11.00'))
        reversal = StockMovement.objects.get(replenishment=replenishment, movement_type='OUT')
        self.assertEqual(reversal.location_id, s.local.pk)

    def test_purchase_created_before_d_on_primary_keeps_recorded_location(self):
        s = self._scenario()
        # Compra anterior a D (después de PR3): sin destino explícito, el IN registró la principal.
        replenishment = create_stock_replenishment(
            business=s.business, supplier_name='Proveedor', account=s.account,
            items=[{'product_id': str(s.lata.pk), 'quantity': Decimal('1'), 'unit_cost': Decimal('10')}],
        )
        self.assertEqual(StockMovement.objects.get(replenishment=replenishment).location_id, s.local.pk)
        self._as(s.business, 'owner')
        self.assertFalse(self.client.get(f'{REPLENISHMENTS}{replenishment.pk}/').data['destination_location']['historical'])
        self.assertEqual(self._void(replenishment.pk).status_code, 200)
        self.assertEqual(self._physical(s, s.local), Decimal('3.00'))

    def test_void_that_cannot_revert_leaves_everything_consistent(self):
        s = self._scenario()
        self._as(s.business, 'owner')
        response = self._purchase(s, '4', s.depot)
        self.assertEqual(response.status_code, 201, response.data)
        replenishment_id = response.data['id']
        # Las 4 latas pasan al Local y el depósito vacío se desactiva.
        confirm_stock_transfer(
            business=s.business, origin_location=s.depot, destination_location=s.local,
            lines=[{'product_id': str(s.lata.pk), 'quantity': Decimal('4')}],
            idempotency_key=f'd-{uuid.uuid4().hex}',
        )
        deactivate_stock_location(business=s.business, location_id=s.depot.pk)
        before = _snapshot(s.business)

        response = self._void(replenishment_id)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('Depósito', response.data['detail'])
        self.assertEqual(_snapshot(s.business), before)
        self.assertEqual(StockReplenishment.objects.get(pk=replenishment_id).status, 'posted')


class EntryVersusDeactivationRaceTests(TransactionTestCase):
    """Entrada manual en un depósito vacío (sin fila de saldo) y su desactivación en paralelo."""

    _race = pr32.StockDocumentTransitionRaceTests._race

    def _fixture_teardown(self):
        # Mismo workaround que PR2/PR3/B: cada prueba usa su propio negocio.
        pass

    def _scenario(self):
        business = _business('Carrera D')
        local = get_primary_stock_location(business)
        depot = StockLocation.objects.create(business=business, name='Depósito')
        lata = Product.objects.create(business=business, name='Lata ficticia')
        _set_stock(business, lata, local, '3')
        self.assertFalse(ProductStock.objects.filter(location=depot).exists())
        return SimpleNamespace(business=business, local=local, depot=depot, lata=lata)

    def _entry(self, s):
        def run():
            try:
                with transaction.atomic():
                    register_stock_movement(
                        business=Business.objects.get(pk=s.business.pk),
                        product=Product.objects.get(pk=s.lata.pk),
                        movement_type=StockMovement.MovementType.IN,
                        quantity=Decimal('10'),
                        location=StockLocation.objects.get(pk=s.depot.pk),
                    )
                return 'entered'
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
    def test_deactivation_first_rejects_entry_and_depot_stays_empty(self):
        s = self._scenario()
        run = self._race(self._deactivate(s), self._entry(s), pause_on=StockLocation)
        self.assertEqual(run.results, {'first': 'deactivated', 'second': 'rejected:La ubicación está inactiva.'}, run)
        s.depot.refresh_from_db()
        self.assertFalse(s.depot.is_active)
        self.assertFalse(ProductStock.objects.filter(location=s.depot).exists())
        self.assertFalse(StockMovement.objects.filter(location=s.depot).exists())

    @skipUnlessDBFeature('has_select_for_update')
    def test_entry_first_makes_the_deactivation_fail(self):
        s = self._scenario()
        run = self._race(self._entry(s), self._deactivate(s), pause_on=StockMovement)
        self.assertEqual(run.results, {'first': 'entered', 'second': 'rejected:LOCATION_HAS_STOCK'}, run)
        s.depot.refresh_from_db()
        self.assertTrue(s.depot.is_active)
        self.assertEqual(ProductStock.objects.get(location=s.depot).quantity, Decimal('10'))


class MovementHistoryContractTests(MovementLocationTestCase):
    """Bloque E: costos de compra en el historial solo con `view_purchases`."""

    def _rodrigo(self, s):
        # Operador de recepción: stock y entradas, sin compras.
        RolePermissionOverride.objects.create(
            business=s.business, role='staff', service='gestion', permission='receive_stock', enabled=True,
        )
        RolePermissionOverride.objects.create(
            business=s.business, role='staff', service='gestion', permission='view_purchases', enabled=False,
        )
        return self._as(s.business, 'staff')

    def test_stock_only_role_does_not_see_purchase_costs(self):
        s = self._scenario()
        create_stock_replenishment(
            business=s.business, supplier_name='Proveedor', account=s.account, location=s.depot,
            items=[{'product_id': str(s.lata.pk), 'quantity': Decimal('4'), 'unit_cost': Decimal('123.45')}],
        )
        self._rodrigo(s)
        for url in (MOVEMENTS, f'{MOVEMENTS}recent/'):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertTrue(response.data)
            for row in response.data:
                self.assertNotIn('unit_cost', row)
                self.assertNotIn('replenishment_id', row)
                self.assertEqual(row['location_name'], 'Depósito')
        movement = StockMovement.objects.get(business=s.business)
        detail = self.client.get(f'{MOVEMENTS}{movement.pk}/')
        self.assertNotIn('unit_cost', detail.data)
        # La entrada que registra el usuario de depósito tampoco devuelve costos.
        response = self._movement(s, 'IN', '10', s.depot)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertNotIn('unit_cost', response.data)
        self.assertEqual(self.client.get(REPLENISHMENTS).status_code, 403)
        # Y la consulta de Inventario funciona con permiso de stock.
        self.assertEqual(self._inventory(s), ('3.00', '14.00', '17.00'))

    def test_purchase_viewer_keeps_cost_fields(self):
        s = self._scenario()
        create_stock_replenishment(
            business=s.business, supplier_name='Proveedor', account=s.account, location=s.depot,
            items=[{'product_id': str(s.lata.pk), 'quantity': Decimal('4'), 'unit_cost': Decimal('123.45')}],
        )
        user = self._as(s.business, 'owner')
        user.first_name, user.last_name = 'Ana', 'Responsable'
        user.save(update_fields=['first_name', 'last_name'])
        row = self.client.get(MOVEMENTS).data[0]
        self.assertEqual(row['unit_cost'], '123.4500')
        self.assertIsNotNone(row['replenishment_id'])
        response = self._movement(s, 'IN', '1', s.depot)
        self.assertEqual(response.data['created_by_name'], 'Ana Responsable')


class AdjustToZeroTests(MovementLocationTestCase):

    def test_adjust_zero_is_an_absolute_count_even_with_pending_reservation(self):
        s = self._scenario()
        _set_stock(s.business, s.lata, s.depot, '5', reserved='1')
        self._as(s.business, 'owner')
        response = self._movement(s, 'ADJUST', '0', s.depot, note='Conteo: no queda ninguna')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['quantity'], '0.00')
        stock = ProductStock.objects.get(product=s.lata, location=s.depot)
        self.assertEqual((stock.quantity, stock.reserved_quantity), (Decimal('0.00'), Decimal('1.00')))
        row = next(r for r in self.client.get(BY_LOCATION).data['results'] if r['product']['id'] == str(s.lata.pk))
        depot = next(e for e in row['locations'] if e['location_name'] == 'Depósito')
        self.assertEqual((depot['available_quantity'], depot['sellable_quantity']), ('-1.00', '0.00'))
        self.assertEqual(self._physical(s, s.local), Decimal('3.00'))

    def test_zero_or_negative_still_rejected_for_other_types(self):
        s = self._scenario()
        self._as(s.business, 'owner')
        before = _snapshot(s.business)
        for movement_type in ('IN', 'OUT', 'WASTE'):
            response = self._movement(s, movement_type, '0', s.depot)
            self.assertEqual(response.status_code, 400, (movement_type, response.data))
        for movement_type in ('IN', 'OUT', 'WASTE', 'ADJUST'):
            self.assertEqual(self._movement(s, movement_type, '-1', s.depot).status_code, 400, movement_type)
        self.assertEqual(_snapshot(s.business), before)
