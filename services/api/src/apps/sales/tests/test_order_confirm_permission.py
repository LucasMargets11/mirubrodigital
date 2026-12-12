"""
«Confirmar Pedido»: POST /api/v1/sales/orders/{id}/confirm/ exige el permiso
efectivo `confirm_orders` (rol + valores por persona). Ocultar el botón en la
web no reemplaza este control: acá se prueba el servidor.

Run with: python manage.py test apps.sales.tests.test_order_confirm_permission

Login real (cookie JWT), datos ficticios.
"""
from django.test import TestCase, override_settings

from apps.accounts.models import Membership
from apps.inventory.models import ProductStock
from apps.sales.models import Order, OrderHistory
from apps.sales.tests.test_order_http_transitions import LOCMEM, _login, _member, _scenario

ORDERS = '/api/v1/sales/orders/'


def _state():
    return {
        'orders': sorted((str(o.pk), o.status) for o in Order.objects.all()),
        'reserved': sorted(
            (str(p['product_id']), str(p['location_id']), str(p['reserved_quantity']))
            for p in ProductStock.objects.values('product_id', 'location_id', 'reserved_quantity')
        ),
        'history': OrderHistory.objects.count(),
    }


@override_settings(CACHES=LOCMEM)
class OrderConfirmPermissionTests(TestCase):

    def setUp(self):
        self.s = _scenario()
        self.owner = _member(self.s, 'owner')
        owner_client = _login(self.owner, self.s.business)
        created = owner_client.post(ORDERS, {
            'customer': str(self.s.customer.pk),
            'items': [{'product_id': str(self.s.A.pk), 'quantity': 2, 'unit_price': '6500.00'}],
        }, format='json')
        self.assertEqual(created.status_code, 201, created.content)
        self.order = Order.objects.get(business=self.s.business)

    def _confirm(self, client):
        return client.post(f'{ORDERS}{self.order.pk}/confirm/', {}, format='json')

    def _assert_rejected(self, client, statuses=(403,)):
        before = _state()
        response = self._confirm(client)
        self.assertIn(response.status_code, statuses, response.content)
        self.assertEqual(_state(), before)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.DRAFT)

    def test_seller_and_cashier_roles_cannot_confirm(self):
        for role in ('staff', 'cashier'):
            self._assert_rejected(_login(_member(self.s, role), self.s.business))

    def test_owner_confirms_and_reserves(self):
        response = self._confirm(_login(self.owner, self.s.business))
        self.assertEqual(response.status_code, 200, response.content)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.CONFIRMED)

    def test_per_person_grant_allows_seller(self):
        seller = _member(self.s, 'staff')
        Membership.objects.filter(user=seller, business=self.s.business).update(
            permissions={'v': 1, 'services': {'gestion': {'confirm_orders': True}}})
        self.assertEqual(self._confirm(_login(seller, self.s.business)).status_code, 200)

    def test_per_person_deny_blocks_admin(self):
        admin = _member(self.s, 'admin')
        Membership.objects.filter(user=admin, business=self.s.business).update(
            permissions={'v': 1, 'services': {'gestion': {'confirm_orders': False}}})
        self._assert_rejected(_login(admin, self.s.business))

    def test_suspended_membership_cannot_confirm(self):
        admin = _member(self.s, 'admin')
        client = _login(admin, self.s.business)
        Membership.objects.filter(user=admin, business=self.s.business).update(status=Membership.Status.SUSPENDED)
        self._assert_rejected(client, statuses=(401, 403))

    def test_other_business_gets_404(self):
        other = _scenario()
        self._assert_rejected(_login(_member(other, 'owner'), other.business), statuses=(404,))
