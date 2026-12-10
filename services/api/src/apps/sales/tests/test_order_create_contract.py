"""
Contrato API/web de pedidos: creación → apertura del detalle e importes.

Run with: python manage.py test apps.sales.tests.test_order_create_contract

Defectos que cubre:
- POST /sales/orders/ respondía con OrderCreateSerializer (sin id, number ni
  importes) y la web navegaba a /pedidos/undefined.
- El detalle web leía tax_amount/total_amount, que no existen: los importes
  del pedido son subtotal, discount_total, surcharge_total, total,
  total_paid y pending_balance.

Login real (cookie JWT), datos ficticios.
"""
from decimal import Decimal

from django.test import TestCase, override_settings

from apps.sales.models import Order, OrderHistory
from apps.sales.tests.test_order_http_transitions import LOCMEM, _login, _member, _scenario

ORDERS = '/api/v1/sales/orders/'
AMOUNT_FIELDS = ('subtotal', 'discount_total', 'surcharge_total', 'total', 'total_paid', 'pending_balance')
# Claves de la respuesta de creación y del detalle. La fixture web
# (apps/web/src/features/gestion/__tests__/order-contract.fixture.ts) usa las mismas.
ORDER_DETAIL_KEYS = {
    'business', 'created_at', 'created_by', 'customer', 'customer_name', 'deleted_at', 'discount_total',
    'estimated_delivery_date', 'history', 'id', 'items', 'metadata', 'notes', 'number', 'order_date',
    'payment_status', 'payment_status_display', 'payments', 'pending_balance', 'quote', 'sale', 'status',
    'status_display', 'subtotal', 'surcharge_total', 'total', 'total_paid', 'updated_at',
}


@override_settings(CACHES=LOCMEM)
class OrderCreateContractTests(TestCase):

    def setUp(self):
        self.s = _scenario()
        self.owner = _member(self.s, 'owner')
        self.client = _login(self.owner, self.s.business)

    def _create(self, items=None, **extra):
        payload = {
            'customer': str(self.s.customer.pk),
            'items': items or [
                {'product_id': str(self.s.A.pk), 'quantity': 2, 'unit_price': '1500.00'},
                {'product_id': str(self.s.B.pk), 'quantity': 1, 'unit_price': '700.00', 'discount': '100.00'},
            ],
            **extra,
        }
        return self.client.post(ORDERS, payload, format='json')

    def test_create_returns_persisted_order_with_id_and_amounts(self):
        response = self._create()
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()

        order = Order.objects.get(business=self.s.business)
        self.assertEqual(body['id'], str(order.pk))
        self.assertEqual(body['number'], order.number)
        self.assertEqual(body['status'], Order.Status.DRAFT)
        self.assertEqual(body['customer_name'], self.s.customer.name)
        # 2 × 1500 + (700 − 100) = 3600; sin descuentos/recargos a nivel pedido.
        self.assertEqual(Decimal(body['subtotal']), Decimal('3600.00'))
        self.assertEqual(Decimal(body['total']), Decimal('3600.00'))
        self.assertEqual(Decimal(body['discount_total']), Decimal('0'))
        self.assertEqual(Decimal(body['surcharge_total']), Decimal('0'))
        self.assertEqual(Decimal(body['total_paid']), Decimal('0'))
        self.assertEqual(Decimal(body['pending_balance']), Decimal('3600.00'))
        self.assertEqual(len(body['items']), 2)
        self.assertEqual(
            sorted(Decimal(i['subtotal']) for i in body['items']), [Decimal('600.00'), Decimal('3000.00')],
        )
        # Los pedidos no tienen impuestos ni total_amount: la web no debe leerlos.
        self.assertNotIn('tax_amount', body)
        self.assertNotIn('total_amount', body)
        self.assertEqual(OrderHistory.objects.filter(order=order, action='created').count(), 1)

    def test_detail_opened_with_returned_id_matches_create_response(self):
        created = self._create().json()
        detail = self.client.get(f"{ORDERS}{created['id']}/")
        self.assertEqual(detail.status_code, 200, detail.content)
        body = detail.json()
        self.assertEqual(set(created.keys()), ORDER_DETAIL_KEYS)
        self.assertEqual(set(body.keys()), ORDER_DETAIL_KEYS)
        for field in ('id', 'number', 'status', 'customer', *AMOUNT_FIELDS):
            self.assertEqual(body[field], created[field], field)
        for field in AMOUNT_FIELDS:
            self.assertIsNotNone(body[field], field)
            Decimal(body[field])  # numérico, nunca vacío

    def test_list_row_has_created_at_and_same_total(self):
        created = self._create().json()
        listing = self.client.get(ORDERS)
        self.assertEqual(listing.status_code, 200)
        rows = listing.json()['results']
        row = next(r for r in rows if r['id'] == created['id'])
        self.assertEqual(row['created_at'], created['created_at'])
        self.assertEqual(row['total'], created['total'])

    def test_rejected_create_keeps_error_contract_and_creates_nothing(self):
        response = self._create(items=[{'product_id': '00000000-0000-0000-0000-000000000000', 'quantity': 1}])
        self.assertEqual(response.status_code, 400)
        self.assertNotIn('id', response.json())
        self.assertFalse(Order.objects.filter(business=self.s.business).exists())

    def test_staff_role_creates_and_opens_detail(self):
        seller = _member(self.s, 'staff')
        client = _login(seller, self.s.business)
        response = client.post(ORDERS, {
            'customer': str(self.s.customer.pk),
            'items': [{'product_id': str(self.s.A.pk), 'quantity': 1}],
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        order_id = response.json()['id']
        self.assertEqual(client.get(f'{ORDERS}{order_id}/').status_code, 200)

    def test_other_business_cannot_open_detail_by_id(self):
        created = self._create().json()
        other = _scenario()
        outsider = _login(_member(other, 'owner'), other.business)
        self.assertEqual(outsider.get(f"{ORDERS}{created['id']}/").status_code, 404)
