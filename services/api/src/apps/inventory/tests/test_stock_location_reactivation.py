"""
Bloque RL — reactivación de ubicaciones y recuperación del circuito de compras.

Run with: python manage.py test apps.inventory.tests.test_stock_location_reactivation

Rutas HTTP reales (`/api/v1/inventory/locations/{id}/reactivate/`,
`replenishments/`, `transfers/`, `stock/by-location/`). La carrera
reactivación/desactivación corre en PostgreSQL con conexiones separadas y
solapamiento comprobado. Datos ficticios.
"""
import uuid
from decimal import Decimal
from types import SimpleNamespace

from django.db import connection
from django.test import TransactionTestCase, skipUnlessDBFeature

from apps.accounts.models import RolePermissionOverride
from apps.business.models import Business
from apps.catalog.models import Product
from apps.inventory.models import ProductStock, StockLocation, StockMovement, StockReplenishment, StockTransfer
from apps.inventory.services import (
    create_stock_location,
    deactivate_stock_location,
    get_primary_stock_location,
    reactivate_stock_location,
)
# Importados como módulos: enlazar las clases por nombre haría que el runner
# las vuelva a descubrir y ejecutar dentro de esta suite.
from apps.inventory.tests import test_stock_document_transitions as pr32
from apps.inventory.tests import test_stock_movement_locations as blockd
from apps.treasury.models import Expense, Payment, Transaction

LOCATIONS = '/api/v1/inventory/locations/'
TRANSFERS = '/api/v1/inventory/transfers/'


def _reactivate_url(location_id):
    return f'{LOCATIONS}{location_id}/reactivate/'


def _deactivate_url(location_id):
    return f'{LOCATIONS}{location_id}/deactivate/'


class ReactivationTestCase(blockd.MovementLocationTestCase):

    def _transfer(self, s, origin, destination, quantity):
        return self.client.post(TRANSFERS, {
            'origin_location_id': str(origin.pk), 'destination_location_id': str(destination.pk),
            'idempotency_key': f'rl-{uuid.uuid4().hex}',
            'lines': [{'product_id': str(s.lata.pk), 'quantity': str(quantity)}],
        }, format='json')

    def _depot_purchase_moved_out_and_deactivated(self, s, quantity='4'):
        """Compra en Depósito → traslado de sus existencias al Local → Depósito desactivado."""
        response = self._purchase(s, quantity, s.depot)
        self.assertEqual(response.status_code, 201, response.data)
        replenishment_id = response.data['id']
        response = self._transfer(s, s.depot, s.local, quantity)
        self.assertEqual(response.status_code, 201, response.data)
        response = self.client.post(_deactivate_url(s.depot.pk))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data['is_active'])
        return replenishment_id

    def _active_ids(self):
        response = self.client.get(LOCATIONS, {'is_active': 'true'})
        self.assertEqual(response.status_code, 200)
        return [row['id'] for row in response.data]


class LocationReactivationApiTests(ReactivationTestCase):

    def test_reactivation_keeps_identity_history_and_balances(self):
        s = self._scenario()
        self._as(s.business, 'manager')
        self._depot_purchase_moved_out_and_deactivated(s)
        depot_stock_row = ProductStock.objects.get(product=s.lata, location=s.depot)
        before = blockd._snapshot(s.business)
        movement_ids = sorted(StockMovement.objects.filter(location=s.depot).values_list('pk', flat=True))
        transfers = StockTransfer.objects.filter(business=s.business).count()

        response = self.client.post(_reactivate_url(s.depot.pk))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            (response.data['id'], response.data['name'], response.data['is_primary'], response.data['is_active']),
            (str(s.depot.pk), 'Depósito', False, True),
        )

        after = blockd._snapshot(s.business)
        # Solo cambia is_active de esa fila: ni saldos, ni movimientos, ni nada financiero.
        self.assertEqual(
            after['locations'],
            sorted((str(l.pk), l.name, True) for l in StockLocation.objects.filter(business=s.business)),
        )
        for key in ('stocks', 'movements', 'replenishments', 'transactions', 'expenses', 'payments'):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual(sorted(StockMovement.objects.filter(location=s.depot).values_list('pk', flat=True)), movement_ids)
        self.assertEqual(StockTransfer.objects.filter(business=s.business).count(), transfers)
        # La fila de saldo en cero es la misma (no se recrea).
        self.assertEqual(ProductStock.objects.get(product=s.lata, location=s.depot).pk, depot_stock_row.pk)
        # La principal no cambia: Caja sigue vendiendo desde el Local.
        self.assertEqual(get_primary_stock_location(s.business).pk, s.local.pk)
        self.assertEqual(StockLocation.objects.filter(business=s.business, is_primary=True).count(), 1)

        # Historial consultable igual que antes.
        history = self.client.get(blockd.MOVEMENTS, {'location_id': str(s.depot.pk)})
        self.assertEqual(history.status_code, 200)
        self.assertEqual(len(history.data), len(movement_ids))
        self.assertEqual(len(self.client.get(TRANSFERS, {'location_id': str(s.depot.pk)}).data), 1)

    def test_repeated_reactivation_has_no_additional_effects(self):
        s = self._scenario()
        self._as(s.business, 'owner')
        self.assertEqual(self.client.post(_deactivate_url(s.depot.pk)).status_code, 200)
        self.assertEqual(self.client.post(_reactivate_url(s.depot.pk)).status_code, 200)
        s.depot.refresh_from_db()
        updated_at = s.depot.updated_at
        before = blockd._snapshot(s.business)

        for _ in range(2):
            response = self.client.post(_reactivate_url(s.depot.pk))
            self.assertEqual(response.status_code, 200, response.data)
            self.assertTrue(response.data['is_active'])
        s.depot.refresh_from_db()
        self.assertEqual(s.depot.updated_at, updated_at)  # no-op: ni siquiera re-guarda la fila
        self.assertEqual(blockd._snapshot(s.business), before)

        # La principal (siempre activa) también es un no-op.
        response = self.client.post(_reactivate_url(s.local.pk))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['is_primary'])
        self.assertEqual(blockd._snapshot(s.business), before)

    def test_permissions(self):
        cases = (
            ('viewer', (), 403),
            ('staff', (('receive_stock', True), ('transfer_stock', True)), 403),
            ('manager', (('manage_stock_locations', False),), 403),
            ('manager', (), 200),
            ('owner', (), 200),
        )
        for role, overrides, expected in cases:
            with self.subTest(role=role, overrides=overrides):
                # Un negocio por actor: el plan ficticio limita los asientos.
                s = self._scenario()
                deactivate_stock_location(business=s.business, location_id=s.depot.pk)
                for permission, enabled in overrides:
                    RolePermissionOverride.objects.create(
                        business=s.business, role=role, service='gestion', permission=permission, enabled=enabled,
                    )
                self._as(s.business, role)
                response = self.client.post(_reactivate_url(s.depot.pk))
                self.assertEqual(response.status_code, expected, response.data)
                s.depot.refresh_from_db()
                self.assertEqual(s.depot.is_active, expected == 200)

    def test_other_business_location_is_not_found_and_untouched(self):
        mine, theirs = self._scenario(), self._scenario()
        deactivate_stock_location(business=theirs.business, location_id=theirs.depot.pk)
        before = blockd._snapshot(theirs.business)
        self._as(mine.business, 'owner')

        response = self.client.post(_reactivate_url(theirs.depot.pk))
        self.assertEqual(response.status_code, 404, response.data)
        self.assertEqual(self.client.post(_reactivate_url(uuid.uuid4())).status_code, 404)
        theirs.depot.refresh_from_db()
        self.assertFalse(theirs.depot.is_active)
        self.assertEqual(blockd._snapshot(theirs.business), before)
        with self.assertRaises(StockLocation.DoesNotExist):
            reactivate_stock_location(business=mine.business, location_id=theirs.depot.pk)

    def test_reactivated_location_is_offered_again_to_entries_purchases_and_transfers(self):
        s = self._scenario()
        self._as(s.business, 'owner')
        self.assertEqual(self.client.post(_deactivate_url(s.depot.pk)).status_code, 200)
        # Inactiva: fuera de los selectores y rechazada en las tres operaciones, sin escrituras.
        self.assertEqual(self._active_ids(), [str(s.local.pk)])
        before = blockd._snapshot(s.business)
        self.assertEqual(self._movement(s, 'IN', '1', s.depot).status_code, 400)
        self.assertEqual(self._purchase(s, '1', s.depot).status_code, 400)
        self.assertEqual(self._transfer(s, s.local, s.depot, '1').status_code, 400)
        self.assertEqual(blockd._snapshot(s.business), before)
        # Sigue listada (con su estado) para consultar su historial.
        listing = {row['id']: row['is_active'] for row in self.client.get(LOCATIONS).data}
        self.assertEqual(listing[str(s.depot.pk)], False)

        self.assertEqual(self.client.post(_reactivate_url(s.depot.pk)).status_code, 200)
        self.assertEqual(self._active_ids(), [str(s.local.pk), str(s.depot.pk)])
        self.assertEqual(self._movement(s, 'IN', '2', s.depot).status_code, 201)
        self.assertEqual(self._purchase(s, '3', s.depot).status_code, 201)
        self.assertEqual(self._transfer(s, s.local, s.depot, '1').status_code, 201)
        self.assertEqual(self._inventory(s), ('2.00', '6.00', '8.00'))


class PurchaseVoidAfterReactivationTests(ReactivationTestCase):

    def test_inactive_depot_still_rejects_void_without_writes(self):
        s = self._scenario()
        self._as(s.business, 'owner')
        replenishment_id = self._depot_purchase_moved_out_and_deactivated(s)
        before = blockd._snapshot(s.business)
        response = self._void(replenishment_id)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('desactivada', response.data['detail'])
        self.assertEqual(blockd._snapshot(s.business), before)

    def test_reactivation_without_stock_in_depot_void_rejected_without_partial_effects(self):
        s = self._scenario()
        self._as(s.business, 'owner')
        replenishment_id = self._depot_purchase_moved_out_and_deactivated(s)
        self.assertEqual(self.client.post(_reactivate_url(s.depot.pk)).status_code, 200)
        self.assertEqual(self._inventory(s), ('7.00', '0.00', '7.00'))
        before = blockd._snapshot(s.business)

        response = self._void(replenishment_id)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('Depósito', response.data['detail'])
        self.assertIn('Lata ficticia 4 L', response.data['detail'])
        # Nada parcial: ni reversa, ni tesorería, ni gasto/pago, ni traslado automático; nunca negativo.
        self.assertEqual(blockd._snapshot(s.business), before)
        self.assertEqual(StockReplenishment.objects.get(pk=replenishment_id).status, 'posted')
        self.assertEqual(self._inventory(s), ('7.00', '0.00', '7.00'))

        # Devolver solo una parte tampoco alcanza.
        self.assertEqual(self._transfer(s, s.local, s.depot, '3').status_code, 201)
        before = blockd._snapshot(s.business)
        self.assertEqual(self._void(replenishment_id).status_code, 400)
        self.assertEqual(blockd._snapshot(s.business), before)

    def test_reservation_counts_and_is_not_touched(self):
        s = self._scenario()
        self._as(s.business, 'owner')
        replenishment_id = self._depot_purchase_moved_out_and_deactivated(s)
        self.assertEqual(self.client.post(_reactivate_url(s.depot.pk)).status_code, 200)
        self.assertEqual(self._transfer(s, s.local, s.depot, '4').status_code, 201)
        # 4 físicas pero 1 reservada: la reversa dejaría físico < reservado.
        blockd._set_stock(s.business, s.lata, s.depot, '4', reserved='1')
        before = blockd._snapshot(s.business)
        response = self._void(replenishment_id)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(blockd._snapshot(s.business), before)
        stock = ProductStock.objects.get(product=s.lata, location=s.depot)
        self.assertEqual((stock.quantity, stock.reserved_quantity), (Decimal('4.00'), Decimal('1.00')))

    def test_return_by_transfer_then_void_succeeds_in_original_depot_once(self):
        s = self._scenario()
        self._as(s.business, 'owner')
        replenishment_id = self._depot_purchase_moved_out_and_deactivated(s)
        tx = Transaction.objects.get(reference_type='stock_replenishment', reference_id=replenishment_id)
        expense = Expense.objects.get(source_type='stock_replenishment', source_id=replenishment_id)
        counts = lambda: (  # noqa: E731
            Transaction.objects.filter(business=s.business).count(),
            Expense.objects.filter(business=s.business).count(),
            Payment.objects.filter(business=s.business).count(),
        )
        financial_counts = counts()

        self.assertEqual(self.client.post(_reactivate_url(s.depot.pk)).status_code, 200)
        self.assertEqual(self._transfer(s, s.local, s.depot, '4').status_code, 201)
        self.assertEqual(self._inventory(s), ('3.00', '4.00', '7.00'))

        response = self._void(replenishment_id)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['status'], 'voided')
        self.assertEqual(self._inventory(s), ('3.00', '0.00', '3.00'))
        reversal = StockMovement.objects.get(replenishment_id=replenishment_id, movement_type='OUT')
        self.assertEqual(
            (reversal.quantity, reversal.location_id, reversal.reason),
            (Decimal('4.00'), s.depot.pk, 'replenishment_void'),
        )
        tx.refresh_from_db()
        expense.refresh_from_db()
        self.assertEqual(tx.status, Transaction.Status.VOIDED)
        self.assertEqual(expense.status, Expense.Status.CANCELLED)
        self.assertEqual(Payment.objects.filter(expense=expense, status=Payment.Status.VOIDED).count(), 1)
        self.assertFalse(Payment.objects.filter(expense=expense, status=Payment.Status.COMPLETED).exists())
        # Efectos financieros por cambio de estado, sin filas nuevas.
        self.assertEqual(counts(), financial_counts)

        # Repetir la anulación no vuelve a descontar ni a tocar tesorería.
        before = blockd._snapshot(s.business)
        self.assertEqual(self._void(replenishment_id).status_code, 200)
        self.assertEqual(blockd._snapshot(s.business), before)
        self.assertEqual(StockMovement.objects.filter(replenishment_id=replenishment_id, movement_type='OUT').count(), 1)
        # El Depósito vacío se puede volver a desactivar.
        self.assertEqual(self.client.post(_deactivate_url(s.depot.pk)).status_code, 200)

    def test_primary_purchase_partly_sold_is_no_longer_voidable_into_negative(self):
        """Cambio de regla RL: también en la principal la reversa respeta el stock."""
        s = self._scenario()
        self._as(s.business, 'owner')
        response = self._purchase(s, '5')  # sin destino = principal: Local 3 + 5 = 8
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self._movement(s, 'OUT', '6').status_code, 201)  # Local 2
        before = blockd._snapshot(s.business)
        self.assertEqual(self._void(response.data['id']).status_code, 400)
        self.assertEqual(blockd._snapshot(s.business), before)
        self.assertEqual(self._physical(s, s.local), Decimal('2.00'))


class ReactivationVersusDeactivationRaceTests(TransactionTestCase):
    """Reactivar y desactivar toman el mismo FOR UPDATE de la fila: se serializan.

    (Los escritores de stock toman FOR SHARE sobre esa fila; la carrera
    escritor ↔ desactivación ya la cubren B y D.)
    """

    _race = pr32.StockDocumentTransitionRaceTests._race

    def _fixture_teardown(self):
        # Mismo workaround que PR2/PR3/B/D: cada prueba usa su propio negocio.
        pass

    def _scenario(self, *, active):
        business = blockd._business('Carrera RL')
        get_primary_stock_location(business)
        depot = create_stock_location(business=business, name='Depósito')
        if not active:
            deactivate_stock_location(business=business, location_id=depot.pk)
        return SimpleNamespace(business=business, depot=depot)

    def _call(self, s, fn, label):
        def run():
            try:
                fn(business=Business.objects.get(pk=s.business.pk), location_id=s.depot.pk)
                return label
            finally:
                connection.close()
        return run

    @skipUnlessDBFeature('has_select_for_update')
    def test_deactivation_waits_for_reactivation_and_sees_it(self):
        s = self._scenario(active=False)
        run = self._race(
            self._call(s, reactivate_stock_location, 'reactivated'),
            self._call(s, deactivate_stock_location, 'deactivated'),
            pause_on=StockLocation,
        )
        self.assertEqual(run.results, {'first': 'reactivated', 'second': 'deactivated'}, run)
        s.depot.refresh_from_db()
        self.assertFalse(s.depot.is_active)

    @skipUnlessDBFeature('has_select_for_update')
    def test_reactivation_waits_for_deactivation_and_sees_it(self):
        s = self._scenario(active=True)
        run = self._race(
            self._call(s, deactivate_stock_location, 'deactivated'),
            self._call(s, reactivate_stock_location, 'reactivated'),
            pause_on=StockLocation,
        )
        self.assertEqual(run.results, {'first': 'deactivated', 'second': 'reactivated'}, run)
        s.depot.refresh_from_db()
        self.assertTrue(s.depot.is_active)
        self.assertFalse(StockMovement.objects.filter(location=s.depot).exists())
        self.assertFalse(ProductStock.objects.filter(location=s.depot).exists())
