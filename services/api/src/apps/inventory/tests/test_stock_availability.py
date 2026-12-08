"""
Bloque A — disponibilidad coherente en POS, venta y reserva propia.

Run with: python manage.py test apps.inventory.tests.test_stock_availability

  físico     = ProductStock.quantity
  reservado  = ProductStock.reserved_quantity
  disponible = físico − reservado (puede ser negativo)
  vendible   = max(disponible, 0)

Cubre: venta y reserva insuficientes, renglones repetidos, decimales,
entrega con reserva propia, protección de la reserva ajena (incluye reservas
parciales o nulas de datos previos), cancelación, excepción de venta sin
stock, compatibilidad de campos físicos y, en PostgreSQL, dos cajas que
compiten por la última unidad.

Datos ficticios.
"""
import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest import skipUnless

from django.db import connection
from django.db.models import Prefetch
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.test import APIClient

from apps.accounts.models import Membership
from apps.business.models import CommercialSettings
from apps.catalog.models import Product
from apps.catalog.pos_views import PosCatalogProductsView, PosProductSerializer
from apps.catalog.serializers import ProductSerializer
from apps.inventory.models import ProductStock, StockMovement
from apps.inventory.serializers import ProductStockSerializer
from apps.inventory.services import (
    available_stock_quantity,
    format_stock_quantity,
    primary_stock_queryset,
    sellable_stock_quantity,
    stock_shortage_message,
)
# Importado como módulo: enlazar las clases de PR3.2 por nombre haría que el
# runner las vuelva a descubrir y ejecutar dentro de esta suite.
from apps.inventory.tests import test_stock_document_transitions as pr32
from apps.sales.models import Order, OrderHistory, OrderItem, Sale
from apps.sales.pos_offline_views import PosOfflineBootstrapView
from apps.sales.serializers import SaleCreateSerializer

_scenario = pr32._scenario
_stock = pr32._stock


def _set(s, product, quantity, reserved=Decimal('0')):
    stock = _stock(s, product)
    stock.quantity = Decimal(quantity)
    stock.reserved_quantity = Decimal(reserved)
    stock.save(update_fields=['quantity', 'reserved_quantity', 'updated_at'])
    return stock


def _state(s, product):
    stock = _stock(s, product)
    return stock.quantity, stock.reserved_quantity


def _allow_without_stock(s, value):
    commercial = CommercialSettings.objects.for_business(s.business)
    commercial.allow_sell_without_stock = value
    commercial.save(update_fields=['allow_sell_without_stock'])


def _sell(s, lines):
    """Venta directa por el serializer compartido (POS, /ventas/nueva y sync offline)."""
    serializer = SaleCreateSerializer(
        data={'items': [{'product_id': str(p.pk), 'quantity': str(q)} for p, q in lines]},
        context={'business': s.business, 'request': SimpleNamespace(user=s.user)},
    )
    serializer.is_valid(raise_exception=True)
    return serializer.save()


def _order(s, lines, *, status=Order.Status.DRAFT, reserved=None):
    """Pedido con renglones (producto, cantidad). `reserved` fija reservas
    por renglón *sin* tocar el saldo (para armar datos previos a mano)."""
    order = Order.objects.create(
        business=s.business, number=f'O-{uuid.uuid4().hex[:6]}', customer=s.customer, status=status,
    )
    for index, (product, quantity) in enumerate(lines):
        quantity = Decimal(quantity)
        OrderItem.objects.create(
            order=order, product=product, name_snapshot=product.name,
            unit_price=Decimal('10'), quantity=quantity, subtotal=Decimal('10') * quantity,
            reserved_quantity=Decimal(reserved[index]) if reserved else Decimal('0'),
        )
    return order


class AvailabilityHelpersTests(TestCase):

    def test_available_sellable_and_message(self):
        stock = ProductStock(quantity=Decimal('2.00'), reserved_quantity=Decimal('3.00'))
        self.assertEqual(available_stock_quantity(stock), Decimal('-1.00'))
        self.assertEqual(sellable_stock_quantity(stock), Decimal('0.00'))
        stock = ProductStock(quantity=Decimal('4.00'), reserved_quantity=Decimal('1.00'))
        self.assertEqual(sellable_stock_quantity(stock), Decimal('3.00'))
        self.assertEqual(format_stock_quantity(Decimal('3.00')), '3')
        self.assertEqual(format_stock_quantity(Decimal('2.50')), '2,5')
        self.assertEqual(
            stock_shortage_message(sellable=Decimal('3'), location_name='Local'),
            'Quedan 3 disponibles en Local.',
        )
        self.assertEqual(
            stock_shortage_message(sellable=Decimal('0'), location_name='Local'),
            'Sin unidades disponibles en Local.',
        )
        self.assertEqual(
            stock_shortage_message(sellable=Decimal('1.5'), location_name='Local', product_name='Lata'),
            'Lata: quedan 1,5 disponibles en Local.',
        )


class DirectSaleAvailabilityTests(TestCase):

    def setUp(self):
        self.s = _scenario()  # A y B con 10 físicos en la principal; venta sin stock apagada

    def _rejection(self, lines):
        with self.assertRaises(DRFValidationError) as ctx:
            _sell(self.s, lines)
        return ctx.exception.detail['error']

    def test_sale_cannot_take_reserved_units_and_reports_what_is_left(self):
        _set(self.s, self.s.A, '4', reserved='1')
        error = self._rejection([(self.s.A, '4')])
        self.assertEqual(error['code'], 'OUT_OF_STOCK')
        self.assertEqual(str(error['message']), f'{self.s.A.name}: quedan 3 disponibles en {self.s.local.name}.')
        self.assertEqual(str(error['available_stock']), '3.00')
        self.assertEqual(str(error['physical_stock']), '4.00')
        self.assertEqual(str(error['reserved_stock']), '1.00')
        self.assertEqual(str(error['requested_qty']), '4.00')
        self.assertEqual(str(error['location_name']), self.s.local.name)
        self.assertEqual(_state(self.s, self.s.A), (Decimal('4'), Decimal('1')))
        self.assertFalse(Sale.objects.filter(business=self.s.business).exists())

        _sell(self.s, [(self.s.A, '3')])
        self.assertEqual(_state(self.s, self.s.A), (Decimal('1'), Decimal('1')))

    def test_physical_below_reserved_reports_zero_sellable(self):
        _set(self.s, self.s.A, '2', reserved='3')
        error = self._rejection([(self.s.A, '1')])
        self.assertEqual(str(error['message']), f'{self.s.A.name}: sin unidades disponibles en {self.s.local.name}.')
        self.assertEqual(str(error['available_stock']), '0.00')
        self.assertEqual(_state(self.s, self.s.A), (Decimal('2'), Decimal('3')))

    def test_repeated_lines_are_checked_together(self):
        _set(self.s, self.s.A, '3')
        error = self._rejection([(self.s.A, '2'), (self.s.B, '1'), (self.s.A, '2')])
        self.assertEqual(str(error['requested_qty']), '4.00')
        self.assertEqual(str(error['message']), f'{self.s.A.name}: quedan 3 disponibles en {self.s.local.name}.')
        self.assertEqual(_state(self.s, self.s.A), (Decimal('3'), Decimal('0')))
        self.assertEqual(_state(self.s, self.s.B), (Decimal('10'), Decimal('0')))
        self.assertFalse(StockMovement.objects.filter(business=self.s.business).exists())

    def test_decimal_quantities_in_repeated_lines(self):
        _set(self.s, self.s.A, '3', reserved='0.5')
        error = self._rejection([(self.s.A, '1.5'), (self.s.A, '1.5')])
        self.assertEqual(str(error['message']), f'{self.s.A.name}: quedan 2,5 disponibles en {self.s.local.name}.')
        _sell(self.s, [(self.s.A, '1.25'), (self.s.A, '1.25')])
        self.assertEqual(_state(self.s, self.s.A), (Decimal('0.5'), Decimal('0.5')))

    def test_allow_sell_without_stock_keeps_explicit_behavior(self):
        _allow_without_stock(self.s, True)
        _set(self.s, self.s.A, '4', reserved='4')
        sale = _sell(self.s, [(self.s.A, '5')])
        self.assertEqual(_state(self.s, self.s.A), (Decimal('-1'), Decimal('4')))
        movement = StockMovement.objects.get(business=self.s.business, product=self.s.A, note=f'Venta #{sale.number}')
        self.assertEqual(movement.reason, 'SALE_ALLOW_NO_STOCK')
        self.assertEqual(movement.metadata['available_stock'], '0.00')
        self.assertEqual(movement.metadata['physical_stock'], '4.00')
        self.assertEqual(movement.metadata['reserved_stock'], '4.00')

    def test_sale_within_available_has_no_exception_metadata(self):
        _allow_without_stock(self.s, True)
        _set(self.s, self.s.A, '4', reserved='1')
        sale = _sell(self.s, [(self.s.A, '3')])
        movement = StockMovement.objects.get(business=self.s.business, product=self.s.A, note=f'Venta #{sale.number}')
        self.assertEqual(movement.reason, '')


class OrderReservationTests(TestCase):

    def setUp(self):
        self.s = _scenario()
        Membership.objects.create(user=self.s.user, business=self.s.business, role='owner')
        self.client = APIClient()
        self.client.force_authenticate(user=self.s.user)
        self.client.cookies['bid'] = str(self.s.business.id)

    def _post(self, order, action):
        return self.client.post(f'/api/v1/sales/orders/{order.pk}/{action}/', {}, format='json')

    def _snapshot(self, order):
        order.refresh_from_db()
        return {
            'status': order.status,
            'items': sorted((str(i.pk), i.reserved_quantity, i.delivered_quantity) for i in order.items.all()),
            'A': _state(self.s, self.s.A),
            'B': _state(self.s, self.s.B),
            'movements': StockMovement.objects.filter(business=self.s.business).count(),
            'history': OrderHistory.objects.filter(order=order).count(),
        }

    # -- confirmación -------------------------------------------------- #

    def test_confirm_requires_available_even_with_sell_without_stock(self):
        _allow_without_stock(self.s, True)
        _set(self.s, self.s.A, '10', reserved='8')
        order = _order(self.s, [(self.s.B, '1'), (self.s.A, '3')])
        before = self._snapshot(order)
        response = self._post(order, 'confirm')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['code'], 'OUT_OF_STOCK')
        self.assertIn(f'{self.s.A.name}: quedan 2 disponibles en {self.s.local.name}.', response.data['error'])
        self.assertEqual(response.data['available_stock'], '2.00')
        self.assertEqual(self._snapshot(order), before)  # atómica: B tampoco quedó reservado

    def test_confirm_checks_repeated_lines_together_and_accepts_decimals(self):
        _set(self.s, self.s.A, '3')
        order = _order(self.s, [(self.s.A, '2'), (self.s.A, '2')])
        response = self._post(order, 'confirm')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['requested_qty'], '4.00')
        self.assertEqual(_state(self.s, self.s.A), (Decimal('3'), Decimal('0')))

        order = _order(self.s, [(self.s.A, '1.5'), (self.s.A, '1.5')])
        response = self._post(order, 'confirm')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(_state(self.s, self.s.A), (Decimal('3'), Decimal('3')))
        self.assertEqual(
            sorted(order.items.values_list('reserved_quantity', flat=True)), [Decimal('1.5'), Decimal('1.5')],
        )

    def test_confirm_reserves_only_missing_part_of_previous_reservation(self):
        # Dato previo: el renglón ya tenía 1 reservada (y el saldo la refleja).
        _set(self.s, self.s.A, '3', reserved='1')
        order = _order(self.s, [(self.s.A, '3')], reserved=['1'])
        response = self._post(order, 'confirm')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(_state(self.s, self.s.A), (Decimal('3'), Decimal('3')))

    # -- entrega -------------------------------------------------------- #

    def test_delivery_consumes_its_own_reservation(self):
        _set(self.s, self.s.A, '3')
        order = _order(self.s, [(self.s.A, '3')])
        self.assertEqual(self._post(order, 'confirm').status_code, 200)
        self.assertEqual(_state(self.s, self.s.A), (Decimal('3'), Decimal('3')))
        response = self._post(order, 'deliver')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(_state(self.s, self.s.A), (Decimal('0'), Decimal('0')))

    def test_delivery_with_repeated_lines_consumes_reservations_jointly(self):
        _set(self.s, self.s.A, '2')
        order = _order(self.s, [(self.s.A, '1'), (self.s.A, '1')])
        self.assertEqual(self._post(order, 'confirm').status_code, 200)
        response = self._post(order, 'deliver')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(_state(self.s, self.s.A), (Decimal('0'), Decimal('0')))
        self.assertEqual(
            StockMovement.objects.filter(business=self.s.business, reason='order_delivery').count(), 2,
        )

    def test_delivery_never_uses_units_reserved_by_another_order(self):
        _set(self.s, self.s.A, '3')
        other = _order(self.s, [(self.s.A, '2')])
        self.assertEqual(self._post(other, 'confirm').status_code, 200)

        # Dato previo: pedido confirmado sin reserva (nula).
        legacy = _order(self.s, [(self.s.B, '1'), (self.s.A, '2')], status=Order.Status.CONFIRMED)
        before = self._snapshot(legacy)
        response = self._post(legacy, 'deliver')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['code'], 'insufficient_stock')
        self.assertEqual(response.data['available_stock'], '1.00')
        # Revierte liberaciones, salidas (también la de B) y estado.
        self.assertEqual(self._snapshot(legacy), before)
        self.assertEqual(_state(self.s, self.s.A), (Decimal('3'), Decimal('2')))

        # El otro pedido sigue pudiendo entregar con su reserva.
        self.assertEqual(self._post(other, 'deliver').status_code, 200)
        self.assertEqual(_state(self.s, self.s.A), (Decimal('1'), Decimal('0')))

    def test_partial_previous_reservation_completes_with_free_units_only(self):
        # Pedido con reserva parcial (1 de 2) y otro pedido con 2 reservadas.
        _set(self.s, self.s.A, '3', reserved='3')
        partial = _order(self.s, [(self.s.A, '2')], status=Order.Status.CONFIRMED, reserved=['1'])
        response = self._post(partial, 'deliver')
        self.assertEqual(response.status_code, 400, response.data)  # libres: 3 − 2 ajenas = 1 < 2
        self.assertEqual(_state(self.s, self.s.A), (Decimal('3'), Decimal('3')))

        _set(self.s, self.s.A, '4', reserved='3')
        response = self._post(partial, 'deliver')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(_state(self.s, self.s.A), (Decimal('2'), Decimal('2')))

    # -- cancelación ---------------------------------------------------- #

    def test_cancel_releases_only_its_own_reservation(self):
        _set(self.s, self.s.A, '10')
        other = _order(self.s, [(self.s.A, '2')])
        mine = _order(self.s, [(self.s.A, '1.5'), (self.s.A, '1.5')])
        self.assertEqual(self._post(other, 'confirm').status_code, 200)
        self.assertEqual(self._post(mine, 'confirm').status_code, 200)
        self.assertEqual(_state(self.s, self.s.A), (Decimal('10'), Decimal('5')))
        response = self._post(mine, 'cancel')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(_state(self.s, self.s.A), (Decimal('10'), Decimal('2')))


class AvailabilityFieldsTests(TestCase):
    """Campos físicos sin cambios; reservado/disponible/vendible aditivos."""

    def setUp(self):
        self.s = _scenario()
        _set(self.s, self.s.A, '2', reserved='3')   # físico debajo de lo reservado
        _set(self.s, self.s.B, '4', reserved='1')

    def _with_primary(self, product):
        return (
            Product.objects.filter(pk=product.pk)
            .prefetch_related(
                Prefetch(
                    'stock_levels', queryset=primary_stock_queryset(self.s.business), to_attr='_primary_stock_records',
                )
            )
            .get()
        )

    def test_stock_screen_keeps_physical_and_real_difference(self):
        data = ProductStockSerializer(_stock(self.s, self.s.A)).data
        self.assertEqual(data['quantity'], '2.00')
        # status sigue calculado sobre el físico (2 ≥ stock_min 0), aunque
        # no haya nada vendible: Stock no cambia su semáforo en este bloque.
        self.assertEqual(data['status'], 'ok')
        self.assertEqual(data['reserved_quantity'], '3.00')
        self.assertEqual(data['available_quantity'], '-1.00')
        self.assertEqual(data['sellable_quantity'], '0.00')

    def test_pos_product_fields(self):
        data = PosProductSerializer(self._with_primary(self.s.A)).data
        self.assertEqual(data['stock_quantity'], '2.00')
        self.assertEqual(data['reserved_quantity'], '3.00')
        self.assertEqual(data['available_quantity'], '-1.00')
        self.assertEqual(data['sellable_quantity'], '0.00')

    def test_catalog_product_fields(self):
        data = ProductSerializer(self._with_primary(self.s.B)).data
        self.assertEqual(data['stock_quantity'], Decimal('4.00'))
        self.assertEqual(data['reserved_quantity'], Decimal('1.00'))
        self.assertEqual(data['sellable_quantity'], Decimal('3.00'))

    def test_pos_in_stock_only_uses_sellable(self):
        request = SimpleNamespace(business=self.s.business, query_params={'in_stock_only': 'true'})
        response = PosCatalogProductsView().get(request)
        self.assertIs(response.data['allow_sell_without_stock'], False)
        ids = {row['id'] for row in response.data['results']}
        self.assertNotIn(str(self.s.A.pk), ids)  # físico 2 pero vendible 0
        self.assertIn(str(self.s.B.pk), ids)

        request = SimpleNamespace(business=self.s.business, query_params={})
        ids = {row['id'] for row in PosCatalogProductsView().get(request).data['results']}
        self.assertIn(str(self.s.A.pk), ids)  # sin filtro se ve todo (venta sin stock)

        _allow_without_stock(self.s, True)
        response = PosCatalogProductsView().get(request)
        self.assertIs(response.data['allow_sell_without_stock'], True)

    def test_offline_snapshot_keeps_current_stock_and_adds_available(self):
        products = {p['id']: p for p in PosOfflineBootstrapView()._products_block(self.s.business)}
        self.assertEqual(products[str(self.s.A.pk)]['current_stock'], '2.00')
        self.assertEqual(products[str(self.s.A.pk)]['available_stock'], '0.00')
        self.assertEqual(products[str(self.s.B.pk)]['current_stock'], '4.00')
        self.assertEqual(products[str(self.s.B.pk)]['available_stock'], '3.00')


@skipUnless(connection.vendor == 'postgresql', 'Requiere PostgreSQL: pg_blocking_pids y select_for_update.')
class LastUnitConcurrencyTests(TransactionTestCase):
    """Dos cajas venden la última unidad en conexiones separadas y solapadas.

    Reutiliza el arnés de PR3.2: la primera venta se detiene con su
    transacción abierta (después de escribir su salida, con el saldo
    bloqueado) y se verifica con pg_blocking_pids que la segunda la espera.
    """

    _race = pr32.StockDocumentTransitionRaceTests._race

    def _fixture_teardown(self):
        # Mismo workaround que PR2/PR3: cada prueba usa su propio negocio.
        pass

    def _seller(self, s, product):
        def run():
            try:
                _sell(s, [(product, '1')])
            except DRFValidationError as exc:
                return f"rejected:{exc.detail['error']['code']}"
            finally:
                connection.close()  # sin sesiones abiertas al terminar el hilo
            return 'ok'
        return run

    @skipUnlessDBFeature('has_select_for_update')
    def test_one_free_unit_exactly_one_cashier_sells(self):
        s = _scenario()
        _set(s, s.A, '1')
        # Con la numeración serializada (sales/numbering.py) la segunda caja
        # llega al control de stock y recibe el rechazo comercial.
        run = self._race(self._seller(s, s.A), self._seller(s, s.A), pause_on=StockMovement)
        self.assertEqual(run.results, {'first': 'ok', 'second': 'rejected:OUT_OF_STOCK'}, run)
        self.assertEqual(_state(s, s.A), (Decimal('0'), Decimal('0')))
        self.assertEqual(Sale.objects.filter(business=s.business).count(), 1)

    @skipUnlessDBFeature('has_select_for_update')
    def test_one_reserved_unit_no_cashier_sells(self):
        s = _scenario()
        _set(s, s.A, '1', reserved='1')
        # Sin salida no hay StockMovement: la primera se detiene al crear su
        # venta (ya tomó el lock de numeración que la segunda también pide).
        _sell(s, [(s.B, '1')])  # venta previa de otro producto (numeración ya en uso)
        run = self._race(self._seller(s, s.A), self._seller(s, s.A), pause_on=Sale)
        self.assertEqual(
            run.results, {'first': 'rejected:OUT_OF_STOCK', 'second': 'rejected:OUT_OF_STOCK'}, run,
        )
        self.assertEqual(_state(s, s.A), (Decimal('1'), Decimal('1')))
        self.assertEqual(Sale.objects.filter(business=s.business).count(), 1)
