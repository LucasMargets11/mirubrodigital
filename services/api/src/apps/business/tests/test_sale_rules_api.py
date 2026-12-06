"""
GET /api/v1/commercial/sale-rules/: reglas de venta para quien vende.

- Caja (`create_sales`, sin `manage_commercial_settings`) lee solo las cuatro
  reglas que aplica la creación de la venta; no puede modificarlas ni leer la
  configuración administrativa completa.
- Cada negocio ve sus propias reglas.
- El servidor sigue siendo la autoridad: la venta sin cliente se acepta con la
  regla apagada y se rechaza con la regla encendida.
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import Membership
from apps.business.models import Business, CommercialSettings, Subscription
from apps.business.serializers import SALE_RULE_FIELDS
from apps.catalog.models import Product
from apps.inventory.services import ensure_stock_record
from apps.sales.models import Sale

SALE_RULES_URL = '/api/v1/commercial/sale-rules/'


class SaleRulesAPITests(APITestCase):
  def setUp(self):
    self.cashier = get_user_model().objects.create_user(
      username='sale-rules-cashier', email='sale-rules-cashier@example.com', password='pass1234',
    )

  def _business(self, name: str, **settings) -> Business:
    business = Business.objects.create(name=name)
    Subscription.objects.create(business=business, plan='starter', status='active')
    cs = CommercialSettings.objects.for_business(business)
    cs.block_sales_if_no_open_cash_session = False
    for field, value in settings.items():
      setattr(cs, field, value)
    cs.save()
    return business

  def _login(self, user, business: Business, role: str | None = 'cashier'):
    if role is not None:
      Membership.objects.get_or_create(user=user, business=business, defaults={'role': role})
    self.client.force_authenticate(user=user)
    self.client.cookies['bid'] = str(business.id)

  def _snapshot(self, business: Business) -> dict:
    cs = CommercialSettings.objects.for_business(business)
    return {
      field: getattr(cs, field)
      for field in (
        *SALE_RULE_FIELDS,
        'warn_on_low_stock_threshold_enabled',
        'low_stock_threshold_default',
        'enable_sales_notes',
        'enable_receipts',
      )
    }

  def _product(self, business: Business) -> Product:
    product = Product.objects.create(
      business=business, name='Producto ficticio', sku='SR-1', price=Decimal('100'),
    )
    stock = ensure_stock_record(business, product)
    stock.quantity = Decimal('10')
    stock.save(update_fields=['quantity', 'updated_at'])
    return product

  # -- lectura -------------------------------------------------------------

  def test_cashier_reads_only_sale_rules(self):
    business = self._business(
      'Reglas caja',
      require_customer_for_sales=True,
      allow_sell_without_stock=True,
      allow_negative_price_or_discount=False,
      enable_sales_notes=False,
    )
    self._login(self.cashier, business)

    response = self.client.get(SALE_RULES_URL)

    self.assertEqual(response.status_code, status.HTTP_200_OK)
    self.assertEqual(set(response.data), set(SALE_RULE_FIELDS))
    self.assertEqual(response.data, {
      'require_customer_for_sales': True,
      'block_sales_if_no_open_cash_session': False,
      'allow_sell_without_stock': True,
      'allow_negative_price_or_discount': False,
    })

  def test_cashier_still_cannot_read_admin_settings(self):
    business = self._business('Sin configuración')
    self._login(self.cashier, business)

    response = self.client.get(reverse('business:commercial-settings'))

    self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

  def test_role_without_create_sales_is_rejected(self):
    business = self._business('Solo lectura')
    viewer = get_user_model().objects.create_user(
      username='sale-rules-viewer', email='sale-rules-viewer@example.com', password='pass1234',
    )
    self._login(viewer, business, role='viewer')

    response = self.client.get(SALE_RULES_URL)

    self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

  def test_anonymous_is_rejected(self):
    response = self.client.get(SALE_RULES_URL)
    self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

  def test_owner_change_is_visible_to_cashier(self):
    business = self._business('Cambio del dueño', require_customer_for_sales=False)
    owner = get_user_model().objects.create_user(
      username='sale-rules-owner', email='sale-rules-owner@example.com', password='pass1234',
    )
    self._login(owner, business, role='owner')
    patch = self.client.patch(
      reverse('business:commercial-settings'), {'require_customer_for_sales': True}, format='json',
    )
    self.assertEqual(patch.status_code, status.HTTP_200_OK)

    self._login(self.cashier, business)
    response = self.client.get(SALE_RULES_URL)

    self.assertEqual(response.status_code, status.HTTP_200_OK)
    self.assertTrue(response.data['require_customer_for_sales'])

  # -- escritura -----------------------------------------------------------

  def test_cashier_cannot_modify_rules(self):
    business = self._business('Intento de cambio', require_customer_for_sales=True)
    self._login(self.cashier, business)
    before = self._snapshot(business)
    payload = {
      'require_customer_for_sales': False,
      'allow_sell_without_stock': True,
      'allow_negative_price_or_discount': True,
    }

    for method in ('patch', 'put', 'post'):
      response = getattr(self.client, method)(SALE_RULES_URL, payload, format='json')
      self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED, method)
    admin = self.client.patch(reverse('business:commercial-settings'), payload, format='json')
    self.assertEqual(admin.status_code, status.HTTP_403_FORBIDDEN)

    self.assertEqual(self._snapshot(business), before)

  # -- aislamiento entre negocios -------------------------------------------

  def test_each_business_sees_its_own_rules(self):
    strict = self._business('Negocio estricto', require_customer_for_sales=True)
    open_ = self._business('Negocio abierto', require_customer_for_sales=False)
    Membership.objects.create(user=self.cashier, business=strict, role='cashier')
    Membership.objects.create(user=self.cashier, business=open_, role='cashier')

    self._login(self.cashier, strict, role=None)
    self.assertTrue(self.client.get(SALE_RULES_URL).data['require_customer_for_sales'])
    self._login(self.cashier, open_, role=None)
    self.assertFalse(self.client.get(SALE_RULES_URL).data['require_customer_for_sales'])

  def test_cannot_read_rules_of_foreign_business(self):
    own = self._business('Propio', require_customer_for_sales=False)
    foreign = self._business('Ajeno', require_customer_for_sales=True, allow_sell_without_stock=True)
    Membership.objects.create(user=self.cashier, business=own, role='cashier')

    self._login(self.cashier, foreign, role=None)
    response = self.client.get(SALE_RULES_URL)

    # Contrato de resolve_request_membership: un bid sin membresía vuelve al
    # negocio propio. Nunca se devuelven las reglas del ajeno.
    self.assertEqual(response.status_code, status.HTTP_200_OK)
    self.assertFalse(response.data['require_customer_for_sales'])
    self.assertFalse(response.data['allow_sell_without_stock'])

  def test_user_without_any_membership_is_rejected(self):
    foreign = self._business('Sin membresía', require_customer_for_sales=True)
    stranger = get_user_model().objects.create_user(
      username='sale-rules-stranger', email='sale-rules-stranger@example.com', password='pass1234',
    )
    self._login(stranger, foreign, role=None)

    response = self.client.get(SALE_RULES_URL)

    self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

  # -- el servidor sigue siendo la autoridad ----------------------------------

  def test_server_enforces_rule_for_consumer_final(self):
    business = self._business('Autoridad', require_customer_for_sales=False)
    product = self._product(business)
    self._login(self.cashier, business)
    payload = {'items': [{'product_id': str(product.id), 'quantity': '1'}]}

    self.assertFalse(self.client.get(SALE_RULES_URL).data['require_customer_for_sales'])
    created = self.client.post(reverse('sales:sale-list'), payload, format='json')
    self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.data)
    self.assertIsNone(Sale.objects.get(business=business).customer_id)

    cs = CommercialSettings.objects.for_business(business)
    cs.require_customer_for_sales = True
    cs.save()

    self.assertTrue(self.client.get(SALE_RULES_URL).data['require_customer_for_sales'])
    rejected = self.client.post(reverse('sales:sale-list'), payload, format='json')
    self.assertEqual(rejected.status_code, status.HTTP_400_BAD_REQUEST)
    self.assertEqual(rejected.data['error']['code'], 'CUSTOMER_REQUIRED')
    self.assertEqual(Sale.objects.filter(business=business).count(), 1)
