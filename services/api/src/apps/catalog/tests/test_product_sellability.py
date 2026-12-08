"""
IMP-1 — un producto inactivo o con precio pendiente no entra en ninguna venta nueva.

Run with: python manage.py test apps.catalog.tests.test_product_sellability

HTTP real de cada vía que crea ventas o documentos de venta. Datos ficticios.
"""
import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.accounts.models import Membership
from apps.cash.models import CashSession
from apps.business.models import Business, BusinessPlan, CommercialSettings, Subscription
from apps.catalog.models import Product
from apps.customers.models import Customer
from apps.inventory.services import ensure_stock_record, get_primary_stock_location
from apps.orders.models import Order as RestoOrder
from apps.orders.models import OrderDraft, OrderDraftItem
from apps.orders.models import OrderItem as RestoOrderItem
from apps.sales.models import Order, OrderItem, Sale, SaleItem
# Importado como módulo: no re-ejecutar sus clases dentro de esta suite.
from apps.sales.tests import test_pos_offline_bootstrap as pos

POS_SALES = '/api/v1/pos/sales/'


def _stock(business, product, quantity='20'):
  stock = ensure_stock_record(business, product, location=get_primary_stock_location(business))
  stock.quantity = Decimal(quantity)
  stock.save(update_fields=['quantity', 'updated_at'])


def _pending(business, name='Látex pendiente', sku='0001.PEND'):
  return Product.objects.create(
    business=business, name=name, sku=sku, is_active=False, price_pending=True, cost_pending=True,
  )


class PendingPriceInvariantTests(TestCase):

  def test_database_rejects_active_product_with_pending_price(self):
    business = Business.objects.create(name=f'Inv {uuid.uuid4().hex[:6]}')
    with self.assertRaises(IntegrityError), transaction.atomic():
      Product.objects.create(business=business, name='X', is_active=True, price_pending=True)
    product = _pending(business)
    product.is_active = True
    with self.assertRaises(IntegrityError), transaction.atomic():
      product.save(update_fields=['is_active'])


class ProductActivationApiTests(APITestCase):

  def setUp(self):
    self.business = Business.objects.create(name=f'Activ {uuid.uuid4().hex[:6]}')
    Subscription.objects.create(business=self.business, plan='starter', status='active')
    user = get_user_model().objects.create_user(username='act', email='act@example.com', password='pass1234')
    Membership.objects.create(user=user, business=self.business, role='owner')
    self.client.force_authenticate(user=user)
    self.client.cookies['bid'] = str(self.business.id)
    self.product = _pending(self.business)
    self.url = reverse('catalog:product-detail', args=[self.product.pk])

  def test_activation_without_price_is_rejected_and_nothing_changes(self):
    response = self.client.patch(self.url, {'is_active': True}, format='json')
    self.assertEqual(response.status_code, 400, response.data)
    self.assertIn('is_active', response.data)
    self.product.refresh_from_db()
    self.assertFalse(self.product.is_active)
    self.assertTrue(self.product.price_pending)

  def test_other_edits_keep_the_pending_state(self):
    response = self.client.patch(self.url, {'name': 'Látex renombrado'}, format='json')
    self.assertEqual(response.status_code, 200, response.data)
    self.assertTrue(response.data['price_pending'])
    self.assertTrue(response.data['cost_pending'])
    self.assertFalse(response.data['is_active'])

  def test_loading_price_clears_pending_and_allows_activation(self):
    response = self.client.patch(self.url, {'price': '1500.00', 'is_active': True}, format='json')
    self.assertEqual(response.status_code, 200, response.data)
    self.product.refresh_from_db()
    self.assertEqual((self.product.price, self.product.price_pending, self.product.is_active), (Decimal('1500.00'), False, True))
    self.assertTrue(self.product.cost_pending)  # el costo sigue pendiente hasta cargarlo
    response = self.client.patch(self.url, {'cost': '900.00'}, format='json')
    self.assertEqual(response.status_code, 200, response.data)
    self.product.refresh_from_db()
    self.assertFalse(self.product.cost_pending)

  def test_form_resubmitting_the_zero_placeholder_keeps_it_pending(self):
    # El formulario web reenvía precio y costo en cada edición.
    response = self.client.patch(self.url, {'name': 'Látex corregido', 'price': '0.00', 'cost': '0.00', 'stock_min': '0'}, format='json')
    self.assertEqual(response.status_code, 200, response.data)
    self.assertTrue(response.data['price_pending'])
    self.assertTrue(response.data['cost_pending'])
    response = self.client.patch(self.url, {'price': '0', 'is_active': True}, format='json')
    self.assertEqual(response.status_code, 400, response.data)
    self.product.refresh_from_db()
    self.assertEqual((self.product.name, self.product.is_active, self.product.price_pending), ('Látex corregido', False, True))

  def test_flags_are_read_only(self):
    response = self.client.patch(self.url, {'price_pending': False, 'is_active': True}, format='json')
    self.assertEqual(response.status_code, 400, response.data)
    self.product.refresh_from_db()
    self.assertTrue(self.product.price_pending)


class GestionSaleAndOrderTests(APITestCase):

  def setUp(self):
    self.business = Business.objects.create(name=f'Venta {uuid.uuid4().hex[:6]}')
    Subscription.objects.create(business=self.business, plan='starter', status='active')
    settings = CommercialSettings.objects.for_business(self.business)
    settings.block_sales_if_no_open_cash_session = False
    settings.save()
    user = get_user_model().objects.create_user(username='vend', email='vend@example.com', password='pass1234')
    Membership.objects.create(user=user, business=self.business, role='owner')
    self.client.force_authenticate(user=user)
    self.client.cookies['bid'] = str(self.business.id)
    self.ok = Product.objects.create(business=self.business, name='Rodillo', price=Decimal('100'))
    self.pending = _pending(self.business)
    self.inactive = Product.objects.create(business=self.business, name='Viejo', price=Decimal('50'), is_active=False)
    for product in (self.ok, self.pending, self.inactive):
      _stock(self.business, product)

  def _sale(self, product):
    return self.client.post(reverse('sales:sale-list'), {
      'payment_method': 'cash',
      'items': [{'product_id': str(self.ok.pk), 'quantity': '1'}, {'product_id': str(product.pk), 'quantity': '1', 'unit_price': '10.00'}],
    }, format='json')

  def test_sale_with_pending_or_inactive_product_is_rejected_without_writes(self):
    for product in (self.pending, self.inactive):
      with self.subTest(product=product.name):
        response = self._sale(product)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['error']['code'], 'PRODUCT_NOT_SELLABLE')
        self.assertEqual(response.data['error']['product_id'], str(product.pk))
    self.assertFalse(Sale.objects.filter(business=self.business).exists())
    self.assertEqual(ensure_stock_record(self.business, self.ok).quantity, Decimal('20.00'))

  def test_existing_sale_stays_readable_and_cancellable_after_deactivation(self):
    response = self.client.post(reverse('sales:sale-list'), {
      'payment_method': 'cash', 'items': [{'product_id': str(self.ok.pk), 'quantity': '2'}],
    }, format='json')
    self.assertEqual(response.status_code, 201, response.data)
    sale_id = response.data['id']
    Product.objects.filter(pk=self.ok.pk).update(is_active=False)
    self.assertEqual(self.client.get(reverse('sales:sale-detail', args=[sale_id])).status_code, 200)
    cancel = self.client.post(reverse('sales:sale-cancel', args=[sale_id]), {'reason': 'Error ficticio'}, format='json')
    self.assertEqual(cancel.status_code, 200, cancel.data)
    self.assertEqual(ensure_stock_record(self.business, self.ok).quantity, Decimal('20.00'))

  def test_new_sales_order_with_pending_product_is_rejected(self):
    customer = Customer.objects.create(business=self.business, name='Cliente ficticio')
    response = self.client.post('/api/v1/sales/orders/', {
      'customer': str(customer.pk),
      'items': [{'product_id': str(self.pending.pk), 'quantity': '1', 'unit_price': '10'}],
    }, format='json')
    self.assertEqual(response.status_code, 400, response.data)
    self.assertIn('PRODUCT_NOT_SELLABLE', str(response.data))
    self.assertFalse(Order.objects.filter(business=self.business).exists())


class PosOnlineAndOfflineSyncTests(TestCase):
  """Caja en línea y sincronización offline usan el mismo POST con client_order_id."""

  def setUp(self):
    suffix = uuid.uuid4().hex[:6]
    self.business = pos._make_business(name=f'Pinturería IMP1 {suffix}', service='gestion')
    Subscription.objects.create(business=self.business, plan='pro', status='active')
    commercial = CommercialSettings.objects.for_business(self.business)
    commercial.block_sales_if_no_open_cash_session = False
    commercial.require_customer_for_sales = False
    commercial.save()
    self.client = pos._employee_client(pos._make_employee(self.business, code=f'CAJA-{suffix}'), self.business)
    self.membrana = pos._make_product(self.business, name='Membrana', price='1000.00')
    self.pending = _pending(self.business)
    for product in (self.membrana, self.pending):
      _stock(self.business, product)

  def _body(self, product, key):
    return {
      'client_order_id': key,
      'items': [{'product_id': str(product.pk), 'quantity': '1'}],
      'payments': [{'method': 'cash', 'amount': str(product.price) if product.price else '100.00'}],
      'source': 'pos_offline',
    }

  def test_new_offline_sale_with_pending_product_is_rejected(self):
    response = self.client.post(POS_SALES, self._body(self.pending, str(uuid.uuid4())), format='json')
    self.assertEqual(response.status_code, 400, response.data)
    self.assertIn('PRODUCT_NOT_SELLABLE', str(response.data))
    self.assertFalse(Sale.objects.filter(business=self.business).exists())

  def test_retry_of_registered_sale_is_recognized_after_deactivation(self):
    key = str(uuid.uuid4())
    created = self.client.post(POS_SALES, self._body(self.membrana, key), format='json')
    self.assertEqual(created.status_code, 201, created.data)
    Product.objects.filter(pk=self.membrana.pk).update(is_active=False)
    items_before = SaleItem.objects.filter(sale__business=self.business).count()

    retry = self.client.post(POS_SALES, self._body(self.membrana, key), format='json')
    self.assertEqual(retry.status_code, 200, retry.data)
    self.assertTrue(retry.data['duplicate'])
    self.assertEqual(SaleItem.objects.filter(sale__business=self.business).count(), items_before)

    # Una venta nueva (otra clave) con el mismo producto ya no entra.
    fresh = self.client.post(POS_SALES, self._body(self.membrana, str(uuid.uuid4())), format='json')
    self.assertEqual(fresh.status_code, 400, fresh.data)
    self.assertIn('PRODUCT_NOT_SELLABLE', str(fresh.data))


class OrdersModuleTests(APITestCase):
  """Módulo de pedidos (mostrador y app): mismo criterio al agregar renglones."""

  def setUp(self):
    self.business = Business.objects.create(name=f'Resto {uuid.uuid4().hex[:6]}', default_service='restaurante')
    Subscription.objects.create(business=self.business, plan=BusinessPlan.PLUS, service='restaurante', status='active')
    settings = CommercialSettings.objects.for_business(self.business)
    settings.block_sales_if_no_open_cash_session = False
    settings.save()
    user = get_user_model().objects.create_user(username='resto', email='resto@example.com', password='pass1234')
    Membership.objects.create(user=user, business=self.business, role='owner')
    self.client.force_authenticate(user=user)
    self.client.cookies['bid'] = str(self.business.id)
    self.pending = _pending(self.business, name='Café pendiente', sku='CAF-P')
    _stock(self.business, self.pending)

  def test_counter_order_rejects_pending_product(self):
    response = self.client.post(reverse('orders:order-counter-create'), {
      'items': [{'product_id': str(self.pending.pk), 'quantity': '1'}],
      'customer_name': 'Mostrador',
    }, format='json')
    self.assertEqual(response.status_code, 400, response.data)
    self.assertIn('precio pendiente', str(response.data))
    self.assertFalse(RestoOrder.objects.filter(business=self.business).exists())

  def test_app_order_rejects_pending_product(self):
    response = self.client.post(reverse('orders:order-list'), {
      'channel': RestoOrder.Channel.PICKUP,
      'customer_name': 'Mostrador',
      'items': [{'product_id': str(self.pending.pk), 'quantity': '1'}],
    }, format='json')
    self.assertEqual(response.status_code, 400, response.data)
    self.assertFalse(RestoOrder.objects.filter(business=self.business).exists())


class PreexistingDocumentsTests(APITestCase):
  """Documentos creados antes de que el producto dejara de ser vendible.

  Compromiso que se conserva: lo ya confirmado (sales.Order CONFIRMED con
  reserva; orden del módulo de pedidos ya abierta). Revalidación: al pasar de
  borrador a compromiso (confirmar un sales.Order DRAFT, confirmar un
  OrderDraft del módulo de pedidos).
  """

  service = 'gestion'

  def setUp(self):
    if self.service == 'restaurante':
      self.business = Business.objects.create(name=f'Hist {uuid.uuid4().hex[:6]}', default_service='restaurante')
      Subscription.objects.create(business=self.business, plan=BusinessPlan.PLUS, service='restaurante', status='active')
    else:
      self.business = Business.objects.create(name=f'Hist {uuid.uuid4().hex[:6]}')
      Subscription.objects.create(business=self.business, plan='starter', status='active')
    settings = CommercialSettings.objects.for_business(self.business)
    settings.block_sales_if_no_open_cash_session = False
    settings.allow_sell_without_stock = False
    settings.save()
    user = self.user = get_user_model().objects.create_user(username='hist', email='hist@example.com', password='pass1234')
    Membership.objects.create(user=user, business=self.business, role='owner')
    self.client.force_authenticate(user=user)
    self.client.cookies['bid'] = str(self.business.id)
    self.customer = Customer.objects.create(business=self.business, name='Cliente ficticio')
    self.product = Product.objects.create(business=self.business, name='Látex ficticio', sku='LTX-1', price=Decimal('100'))
    _stock(self.business, self.product, '10')

  def _stock_row(self):
    return ensure_stock_record(self.business, self.product)

  def _sales_order(self, status):
    order = Order.objects.create(business=self.business, number=f'O-{uuid.uuid4().hex[:6]}', customer=self.customer, status=status)
    OrderItem.objects.create(
      order=order, product=self.product, name_snapshot=self.product.name, unit_price=Decimal('100'),
      quantity=Decimal('2'), subtotal=Decimal('200'),
    )
    return order

  def _deactivate(self, *, pending):
    Product.objects.filter(pk=self.product.pk).update(is_active=False, price_pending=pending)

  def test_confirmed_order_keeps_its_commitment_after_deactivation(self):
    order = self._sales_order(Order.Status.DRAFT)
    response = self.client.post(f'/api/v1/sales/orders/{order.pk}/confirm/')
    self.assertEqual(response.status_code, 200, response.data)
    self.assertEqual(self._stock_row().reserved_quantity, Decimal('2.00'))

    self._deactivate(pending=True)  # luego queda inactivo y con precio pendiente
    # (El cobro de sales.Order, add_payment, exige el permiso collect_payment,
    # que no existe en el RBAC: 403 para todos, preexistente. El cobro de una
    # orden existente se prueba en el módulo de pedidos, abajo.)
    response = self.client.post(f'/api/v1/sales/orders/{order.pk}/deliver/')
    self.assertEqual(response.status_code, 200, response.data)
    order.refresh_from_db()
    self.assertEqual(order.status, Order.Status.DELIVERED)
    stock = self._stock_row()
    self.assertEqual((stock.quantity, stock.reserved_quantity), (Decimal('8.00'), Decimal('0.00')))

  def test_old_draft_with_now_unsellable_product_is_revalidated_on_confirm(self):
    for pending in (False, True):
      with self.subTest(pending=pending):
        Product.objects.filter(pk=self.product.pk).update(is_active=True, price_pending=False)
        order = self._sales_order(Order.Status.DRAFT)
        self._deactivate(pending=pending)
        response = self.client.post(f'/api/v1/sales/orders/{order.pk}/confirm/')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['code'], 'PRODUCT_NOT_SELLABLE')
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.DRAFT)
        self.assertEqual(self._stock_row().reserved_quantity, Decimal('0.00'))
        # El borrador sigue consultable y cancelable.
        self.assertEqual(self.client.get(f'/api/v1/sales/orders/{order.pk}/').status_code, 200)
        self.assertEqual(self.client.post(f'/api/v1/sales/orders/{order.pk}/cancel/').status_code, 200)

  def test_old_draft_confirms_again_once_the_product_is_sellable(self):
    order = self._sales_order(Order.Status.DRAFT)
    self._deactivate(pending=True)
    self.assertEqual(self.client.post(f'/api/v1/sales/orders/{order.pk}/confirm/').status_code, 400)
    response = self.client.patch(reverse('catalog:product-detail', args=[self.product.pk]), {'price': '120.00', 'is_active': True}, format='json')
    self.assertEqual(response.status_code, 200, response.data)
    response = self.client.post(f'/api/v1/sales/orders/{order.pk}/confirm/')
    self.assertEqual(response.status_code, 200, response.data)
    # El pedido conserva el precio pactado en su renglón (100), no el nuevo.
    self.assertEqual(order.items.get().unit_price, Decimal('100.00'))



class PreexistingRestoDocumentsTests(PreexistingDocumentsTests):
  service = 'restaurante'

  # Las pruebas de sales.Order se heredan pero no aplican a este negocio.
  test_confirmed_order_keeps_its_commitment_after_deactivation = None
  test_old_draft_with_now_unsellable_product_is_revalidated_on_confirm = None
  test_old_draft_confirms_again_once_the_product_is_sellable = None

  def test_open_resto_order_still_checks_out_but_old_resto_draft_is_revalidated(self):
    open_order = RestoOrder.objects.create(business=self.business, number=1, total_amount=Decimal('100'))
    RestoOrderItem.objects.create(order=open_order, product=self.product, name=self.product.name, quantity=Decimal('1'), unit_price=Decimal('100'), total_price=Decimal('100'))
    draft = OrderDraft.objects.create(business=self.business, channel=RestoOrder.Channel.PICKUP, items_count=1, total_amount=Decimal('100'))
    OrderDraftItem.objects.create(draft=draft, product=self.product, name=self.product.name, quantity=Decimal('1'), unit_price=Decimal('100'), total_price=Decimal('100'))
    self._deactivate(pending=False)

    response = self.client.post(reverse('orders:order-create-sale', args=[open_order.pk]), {'payment_method': Sale.PaymentMethod.CASH}, format='json')
    self.assertEqual(response.status_code, 200, response.data)
    open_order.refresh_from_db()
    self.assertIsNotNone(open_order.sale_id)
    session = CashSession.objects.create(business=self.business, opened_by=self.user, opening_cash_amount=Decimal('0'))
    response = self.client.post(reverse('orders:order-pay', args=[open_order.pk]), {
      'cash_session_id': str(session.pk),
      'payments': [{'method': 'cash', 'amount': str(open_order.sale.total), 'reference': ''}],
    }, format='json')
    self.assertEqual(response.status_code, 200, response.data)
    open_order.refresh_from_db()
    self.assertEqual(open_order.status, RestoOrder.Status.PAID)
    self.assertEqual(self._stock_row().quantity, Decimal('9.00'))

    response = self.client.post(reverse('orders:order-draft-confirm', args=[draft.pk]), {}, format='json')
    self.assertEqual(response.status_code, 400, response.data)
    self.assertIn('inactivo', str(response.data))
    draft.refresh_from_db()
    self.assertEqual(draft.status, OrderDraft.Status.EDITING)


class PendingCostInValuationTests(APITestCase):
  """Un costo/precio pendiente no se presenta como 0 confirmado ni da un margen completo."""

  def setUp(self):
    self.business = Business.objects.create(name=f'Val {uuid.uuid4().hex[:6]}')
    Subscription.objects.create(business=self.business, plan='starter', status='active')
    user = get_user_model().objects.create_user(username='val', email='val@example.com', password='pass1234')
    Membership.objects.create(user=user, business=self.business, role='owner')
    self.client.force_authenticate(user=user)
    self.client.cookies['bid'] = str(self.business.id)

  def _row(self, data, product):
    return next(item for item in data['items'] if item['product_id'] == str(product.pk))

  def test_pending_values_are_flagged_and_margin_is_not_computed(self):
    pending = _pending(self.business, name='Importado pendiente', sku='IMP-1')
    priced_cost_pending = _pending(self.business, name='Con precio, costo pendiente', sku='IMP-2')
    Product.objects.filter(pk=priced_cost_pending.pk).update(price=Decimal('200'), price_pending=False)
    complete = Product.objects.create(business=self.business, name='Completo', sku='OK-1', price=Decimal('200'), cost=Decimal('120'))
    zero_cost_no_stock = Product.objects.create(business=self.business, name='Costo cero sin stock', sku='OK-2', price=Decimal('50'))
    for product in (pending, priced_cost_pending, complete):
      _stock(self.business, product, '3')

    response = self.client.get('/api/v1/inventory/valuation/', {'active': 'all', 'limit': 100})
    self.assertEqual(response.status_code, 200, response.data)
    data = response.data

    row = self._row(data, pending)
    self.assertEqual((row['missing_price'], row['missing_cost'], row['margin_pct']), (True, True, None))
    row = self._row(data, priced_cost_pending)
    # Con precio cargado y costo pendiente: sin margen (sería 100 % con costo 0).
    self.assertEqual((row['missing_price'], row['missing_cost'], row['margin_pct']), (False, True, None))
    row = self._row(data, complete)
    self.assertEqual((row['missing_price'], row['missing_cost'], row['margin_pct']), (False, False, '0.4000'))
    # Regla previa intacta para un costo 0 manual sin existencias.
    row = self._row(data, zero_cost_no_stock)
    self.assertEqual((row['missing_cost'], row['margin_pct']), (False, '1.0000'))
    self.assertEqual(data['anomalies']['missing_cost_items_count'], 2)
    self.assertEqual(data['anomalies']['missing_price_items_count'], 1)


class ZeroPriceDraftLineTests(PreexistingDocumentsTests):
  """Borrador anterior con renglón en 0 tomado de un producto con precio pendiente.

  El 0 del renglón no es un precio acordado si el producto tenía el precio
  pendiente cuando se cargó el renglón: al confirmar, ese renglón necesita
  revisión (no se reemplaza por el precio actual). Un 0 cargado con el
  precio ya aprobado es un acuerdo explícito y se conserva.
  """

  # Las pruebas heredadas ya corren en la clase base.
  test_confirmed_order_keeps_its_commitment_after_deactivation = None
  test_old_draft_with_now_unsellable_product_is_revalidated_on_confirm = None
  test_old_draft_confirms_again_once_the_product_is_sellable = None
  test_open_resto_order_still_checks_out_but_old_resto_draft_is_revalidated = None

  def _pending_draft(self):
    Product.objects.filter(pk=self.product.pk).update(is_active=False, price_pending=True, price=Decimal('0'))
    order = Order.objects.create(business=self.business, number=f'O-{uuid.uuid4().hex[:6]}', customer=self.customer, status=Order.Status.DRAFT)
    item = OrderItem.objects.create(
      order=order, product=self.product, name_snapshot=self.product.name, unit_price=Decimal('0'),
      quantity=Decimal('2'), subtotal=Decimal('0'),
    )
    return order, item

  def _approve_price(self, price='1500.00'):
    response = self.client.patch(reverse('catalog:product-detail', args=[self.product.pk]), {'price': price, 'is_active': True}, format='json')
    self.assertEqual(response.status_code, 200, response.data)

  def test_zero_from_pending_price_needs_review_and_is_not_replaced(self):
    order, item = self._pending_draft()
    self._approve_price()
    response = self.client.post(f'/api/v1/sales/orders/{order.pk}/confirm/')
    self.assertEqual(response.status_code, 400, response.data)
    self.assertEqual(response.data['code'], 'ORDER_PRICE_NEEDS_REVIEW')
    self.assertEqual(response.data['item_ids'], [str(item.pk)])
    order.refresh_from_db()
    item.refresh_from_db()
    self.assertEqual(order.status, Order.Status.DRAFT)
    self.assertEqual(item.unit_price, Decimal('0.00'))  # no se reemplaza por el precio actual
    self.assertEqual(self._stock_row().reserved_quantity, Decimal('0.00'))

  def test_explicit_acceptance_keeps_the_zero_and_is_recorded(self):
    order, item = self._pending_draft()
    self._approve_price()
    response = self.client.post(f'/api/v1/sales/orders/{order.pk}/confirm/', {'accept_zero_price_item_ids': [str(item.pk)]}, format='json')
    self.assertEqual(response.status_code, 200, response.data)
    item.refresh_from_db()
    self.assertEqual(item.unit_price, Decimal('0.00'))
    entry = order.history.get(action='confirmed')
    self.assertEqual(entry.payload.get('accepted_zero_price_item_ids'), [str(item.pk)])

  def test_zero_agreed_after_price_approval_is_kept(self):
    self._approve_price()
    order = Order.objects.create(business=self.business, number=f'O-{uuid.uuid4().hex[:6]}', customer=self.customer, status=Order.Status.DRAFT)
    OrderItem.objects.create(order=order, product=self.product, name_snapshot=self.product.name, unit_price=Decimal('0'), quantity=Decimal('1'), subtotal=Decimal('0'))
    response = self.client.post(f'/api/v1/sales/orders/{order.pk}/confirm/')
    self.assertEqual(response.status_code, 200, response.data)

  def test_product_never_pending_keeps_zero_lines(self):
    order = self._sales_order(Order.Status.DRAFT)
    OrderItem.objects.filter(order=order).update(unit_price=Decimal('0'), subtotal=Decimal('0'))
    response = self.client.post(f'/api/v1/sales/orders/{order.pk}/confirm/')
    self.assertEqual(response.status_code, 200, response.data)

  def test_already_confirmed_order_is_not_touched(self):
    order, item = self._pending_draft()
    Order.objects.filter(pk=order.pk).update(status=Order.Status.CONFIRMED)
    self._approve_price()
    response = self.client.post(f'/api/v1/sales/orders/{order.pk}/deliver/')
    self.assertEqual(response.status_code, 200, response.data)
    item.refresh_from_db()
    self.assertEqual(item.unit_price, Decimal('0.00'))

  def test_sales_order_line_saved_after_approval_still_needs_review(self):
    order, item = self._pending_draft()
    self._approve_price()
    item.quantity = Decimal('3')
    item.save()  # mueve updated_at: no es una aprobación del 0
    response = self.client.post(f'/api/v1/sales/orders/{order.pk}/confirm/')
    self.assertEqual(response.status_code, 400, response.data)
    self.assertEqual(response.data['code'], 'ORDER_PRICE_NEEDS_REVIEW')


class ZeroPriceRestoDraftLineTests(PreexistingRestoDocumentsTests):
  test_open_resto_order_still_checks_out_but_old_resto_draft_is_revalidated = None

  def _draft(self):
    Product.objects.filter(pk=self.product.pk).update(is_active=False, price_pending=True, price=Decimal('0'))
    draft = OrderDraft.objects.create(business=self.business, channel=RestoOrder.Channel.PICKUP, items_count=1, total_amount=Decimal('0'))
    item = OrderDraftItem.objects.create(draft=draft, product=self.product, name=self.product.name, quantity=Decimal('1'), unit_price=Decimal('0'), total_price=Decimal('0'))
    response = self.client.patch(reverse('catalog:product-detail', args=[self.product.pk]), {'price': '900.00', 'is_active': True}, format='json')
    self.assertEqual(response.status_code, 200, response.data)
    return draft, item

  def test_resto_draft_zero_from_pending_needs_review(self):
    draft, item = self._draft()
    response = self.client.post(reverse('orders:order-draft-confirm', args=[draft.pk]), {}, format='json')
    self.assertEqual(response.status_code, 400, response.data)
    self.assertIn('ORDER_PRICE_NEEDS_REVIEW', str(response.data))
    draft.refresh_from_db()
    self.assertEqual(draft.status, OrderDraft.Status.EDITING)
    response = self.client.post(reverse('orders:order-draft-confirm', args=[draft.pk]), {'accept_zero_price_item_ids': [str(item.pk)]}, format='json')
    self.assertEqual(response.status_code, 201, response.data)
    self.assertEqual(RestoOrder.objects.get(pk=response.data['id']).items.get().unit_price, Decimal('0.00'))

  def _edit_line(self, draft, item, data):
    # Misma lógica de edición que OrderDraftItemDetailView.patch. La vista
    # responde 500 desde antes de IMP-1 (devuelve la instancia, P17); no se
    # usa desde la web, así que se ejercita su serializer.
    from apps.orders.serializers import OrderDraftItemUpdateSerializer
    serializer = OrderDraftItemUpdateSerializer(
      instance=item, data=data, partial=True,
      context={'draft': draft, 'business': self.business, 'request': None},
    )
    serializer.is_valid(raise_exception=True)
    serializer.save()

  def test_editing_quantity_or_note_after_approval_is_not_acceptance(self):
    draft, item = self._draft()
    self._edit_line(draft, item, {'quantity': '3', 'note': 'sin bolsa'})
    response = self.client.post(reverse('orders:order-draft-confirm', args=[draft.pk]), {}, format='json')
    self.assertEqual(response.status_code, 400, response.data)
    self.assertIn('ORDER_PRICE_NEEDS_REVIEW', str(response.data))

  def test_form_resending_zero_unit_price_is_not_acceptance(self):
    draft, item = self._draft()
    self._edit_line(draft, item, {'quantity': '1', 'unit_price': '0', 'note': ''})
    response = self.client.post(reverse('orders:order-draft-confirm', args=[draft.pk]), {}, format='json')
    self.assertEqual(response.status_code, 400, response.data)
    item.refresh_from_db()
    self.assertEqual(item.unit_price, Decimal('0.00'))

