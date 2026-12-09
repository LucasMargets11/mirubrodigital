"""Permisos por persona (membresía) y coberturas temporales de Caja.

Las personas reproducen la configuración propuesta para un cliente real, con
nombres genéricos y datos ficticios, sobre el rol base `staff`:
  * administracion    — Caja, stock, tesorería, comprobantes, pedidos.
  * vendedor          — ventas y presupuestos.
  * respaldo          — como vendedor, más entrada de stock; Caja solo con
                        cobertura temporal.
  * deposito_entregas — prepara y entrega pedidos; no toca stock a mano.

Las decisiones pendientes del dueño quedan denegadas explícitamente (incluido
el tablero de totales para vendedores y depósito).

Para cada acción permitida se comprueba la operación exitosa con datos
válidos (fila creada, estado cambiado, stock movido); para cada rechazo,
403 sin escrituras.
"""
from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.member_permissions import COVERABLE_PERMISSIONS, assignable_permissions
from apps.accounts.models import (
    AccessAuditLog, EmployeeProfile, Membership, MembershipPermissionGrant, RolePermissionOverride,
)
from apps.accounts.operative_permissions import resolve_employee_permissions
from apps.accounts.rbac import permissions_for_service
from apps.accounts.service_permissions import membership_effective_permissions
from apps.business.models import Business, CommercialSettings, Subscription
from apps.cash.models import CashSession
from apps.catalog.models import Product
from apps.customers.models import Customer
from apps.inventory.models import StockLocation, StockMovement
from apps.inventory.services import ensure_stock_record, get_primary_stock_location
from apps.sales.models import Order, OrderItem, Sale

User = get_user_model()
LOCMEM = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
PERMS = '/api/v1/owner/access/accounts/{}/permissions/'
COVERAGES = '/api/v1/owner/access/accounts/{}/coverages/'
REVOKE = '/api/v1/owner/access/accounts/{}/coverages/{}/revoke/'
CREATE_MEMBER = '/api/v1/owner/access/accounts/create/'
SUSPEND = '/api/v1/owner/access/accounts/{}/suspend/'
LOGIN = '/api/v1/auth/login/'

# Configuración propuesta (no aplicada a ningún negocio real).
# Decisiones pendientes → denegadas explícitamente:
#   D-1 anular venta/comprobante, D-2 compras, D-3 exportar (administración);
#   D-4 editar clientes, D-5 tablero de totales, D-7 facturar, D-8 preparar
#   pedidos (vendedores); D-5 tablero (depósito).
_SELLER_DENIED = {
    'view_purchases': False, 'manage_customers': False, 'view_reports': False, 'view_reports_sales': False,
    'view_reports_products': False, 'view_dashboard': False, 'change_order_status': False, 'issue_invoices': False,
}
PERSONAS = {
    'administracion': {
        'manage_products': True, 'manage_stock': True, 'receive_stock': True, 'transfer_stock': True,
        'manage_quotes': True, 'send_quotes': True, 'issue_invoices': True, 'view_cash': True, 'manage_cash': True,
        'view_finance': True, 'manage_finance': True, 'view_reports_cash': True, 'manage_customer_notes': True,
        'manage_customer_reminders': True, 'manage_customer_contact_preferences': True,
        'view_customer_reminder_notifications': True, 'confirm_orders': True, 'cancel_orders': True,
        'cancel_sales': False, 'void_invoices': False, 'manage_purchases': False, 'export_reports': False,
    },
    'vendedor': {'manage_quotes': True, 'send_quotes': True, **_SELLER_DENIED},
    'respaldo': {'manage_quotes': True, 'send_quotes': True, 'receive_stock': True, **_SELLER_DENIED},
    'deposito_entregas': {
        'deliver_orders': True, 'create_quotes': False, 'edit_orders': False, 'view_purchases': False,
        'view_invoices': False, 'manage_customers': False, 'view_reports': False, 'view_reports_sales': False,
        'view_reports_products': False, 'view_dashboard': False,
    },
}

def _client(user, business):
    client = APIClient()
    client.force_authenticate(user=user)
    client.cookies['bid'] = str(business.id)
    return client


class Scenario:
    def __init__(self, plan='pro'):
        suffix = uuid.uuid4().hex[:8]
        self.business = Business.objects.create(name=f'Negocio ficticio {suffix}', default_service='gestion')
        # Asientos de sobra: las pruebas crean varias personas por negocio.
        Subscription.objects.create(business=self.business, plan=plan, status='active', max_seats=20)
        commercial = CommercialSettings.objects.for_business(self.business)
        commercial.block_sales_if_no_open_cash_session = False
        commercial.require_customer_for_sales = False
        commercial.allow_sell_without_stock = False
        commercial.save()
        self.owner = User.objects.create_user(username=f'owner-{suffix}', email=f'owner-{suffix}@example.com', password='x')
        Membership.objects.create(user=self.owner, business=self.business, role='owner')
        self.owner_client = _client(self.owner, self.business)
        self.local = get_primary_stock_location(self.business)
        self.depot = StockLocation.objects.create(business=self.business, name='Depósito')
        self.product = Product.objects.create(business=self.business, name='Látex ficticio', price=Decimal('100'))
        for location in (self.local, self.depot):
            stock = ensure_stock_record(self.business, self.product, location=location)
            stock.quantity = Decimal('20')
            stock.save(update_fields=['quantity', 'updated_at'])
        self.customer = Customer.objects.create(business=self.business, name='Cliente ficticio')

    def member(self, name, role='staff'):
        user = User.objects.create_user(username=f'{name}-{uuid.uuid4().hex[:6]}', password='x')
        membership = Membership.objects.create(user=user, business=self.business, role=role)
        return membership

    def configure(self, membership, values):
        response = self.owner_client.put(PERMS.format(membership.user_id), {'permissions': values}, format='json')
        assert response.status_code == 200, response.data
        membership.refresh_from_db()
        return response

    def stock(self, location=None):
        return ensure_stock_record(self.business, self.product, location=location or self.local).quantity

    def draft_order(self):
        order = Order.objects.create(
            business=self.business, number=f'O-{uuid.uuid4().hex[:6]}', customer=self.customer, status=Order.Status.DRAFT,
        )
        OrderItem.objects.create(
            order=order, product=self.product, name_snapshot=self.product.name, unit_price=Decimal('100'),
            quantity=Decimal('2'), subtotal=Decimal('200'),
        )
        return order


@override_settings(CACHES=LOCMEM)
class PersonaActionTests(TestCase):
    """Acciones reales por persona: éxito con datos válidos y rechazo sin escrituras."""

    def setUp(self):
        self.s = Scenario()

    def _persona(self, name):
        membership = self.s.member(name)
        self.s.configure(membership, PERSONAS[name])
        return membership, _client(membership.user, self.s.business)

    def _movement(self, client, movement_type, quantity='1'):
        return client.post('/api/v1/inventory/movements/', {
            'product_id': str(self.s.product.pk), 'movement_type': movement_type, 'quantity': quantity, 'note': 'ficticio',
        }, format='json')

    def _transfer(self, client, quantity='3'):
        return client.post('/api/v1/inventory/transfers/', {
            'origin_location_id': str(self.s.depot.pk), 'destination_location_id': str(self.s.local.pk),
            'idempotency_key': f'k-{uuid.uuid4().hex}', 'lines': [{'product_id': str(self.s.product.pk), 'quantity': quantity}],
        }, format='json')

    def _sale(self, client, quantity='1'):
        return client.post('/api/v1/sales/', {
            'payment_method': 'cash', 'items': [{'product_id': str(self.s.product.pk), 'quantity': quantity}],
        }, format='json')

    def _order_action(self, client, order, action):
        return client.post(f'/api/v1/sales/orders/{order.pk}/{action}/', {}, format='json')

    def _denied_without_writes(self, response):
        self.assertEqual(response.status_code, 403, getattr(response, 'data', None))

    def test_administracion(self):
        _, client = self._persona('administracion')
        opened = client.post('/api/v1/cash/sessions/', {'opening_cash_amount': '100.00'}, format='json')
        self.assertEqual(opened.status_code, 201, opened.data)
        self.assertTrue(CashSession.objects.filter(business=self.s.business, status='open').exists())

        before = self.s.stock()
        self.assertEqual(self._movement(client, 'IN', '5').status_code, 201)
        adjusted = self._movement(client, 'OUT', '2')
        self.assertEqual(adjusted.status_code, 201, adjusted.data)
        self.assertEqual(self.s.stock(), before + Decimal('3'))
        self.assertEqual(self._transfer(client).status_code, 201)
        self.assertEqual(self.s.stock(self.s.depot), Decimal('17'))

        order = self.s.draft_order()
        self.assertEqual(self._order_action(client, order, 'confirm').status_code, 200)
        cancelled = self._order_action(client, order, 'cancel')
        self.assertEqual(cancelled.status_code, 200, cancelled.data)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CANCELLED)

        self.assertEqual(client.get('/api/v1/reports/summary/').status_code, 200)

        # D-1: anular una venta queda denegado.
        sale = self._sale(client)
        self.assertEqual(sale.status_code, 201, sale.data)
        self._denied_without_writes(client.post(f"/api/v1/sales/{sale.data['id']}/cancel/", {'reason': 'x'}, format='json'))
        self.assertNotEqual(Sale.objects.get(pk=sale.data['id']).status, 'cancelled')

    def test_vendedor(self):
        _, client = self._persona('vendedor')
        before = self.s.stock()
        sale = self._sale(client, '2')
        self.assertEqual(sale.status_code, 201, sale.data)
        self.assertEqual(self.s.stock(), before - Decimal('2'))
        created = client.post('/api/v1/sales/orders/', {
            'customer': str(self.s.customer.pk),
            'items': [{'product_id': str(self.s.product.pk), 'quantity': '1', 'unit_price': '100'}],
        }, format='json')
        self.assertEqual(created.status_code, 201, created.data)

        # D-8: preparar pedidos queda denegado.
        order = self.s.draft_order()
        self.s.owner_client.post(f'/api/v1/sales/orders/{order.pk}/confirm/', {}, format='json')
        self._denied_without_writes(self._order_action(client, order, 'mark_in_preparation'))
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CONFIRMED)

        # D-4: editar o borrar clientes queda denegado (el alta rápida desde la
        # venta sigue habilitada por `create_sales`, comportamiento vigente).
        self._denied_without_writes(client.patch(f'/api/v1/customers/{self.s.customer.pk}/', {'name': 'Cambiado'}, format='json'))
        self._denied_without_writes(client.delete(f'/api/v1/customers/{self.s.customer.pk}/'))
        self.s.customer.refresh_from_db()
        self.assertEqual(self.s.customer.name, 'Cliente ficticio')
        self.assertTrue(self.s.customer.is_active)

        # D-5: tablero de totales; reportes quitados.
        self._denied_without_writes(client.get('/api/v1/reports/summary/'))
        self._denied_without_writes(client.get('/api/v1/reports/sales/'))
        # Sin Caja ni stock manual.
        self._denied_without_writes(client.post('/api/v1/cash/sessions/', {'opening_cash_amount': '100.00'}, format='json'))
        self.assertFalse(CashSession.objects.filter(business=self.s.business).exists())
        movements = StockMovement.objects.filter(business=self.s.business).count()
        self._denied_without_writes(self._movement(client, 'IN'))
        self.assertEqual(StockMovement.objects.filter(business=self.s.business).count(), movements)

    def test_respaldo_without_coverage(self):
        _, client = self._persona('respaldo')
        before = self.s.stock()
        received = self._movement(client, 'IN', '5')
        self.assertEqual(received.status_code, 201, received.data)
        self.assertEqual(self.s.stock(), before + Decimal('5'))
        movements = StockMovement.objects.filter(business=self.s.business).count()
        for movement_type in ('ADJUST', 'OUT', 'WASTE'):
            self._denied_without_writes(self._movement(client, movement_type))
        self._denied_without_writes(self._transfer(client))
        self.assertEqual(StockMovement.objects.filter(business=self.s.business).count(), movements)
        self._denied_without_writes(client.post('/api/v1/cash/sessions/', {'opening_cash_amount': '100.00'}, format='json'))
        self._denied_without_writes(client.get('/api/v1/cash/sessions/active/'))
        self.assertFalse(CashSession.objects.filter(business=self.s.business).exists())

    def test_deposito_entregas(self):
        _, client = self._persona('deposito_entregas')
        order = self.s.draft_order()
        self.assertEqual(self.s.owner_client.post(f'/api/v1/sales/orders/{order.pk}/confirm/', {}, format='json').status_code, 200)
        before = self.s.stock()
        for action, expected in (('mark_in_preparation', Order.Status.IN_PREPARATION),
                                 ('mark_ready', Order.Status.READY_FOR_DELIVERY),
                                 ('deliver', Order.Status.DELIVERED)):
            response = self._order_action(client, order, action)
            self.assertEqual(response.status_code, 200, (action, response.data))
            self.assertEqual(response.data['status'], expected)
        self.assertEqual(self.s.stock(), before - Decimal('2'))

        # Recepción, conteo/ajuste y traslado quedan fuera (separación pedida).
        movements = StockMovement.objects.filter(business=self.s.business).count()
        for movement_type in ('IN', 'ADJUST', 'OUT', 'WASTE'):
            self._denied_without_writes(self._movement(client, movement_type))
        self._denied_without_writes(self._transfer(client))
        self.assertEqual(StockMovement.objects.filter(business=self.s.business).count(), movements)
        other = self.s.draft_order()
        self._denied_without_writes(client.patch(f'/api/v1/sales/orders/{other.pk}/', {'notes': 'x'}, format='json'))
        self._denied_without_writes(client.get('/api/v1/reports/summary/'))
        self._denied_without_writes(client.get('/api/v1/invoices/'))
        self._denied_without_writes(client.post('/api/v1/cash/sessions/', {'opening_cash_amount': '1.00'}, format='json'))

    def test_owner_endpoints_are_closed_to_every_persona(self):
        target = self.s.member('target')
        for name in PERSONAS:
            _, client = self._persona(name)
            self._denied_without_writes(client.get(PERMS.format(target.user_id)))
            self._denied_without_writes(client.put(PERMS.format(target.user_id), {'permissions': {'manage_cash': True}}, format='json'))
            self._denied_without_writes(client.post(COVERAGES.format(target.user_id), {}, format='json'))
        target.refresh_from_db()
        self.assertIsNone(target.permissions)
        self.assertFalse(MembershipPermissionGrant.objects.exists())

    def test_role_defaults_still_apply_to_a_plain_staff_member(self):
        plain = self.s.member('plain')
        client = _client(plain.user, self.s.business)
        self.assertEqual(client.get('/api/v1/reports/summary/').status_code, 200)
        self.assertEqual(client.post('/api/v1/cash/sessions/', {'opening_cash_amount': '1.00'}, format='json').status_code, 403)


@override_settings(CACHES=LOCMEM)
class IsolationTests(TestCase):

    def setUp(self):
        self.s = Scenario()

    def test_overrides_touch_only_that_membership(self):
        target = self.s.member('target')
        peer = self.s.member('peer')
        other = Scenario()
        same_user_elsewhere = Membership.objects.create(user=target.user, business=other.business, role='staff')
        employee = EmployeeProfile.objects.create(
            business=self.s.business, linked_user=target.user, first_name='Op', last_name='PIN', employee_code='E-ISO',
            role_type=EmployeeProfile.RoleType.SERVER, credential_type=EmployeeProfile.CredentialType.PIN,
            login_code_hash=make_password('123456'), status=EmployeeProfile.Status.ACTIVE,
        )
        pin_before = resolve_employee_permissions(employee, 'gestion')
        peer_before = membership_effective_permissions(peer, service='gestion')
        elsewhere_before = membership_effective_permissions(same_user_elsewhere, service='gestion')

        self.s.configure(target, {'manage_cash': True, 'view_cash': True, 'view_dashboard': False})

        self.assertTrue(membership_effective_permissions(target, service='gestion')['manage_cash'])
        self.assertEqual(membership_effective_permissions(peer, service='gestion'), peer_before)
        self.assertEqual(membership_effective_permissions(same_user_elsewhere, service='gestion'), elsewhere_before)
        self.assertEqual(resolve_employee_permissions(employee, 'gestion'), pin_before)
        self.assertEqual(permissions_for_service('gestion', 'staff', self.s.business)['manage_cash'], False)
        self.assertFalse(RolePermissionOverride.objects.exists())
        # Misma persona en otro negocio: sin Caja.
        other_client = _client(target.user, other.business)
        self.assertEqual(
            other_client.post('/api/v1/cash/sessions/', {'opening_cash_amount': '1.00'}, format='json').status_code, 403,
        )
        self.assertFalse(CashSession.objects.filter(business=other.business).exists())

    def test_suspended_membership_with_overrides_gets_nothing(self):
        target = self.s.member('target')
        self.s.configure(target, {'manage_cash': True})
        Membership.objects.filter(pk=target.pk).update(status=Membership.Status.SUSPENDED)
        target.refresh_from_db()
        self.assertFalse(any(membership_effective_permissions(target, service='gestion').values()))

    def test_unversioned_or_foreign_data_is_ignored(self):
        target = self.s.member('target')
        Membership.objects.filter(pk=target.pk).update(permissions={'manage_cash': True, 'services': {'gestion': {'manage_cash': True}}})
        target.refresh_from_db()
        self.assertFalse(membership_effective_permissions(target, service='gestion')['manage_cash'])


@override_settings(CACHES=LOCMEM)
class PermissionsEndpointTests(TestCase):

    def setUp(self):
        self.s = Scenario()
        self.target = self.s.member('target')
        self.url = PERMS.format(self.target.user_id)

    def test_get_lists_assignable_capabilities_only(self):
        response = self.s.owner_client.get(self.url)
        self.assertEqual(response.status_code, 200)
        codes = {cap['code'] for cap in response.data['capabilities']}
        self.assertEqual(codes, set(assignable_permissions('gestion')))
        self.assertNotIn('manage_users', codes)
        self.assertIn('confirm_orders', codes)

    def test_put_audits_before_and_after_and_null_resets(self):
        self.s.configure(self.target, {'manage_cash': True})
        self.s.configure(self.target, {'manage_cash': None, 'view_dashboard': False})
        logs = list(AccessAuditLog.objects.filter(action='MEMBER_PERMISSIONS_UPDATED', target_user=self.target.user).order_by('created_at'))
        self.assertEqual(len(logs), 2)
        self.assertEqual(logs[0].details['after'], {'manage_cash': True})
        self.assertEqual(logs[1].details['before'], {'manage_cash': True})
        self.assertEqual(logs[1].details['after'], {'view_dashboard': False})
        self.assertEqual(logs[1].actor, self.s.owner)

    def test_rejections_write_nothing(self):
        cases = [
            ({'manage_users': True}, 'permission_not_assignable'),
            ({'view_leads': True}, 'permission_not_assignable'),
            ({'nope': True}, 'permission_not_assignable'),
            ({'manage_cash': 'yes'}, 'invalid_value'),
        ]
        for payload, code in cases:
            response = self.s.owner_client.put(self.url, {'permissions': payload}, format='json')
            self.assertEqual(response.status_code, 400, payload)
            self.assertEqual(response.data['code'], code)
        self.target.refresh_from_db()
        self.assertIsNone(self.target.permissions)
        self.assertFalse(AccessAuditLog.objects.filter(action='MEMBER_PERMISSIONS_UPDATED').exists())

    def test_owner_and_professional_are_not_customizable(self):
        response = self.s.owner_client.put(PERMS.format(self.s.owner.pk), {'permissions': {'manage_cash': False}}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['code'], 'role_not_customizable')

    def test_only_the_owner_of_that_business(self):
        admin = self.s.member('admin', role='admin')
        response = _client(admin.user, self.s.business).put(self.url, {'permissions': {'manage_cash': True}}, format='json')
        self.assertEqual(response.status_code, 403)
        other = Scenario()
        self.assertEqual(other.owner_client.get(self.url).status_code, 404)
        self.assertEqual(other.owner_client.put(self.url, {'permissions': {'manage_cash': True}}, format='json').status_code, 404)
        self.target.refresh_from_db()
        self.assertIsNone(self.target.permissions)


@override_settings(CACHES=LOCMEM)
class PlanRestrictionTests(TestCase):

    def test_plan_without_cash_rejects_grant_and_coverage(self):
        s = Scenario(plan='starter')
        target = s.member('target')
        response = s.owner_client.put(PERMS.format(target.user_id), {'permissions': {'manage_cash': True}}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['code'], 'plan_entitlement_required')
        with override_settings(MEMBER_COVERAGE_MAX_HOURS=12):
            coverage = s.owner_client.post(COVERAGES.format(target.user_id), {
                'permission': 'manage_cash', 'ends_at': (timezone.now() + timedelta(hours=2)).isoformat(), 'reason': 'x',
            }, format='json')
        self.assertEqual(coverage.status_code, 400)
        self.assertEqual(coverage.data['code'], 'plan_entitlement_required')
        self.assertFalse(MembershipPermissionGrant.objects.exists())

    def test_downgrade_disables_a_stored_grant(self):
        s = Scenario(plan='pro')
        target = s.member('target')
        s.configure(target, {'manage_cash': True})
        self.assertTrue(membership_effective_permissions(target, service='gestion')['manage_cash'])
        Subscription.objects.filter(business=s.business).update(plan='starter')
        fresh = Membership.objects.select_related('business').get(pk=target.pk)
        self.assertFalse(membership_effective_permissions(fresh, service='gestion')['manage_cash'])
        client = _client(target.user, s.business)
        self.assertEqual(client.post('/api/v1/cash/sessions/', {'opening_cash_amount': '1.00'}, format='json').status_code, 403)


@override_settings(CACHES=LOCMEM)
class CoverageTests(TestCase):

    def setUp(self):
        self.s = Scenario()
        self.target = self.s.member('respaldo')
        self.s.configure(self.target, PERSONAS['respaldo'])
        self.client = _client(self.target.user, self.s.business)
        self.url = COVERAGES.format(self.target.user_id)

    def _grant(self, hours=2, start=None, permission='manage_cash'):
        start = start or timezone.now()
        body = {'permission': permission, 'starts_at': start.isoformat(), 'ends_at': (start + timedelta(hours=hours)).isoformat(),
                'reason': 'Cobertura ficticia'}
        return self.s.owner_client.post(self.url, body, format='json')

    def _open_cash(self):
        return self.client.post('/api/v1/cash/sessions/', {'opening_cash_amount': '50.00'}, format='json')

    def test_without_configured_max_duration_no_coverage_can_be_granted(self):
        response = self._grant()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data['code'], 'coverage_not_configured')
        self.assertFalse(MembershipPermissionGrant.objects.exists())
        self.assertIsNone(self.s.owner_client.get(self.url).data['max_hours'])

    @override_settings(MEMBER_COVERAGE_MAX_HOURS=12)
    def test_coverage_grants_cash_only_during_its_window(self):
        self.assertEqual(self._open_cash().status_code, 403)
        for permission in ('view_cash', 'manage_cash'):
            self.assertEqual(self._grant(hours=2, permission=permission).status_code, 201)
        opened = self._open_cash()
        self.assertEqual(opened.status_code, 201, opened.data)
        self.assertTrue(CashSession.objects.filter(business=self.s.business).exists())
        self.assertEqual(self.client.get('/api/v1/cash/sessions/active/').status_code, 200)
        later = timezone.now() + timedelta(hours=2, minutes=1)
        with patch('django.utils.timezone.now', return_value=later):
            self.assertEqual(self.client.get('/api/v1/cash/sessions/active/').status_code, 403)
            self.assertFalse(membership_effective_permissions(self.target, service='gestion')['manage_cash'])
            states = {c['state'] for c in self.s.owner_client.get(self.url).data['coverages']}
            self.assertEqual(states, {'expired'})
        audit = AccessAuditLog.objects.filter(action='MEMBER_COVERAGE_GRANTED', target_user=self.target.user)
        self.assertEqual(audit.count(), 2)
        self.assertEqual(audit.first().details['reason'], 'Cobertura ficticia')

    @override_settings(MEMBER_COVERAGE_MAX_HOURS=12)
    def test_revocation_takes_effect_immediately(self):
        self._grant(permission='view_cash')
        grant_id = self._grant().data['id']
        self.assertEqual(self.s.owner_client.post(REVOKE.format(self.target.user_id, grant_id)).status_code, 200)
        self.assertEqual(self._open_cash().status_code, 403)
        self.assertFalse(CashSession.objects.filter(business=self.s.business).exists())
        self.assertEqual(self.s.owner_client.post(REVOKE.format(self.target.user_id, grant_id)).status_code, 409)
        self.assertEqual(AccessAuditLog.objects.filter(action='MEMBER_COVERAGE_REVOKED').count(), 1)

    @override_settings(MEMBER_COVERAGE_MAX_HOURS=12)
    def test_scheduled_coverage_is_not_active_yet(self):
        start = timezone.now() + timedelta(hours=1)
        self.assertEqual(self._grant(start=start).status_code, 201)
        self.assertFalse(membership_effective_permissions(self.target, service='gestion')['manage_cash'])
        with patch('django.utils.timezone.now', return_value=start + timedelta(minutes=5)):
            self.assertTrue(membership_effective_permissions(self.target, service='gestion')['manage_cash'])

    @override_settings(MEMBER_COVERAGE_MAX_HOURS=12)
    def test_window_rules(self):
        now = timezone.now()
        self.assertEqual(self._grant(hours=13).data['code'], 'coverage_too_long')
        self.assertEqual(self._grant(start=now - timedelta(hours=1)).data['code'], 'starts_in_past')
        self.assertEqual(self._grant(permission='manage_stock').data['code'], 'permission_not_coverable')
        self.assertEqual(self._grant(hours=12, start=now).status_code, 201)
        overlap = self._grant(hours=1, start=now + timedelta(hours=11))
        self.assertEqual(overlap.status_code, 409)
        self.assertEqual(overlap.data['code'], 'coverage_overlap')
        chained = self._grant(hours=2, start=now + timedelta(hours=12))
        self.assertEqual(chained.status_code, 201, chained.data)
        missing = self.s.owner_client.post(self.url, {'permission': 'manage_cash', 'ends_at': (now + timedelta(hours=1)).isoformat()}, format='json')
        self.assertEqual(missing.data['code'], 'reason_required')
        self.assertEqual(MembershipPermissionGrant.objects.count(), 2)

    @override_settings(MEMBER_COVERAGE_MAX_HOURS=12)
    def test_coverage_never_reaches_another_member_or_business(self):
        peer = self.s.member('peer')
        self._grant(permission='view_cash')
        self._grant()
        self.assertFalse(membership_effective_permissions(peer, service='gestion')['manage_cash'])
        other = Scenario()
        elsewhere = Membership.objects.create(user=self.target.user, business=other.business, role='staff')
        self.assertFalse(membership_effective_permissions(elsewhere, service='gestion')['manage_cash'])
        self.assertFalse(RolePermissionOverride.objects.exists())

    def test_coverable_list_is_closed(self):
        self.assertEqual(COVERABLE_PERMISSIONS, frozenset({'view_cash', 'manage_cash'}))


@override_settings(CACHES=LOCMEM)
class StartDisabledProvisioningTests(TestCase):
    """Alta sin acceso → permisos → habilitación; recién ahí entra."""

    def test_permissions_are_prepared_before_access(self):
        cache.clear()
        s = Scenario()
        created = s.owner_client.post(CREATE_MEMBER, {
            'first_name': 'Dep', 'last_name': 'Ficticio', 'username': f'dep-{uuid.uuid4().hex[:6]}',
            'password': 'Ficticia-pass-1234', 'role': 'staff', 'email': f'dep-{uuid.uuid4().hex[:6]}@example.com',
            'start_disabled': True,
        }, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data['membership_status'], Membership.Status.SUSPENDED)
        user = User.objects.get(pk=created.data['user_id'])

        login = APIClient().post(LOGIN, {'username': user.username, 'password': 'Ficticia-pass-1234'}, format='json')
        self.assertEqual(login.status_code, 403)

        s.configure(Membership.objects.get(user=user, business=s.business), PERSONAS['respaldo'])
        self.assertEqual(s.owner_client.post(SUSPEND.format(user.pk)).status_code, 200)

        cache.clear()
        client = APIClient()
        login = client.post(LOGIN, {'username': user.username, 'password': 'Ficticia-pass-1234'}, format='json')
        self.assertEqual(login.status_code, 200, login.data)
        client.credentials(HTTP_X_BUSINESS_ID=str(s.business.pk))
        received = client.post('/api/v1/inventory/movements/', {
            'product_id': str(s.product.pk), 'movement_type': 'IN', 'quantity': '1', 'note': 'x',
        }, format='json')
        self.assertEqual(received.status_code, 201, received.data)
        self.assertEqual(client.get('/api/v1/reports/summary/').status_code, 403)
