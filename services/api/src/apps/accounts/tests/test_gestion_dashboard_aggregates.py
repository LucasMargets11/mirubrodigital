"""Agregados del tablero de Gestión: exigen `view_dashboard` también en la API.

Quien opera los módulos sin `view_dashboard` (vendedores, depósito) conserva
sus operaciones —con los precios y totales de cada operación— pero no recibe
los totales del negocio: total vendido del día, más vendidos, resumen del
período y resumen financiero del Inicio. Dueño y personas autorizadas
conservan su acceso. Se cubren la suspensión de la membresía y el aislamiento
entre negocios. Datos ficticios.
"""
from __future__ import annotations

import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.accounts.models import Membership
from apps.sales.models import Sale

from .test_member_permissions import LOCMEM, PERSONAS, Scenario, _client

User = get_user_model()

AGGREGATES = (
    '/api/v1/sales/summary/today/',
    '/api/v1/sales/top-products/',
    '/api/v1/reports/summary/',
    '/api/v1/reports/products/top/',
)
FINANCE_SUMMARY = '/api/v1/treasury/dashboard/finance-summary/'


@override_settings(CACHES=LOCMEM)
class DashboardAggregatesTests(TestCase):

    def setUp(self):
        self.s = Scenario()
        # Una venta previa del dueño: hay totales del día que proteger.
        response = self._sale(self.s.owner_client, quantity='2')
        self.assertEqual(response.status_code, 201, response.data)

    def _persona(self, name):
        membership = self.s.member(name)
        self.s.configure(membership, PERSONAS[name])
        return membership, _client(membership.user, self.s.business)

    def _sale(self, client, quantity='1'):
        return client.post('/api/v1/sales/', {
            'payment_method': 'cash', 'items': [{'product_id': str(self.s.product.pk), 'quantity': quantity}],
        }, format='json')

    def _assert_aggregates(self, client, expected_status):
        for url in AGGREGATES:
            response = client.get(url)
            self.assertEqual(response.status_code, expected_status, f'{url}: {getattr(response, "data", None)}')

    # ── Vendedor y depósito: operan, sin agregados ─────────────────────────

    def test_vendedor_opera_sus_modulos_sin_agregados(self):
        _, client = self._persona('vendedor')
        self._assert_aggregates(client, 403)
        body = client.get('/api/v1/sales/summary/today/').data
        self.assertNotIn('total_amount', body)

        # Venta: se crea y devuelve el total de la operación.
        sold = self._sale(client)
        self.assertEqual(sold.status_code, 201, sold.data)
        self.assertEqual(Decimal(str(sold.data['total'])), Decimal('100'))
        # Listado y detalle conservan el total de cada venta, sin total agregado.
        listing = client.get('/api/v1/sales/')
        self.assertEqual(listing.status_code, 200)
        rows = listing.data['results'] if isinstance(listing.data, dict) else listing.data
        self.assertTrue(rows and all('total' in row for row in rows))
        if isinstance(listing.data, dict):
            self.assertNotIn('total_amount', listing.data)
        self.assertEqual(client.get(f"/api/v1/sales/{sold.data['id']}/").status_code, 200)
        # Movimientos recientes (filas, no totales) siguen disponibles.
        self.assertEqual(client.get('/api/v1/sales/recent/').status_code, 200)

        # Pedido con su total estimado.
        order = client.post('/api/v1/sales/orders/', {
            'customer': str(self.s.customer.pk),
            'items': [{'product_id': str(self.s.product.pk), 'quantity': '2', 'unit_price': '100'}],
        }, format='json')
        self.assertEqual(order.status_code, 201, order.data)
        orders = client.get('/api/v1/sales/orders/')
        self.assertEqual(orders.status_code, 200)
        order_rows = orders.data['results'] if isinstance(orders.data, dict) else orders.data
        self.assertTrue(any(Decimal(str(row['total'])) == Decimal('200') for row in order_rows))

        # Stock por ubicación (incluido el Depósito).
        self.assertEqual(client.get('/api/v1/inventory/stock/by-location/').status_code, 200)

    def test_deposito_entrega_sin_agregados(self):
        _, client = self._persona('deposito_entregas')
        self._assert_aggregates(client, 403)
        order = self.s.draft_order()
        self.assertEqual(self.s.owner_client.post(f'/api/v1/sales/orders/{order.pk}/confirm/', {}, format='json').status_code, 200)
        before = self.s.stock()
        delivered = client.post(f'/api/v1/sales/orders/{order.pk}/deliver/', {}, format='json')
        self.assertEqual(delivered.status_code, 200, delivered.data)
        self.assertEqual(self.s.stock(), before - Decimal('2'))

    # ── Dueño y personas autorizadas ───────────────────────────────────────

    def test_duenio_conserva_agregados(self):
        self._assert_aggregates(self.s.owner_client, 200)
        today = self.s.owner_client.get('/api/v1/sales/summary/today/').data
        self.assertEqual(Decimal(today['total_amount']), Decimal('200.00'))
        self.assertEqual(today['orders_count'], 1)
        self.assertEqual(self.s.owner_client.get(FINANCE_SUMMARY).status_code, 200)

    def test_staff_sin_personalizar_conserva_agregados(self):
        # El rol staff trae view_dashboard: sin valores por persona, sigue igual.
        membership = self.s.member('staff_base')
        client = _client(membership.user, self.s.business)
        self.assertEqual(client.get('/api/v1/sales/summary/today/').status_code, 200)
        self.assertEqual(client.get('/api/v1/sales/top-products/').status_code, 200)

    def test_administracion_resumen_financiero_exige_tablero(self):
        membership, client = self._persona('administracion')
        self.assertEqual(client.get(FINANCE_SUMMARY).status_code, 200)
        self._assert_aggregates(client, 200)

        values = dict(PERSONAS['administracion'], view_dashboard=False)
        self.s.configure(membership, values)
        client = _client(membership.user, self.s.business)
        self.assertEqual(client.get(FINANCE_SUMMARY).status_code, 403)
        self._assert_aggregates(client, 403)
        # Sus módulos siguen: tesorería, caja y su resumen de sesión.
        self.assertEqual(client.get('/api/v1/treasury/accounts/').status_code, 200)
        self.assertEqual(client.get('/api/v1/cash/summary/').status_code, 200)

    def test_sin_modulo_no_alcanza_con_tablero(self):
        # view_dashboard no reemplaza el permiso del módulo.
        membership = self.s.member('solo_tablero')
        self.s.configure(membership, {'view_sales': False})
        client = _client(membership.user, self.s.business)
        self.assertEqual(client.get('/api/v1/sales/summary/today/').status_code, 403)
        self.assertEqual(client.get('/api/v1/sales/top-products/').status_code, 403)

    # ── Suspensión y aislamiento ───────────────────────────────────────────

    def test_suspension_corta_agregados_y_operaciones(self):
        membership = self.s.member('staff_base')
        client = _client(membership.user, self.s.business)
        self.assertEqual(client.get('/api/v1/sales/summary/today/').status_code, 200)
        membership.status = Membership.Status.SUSPENDED
        membership.save(update_fields=['status', 'updated_at'])
        client = _client(membership.user, self.s.business)
        self.assertEqual(client.get('/api/v1/sales/summary/today/').status_code, 403)
        before = Sale.objects.filter(business=self.s.business).count()
        self.assertEqual(self._sale(client).status_code, 403)
        self.assertEqual(Sale.objects.filter(business=self.s.business).count(), before)

    def test_aislamiento_entre_negocios(self):
        # La misma persona: vendedora sin tablero en A, staff sin personalizar en B.
        membership_a, client_a = self._persona('vendedor')
        other = Scenario()
        self.assertEqual(self._sale_in(other, other.owner_client, '3').status_code, 201)
        Membership.objects.create(user=membership_a.user, business=other.business, role='staff')
        client_b = _client(membership_a.user, other.business)

        self.assertEqual(client_a.get('/api/v1/sales/summary/today/').status_code, 403)
        today_b = client_b.get('/api/v1/sales/summary/today/')
        self.assertEqual(today_b.status_code, 200)
        # Solo los totales de B (3 × 100), nunca los de A.
        self.assertEqual(Decimal(today_b.data['total_amount']), Decimal('300.00'))
        # Un staff de otro negocio no ve los totales de A ni con su propio tablero.
        stranger = User.objects.create_user(username=f'ajeno-{uuid.uuid4().hex[:6]}', password='x')
        Membership.objects.create(user=stranger, business=other.business, role='staff')
        foreign = APIClient()
        foreign.force_authenticate(user=stranger)
        foreign.cookies['bid'] = str(self.s.business.id)
        response = foreign.get('/api/v1/sales/summary/today/')
        if response.status_code == 200:
            # Si el bid ajeno se ignora, responde con su propio negocio: nunca con A.
            self.assertEqual(Decimal(response.data['total_amount']), Decimal('300.00'))
        else:
            self.assertIn(response.status_code, (403, 404))

    def _sale_in(self, scenario, client, quantity):
        return client.post('/api/v1/sales/', {
            'payment_method': 'cash', 'items': [{'product_id': str(scenario.product.pk), 'quantity': quantity}],
        }, format='json')
