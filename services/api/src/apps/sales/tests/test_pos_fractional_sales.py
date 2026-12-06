"""
Bloque VF — venta fraccionada desde Caja (membrana/PVC por metro).

Run with: python manage.py test apps.sales.tests.test_pos_fractional_sales

HTTP real del POS (`POST /api/v1/pos/sales/`, sesión de operador por PIN con
`X-Employee-Token`), con el payload que arma la Caja: cantidad como texto
exacto ("1.5") y pagos con 2 decimales. Datos ficticios.
"""
import uuid
from decimal import Decimal

from django.test import TestCase

from apps.business.models import CommercialSettings
from apps.cash.models import Payment
from apps.inventory.models import ProductStock, StockMovement
from apps.inventory.services import (
    create_stock_location,
    ensure_stock_record,
    get_primary_stock_location,
    rename_stock_location,
)
from apps.sales.models import Sale, SaleItem
from apps.sales.serializers import SaleCancelSerializer
# Importado como módulo: no re-ejecutar sus clases dentro de esta suite.
from apps.sales.tests import test_pos_offline_bootstrap as pos

SALES = '/api/v1/pos/sales/'


def _set(business, product, location, quantity, reserved='0'):
    stock = ensure_stock_record(business, product, location=location)
    stock.quantity = Decimal(quantity)
    stock.reserved_quantity = Decimal(reserved)
    stock.save(update_fields=['quantity', 'reserved_quantity', 'updated_at'])
    return stock


class PosFractionalSaleTests(TestCase):

    def _business(self, *, allow_sell_without_stock=False, with_depot=True):
        suffix = uuid.uuid4().hex[:6]
        business = pos._make_business(name=f'Pinturería G {suffix}', service='gestion')
        commercial = CommercialSettings.objects.for_business(business)
        commercial.allow_sell_without_stock = allow_sell_without_stock
        commercial.block_sales_if_no_open_cash_session = False
        commercial.require_customer_for_sales = False
        commercial.save()
        local = rename_stock_location(
            business=business, location_id=get_primary_stock_location(business).pk, name='Local',
        )
        depot = create_stock_location(business=business, name='Depósito') if with_depot else None
        cashier = pos._make_employee(business, code=f'CAJA-{suffix}')
        return business, local, depot, pos._employee_client(cashier, business)

    def _sale(self, client, product, quantity, amount, client_order_id=None, discount=None):
        body = {
            'items': [{'product_id': str(product.pk), 'quantity': quantity}],
            'payments': [{'method': 'cash', 'amount': amount}],
            'client_order_id': client_order_id or str(uuid.uuid4()),
        }
        if discount is not None:
            body['discount'] = discount
        return client.post(SALES, body, format='json')

    def _stock(self, product, location):
        return ProductStock.objects.get(product=product, location=location)

    # ── A. Local 10, vender 1,5 ──────────────────────────────────────────────

    def test_sell_one_and_a_half_meters_from_local(self):
        business, local, depot, client = self._business()
        membrana = pos._make_product(business, name='Membrana adhesiva', price='1000.00')
        _set(business, membrana, local, '10')
        _set(business, membrana, depot, '20')

        response = self._sale(client, membrana, '1.5', '1500.00')
        self.assertEqual(response.status_code, 201, response.data)

        sale = Sale.objects.get(business=business)
        item = SaleItem.objects.get(sale=sale)
        self.assertEqual(item.quantity, Decimal('1.50'))
        self.assertEqual(item.line_total, Decimal('1500.00'))
        self.assertEqual(sale.subtotal, Decimal('1500.00'))
        self.assertEqual(sale.total, Decimal('1500.00'))
        self.assertEqual(Payment.objects.get(sale=sale).amount, Decimal('1500.00'))

        movement = StockMovement.objects.get(product=membrana, movement_type='OUT')
        self.assertEqual(movement.quantity, Decimal('1.50'))
        self.assertEqual(movement.location_id, local.pk)
        self.assertEqual(self._stock(membrana, local).quantity, Decimal('8.50'))
        self.assertEqual(self._stock(membrana, depot).quantity, Decimal('20.00'))

    # ── B. Local 2 físicas / 0,75 reservadas → disponible 1,25 ───────────────

    def test_available_with_fractional_reservation(self):
        business, local, depot, client = self._business()
        pvc = pos._make_product(business, name='PVC', price='1000.00')
        _set(business, pvc, local, '2', reserved='0.75')
        _set(business, pvc, depot, '50')

        rejected = self._sale(client, pvc, '1.26', '1260.00')
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertEqual(rejected.data['error']['code'], 'OUT_OF_STOCK')
        self.assertIn('quedan 1,25 disponibles en Local', rejected.data['error']['message'])
        self.assertEqual(rejected.data['error']['available_stock'], '1.25')
        self.assertFalse(Sale.objects.filter(business=business).exists())

        accepted = self._sale(client, pvc, '1.25', '1250.00')
        self.assertEqual(accepted.status_code, 201, accepted.data)
        stock = self._stock(pvc, local)
        self.assertEqual(stock.quantity, Decimal('0.75'))
        self.assertEqual(stock.reserved_quantity, Decimal('0.75'))  # reservas intactas
        self.assertEqual(self._stock(pvc, depot).quantity, Decimal('50.00'))

    # ── D. Centavos + fracción + descuento (regla de redondeo del servidor) ──

    def test_cents_price_fraction_and_discount_match_the_register(self):
        business, local, _depot, client = self._business()
        rollo = pos._make_product(business, name='Membrana premium', price='2333.35')
        _set(business, rollo, local, '10')

        # Lo que envía la Caja: renglón 3.500,03 (ROUND_HALF_UP), 10 % = 350,00.
        response = self._sale(client, rollo, '1.5', '3150.03', discount='350.00')
        self.assertEqual(response.status_code, 201, response.data)
        sale = Sale.objects.get(business=business)
        self.assertEqual(sale.subtotal, Decimal('3500.03'))
        self.assertEqual(sale.discount, Decimal('350.00'))
        self.assertEqual(sale.total, Decimal('3150.03'))

        # El cálculo en float de la Caja anterior (3.500,02) no lo acepta el servidor.
        stale = self._sale(client, rollo, '1.5', '3500.02')
        self.assertEqual(stale.status_code, 400, stale.data)
        self.assertIn('payments', stale.data)

    def test_more_than_two_decimals_is_rejected_without_rounding(self):
        business, local, _depot, client = self._business()
        membrana = pos._make_product(business, name='Membrana', price='1000.00')
        _set(business, membrana, local, '10')
        response = self._sale(client, membrana, '1.555', '1555.00')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(Sale.objects.filter(business=business).exists())
        self.assertEqual(self._stock(membrana, local).quantity, Decimal('10.00'))

    # ── E. Reintento idempotente y anulación ────────────────────────────────

    def test_idempotent_retry_and_cancel_returns_the_exact_quantity(self):
        business, local, _depot, client = self._business()
        membrana = pos._make_product(business, name='Membrana', price='1000.00')
        _set(business, membrana, local, '10')
        key = str(uuid.uuid4())

        first = self._sale(client, membrana, '1.5', '1500.00', client_order_id=key)
        self.assertEqual(first.status_code, 201, first.data)
        retry = self._sale(client, membrana, '1.5', '1500.00', client_order_id=key)
        self.assertIn(retry.status_code, (200, 201), retry.data)
        self.assertTrue(retry.data['duplicate'])
        self.assertEqual(Sale.objects.filter(business=business).count(), 1)
        self.assertEqual(Payment.objects.filter(sale__business=business).count(), 1)
        self.assertEqual(StockMovement.objects.filter(product=membrana, movement_type='OUT').count(), 1)
        self.assertEqual(self._stock(membrana, local).quantity, Decimal('8.50'))

        # Anulación (servicio de SaleCancelView): devuelve exactamente 1,50 al Local.
        sale = Sale.objects.get(business=business)
        cancel = SaleCancelSerializer(data={'reason': 'prueba'}, context={'sale': sale, 'user': None})
        cancel.is_valid(raise_exception=True)
        cancel.save()
        reversal = StockMovement.objects.get(product=membrana, movement_type='IN')
        self.assertEqual(reversal.quantity, Decimal('1.50'))
        self.assertEqual(reversal.location_id, local.pk)
        self.assertEqual(self._stock(membrana, local).quantity, Decimal('10.00'))

    # ── F. Regresión ─────────────────────────────────────────────────────────

    def test_integer_sale_and_allow_sell_without_stock(self):
        # Entero habitual, sin vender sin stock.
        business, local, _depot, client = self._business()
        lata = pos._make_product(business, name='Lata', price='1000.00')
        _set(business, lata, local, '3')
        self.assertEqual(self._sale(client, lata, '2', '2000.00').status_code, 201)
        self.assertEqual(self._stock(lata, local).quantity, Decimal('1.00'))

        # Con «vender sin stock»: 1,5 sobre 0,5 disponibles se vende y queda negativo.
        business2, local2, _depot2, client2 = self._business(allow_sell_without_stock=True)
        membrana = pos._make_product(business2, name='Membrana', price='1000.00')
        _set(business2, membrana, local2, '1', reserved='0.5')
        response = self._sale(client2, membrana, '1.5', '1500.00')
        self.assertEqual(response.status_code, 201, response.data)
        stock = self._stock(membrana, local2)
        self.assertEqual(stock.quantity, Decimal('-0.50'))
        self.assertEqual(stock.reserved_quantity, Decimal('0.50'))
        movement = StockMovement.objects.get(product=membrana, movement_type='OUT')
        self.assertEqual(movement.reason, 'SALE_ALLOW_NO_STOCK')
        self.assertEqual(movement.quantity, Decimal('1.50'))

    def test_single_location_business(self):
        business, local, _none, client = self._business(with_depot=False)
        membrana = pos._make_product(business, name='Membrana', price='1000.00')
        _set(business, membrana, local, '2')
        self.assertEqual(self._sale(client, membrana, '0.25', '250.00').status_code, 201)
        self.assertEqual(self._stock(membrana, local).quantity, Decimal('1.75'))
