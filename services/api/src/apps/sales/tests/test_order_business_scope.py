"""
Aislamiento entre negocios en las relaciones de un pedido (sales.Order).

Run with: python manage.py test apps.sales.tests.test_order_business_scope

Al crear (POST) o editar (PUT y PATCH parcial) un pedido, cliente,
presupuesto y venta deben pertenecer al negocio autorizado de la solicitud
(X-Business-ID + membresía). Con dos negocios ficticios:

- relaciones propias: se aceptan;
- relaciones de otro negocio: 400, sin crear ni modificar pedidos, ítems,
  historial, numeración, stock ni reservas, en ninguno de los dos negocios;
- el error no revela nada del objeto ajeno: es idéntico, salvo el id que
  envió el cliente, al de un id inexistente.

Login real (cookie JWT), datos ficticios.
"""
import json
import uuid
from decimal import Decimal

from django.test import TestCase, override_settings

from apps.inventory.models import ProductStock, StockMovement
from apps.sales.models import Order, OrderHistory, OrderItem, OrderSequence, Quote, Sale
from apps.sales.tests.test_order_http_transitions import LOCMEM, _login, _member, _scenario

ORDERS = '/api/v1/sales/orders/'
SECRET_NAME = 'Cliente ajeno con dato sensible'


def _quote(s, number='P-000001'):
    return Quote.objects.create(business=s.business, number=number, customer=s.customer, customer_name=s.customer.name)


def _sale(s):
    return Sale.objects.create(business=s.business, number=Sale.objects.filter(business=s.business).count() + 1)


def _state():
    """Foto de todo lo que un rechazo no debe tocar, en todos los negocios."""
    return {
        'orders': sorted(
            (str(o['id']), str(o['business_id']), str(o['customer_id']), str(o['quote_id']), str(o['sale_id']),
             o['status'], str(o['total']), str(o['updated_at']))
            for o in Order.objects.values('id', 'business_id', 'customer_id', 'quote_id', 'sale_id', 'status', 'total', 'updated_at')
        ),
        'items': sorted(
            (str(i['id']), str(i['quantity']), str(i['reserved_quantity']), str(i['delivered_quantity']))
            for i in OrderItem.objects.values('id', 'quantity', 'reserved_quantity', 'delivered_quantity')
        ),
        'history': OrderHistory.objects.count(),
        'sequences': sorted((str(x['business_id']), x['last_number']) for x in OrderSequence.objects.values('business_id', 'last_number')),
        'stock': sorted(
            (str(p['product_id']), str(p['location_id']), str(p['quantity']), str(p['reserved_quantity']))
            for p in ProductStock.objects.values('product_id', 'location_id', 'quantity', 'reserved_quantity')
        ),
        'movements': StockMovement.objects.count(),
    }


def _error_text(response, *ids):
    """Cuerpo del error con los ids enviados reemplazados, para compararlo."""
    text = json.dumps(response.json(), sort_keys=True, ensure_ascii=False)
    for value in ids:
        text = text.replace(str(value), '<id>')
    return text


@override_settings(CACHES=LOCMEM)
class OrderBusinessScopeTests(TestCase):

    def setUp(self):
        self.a = _scenario()
        self.b = _scenario()
        self.b.customer.name = SECRET_NAME
        self.b.customer.save(update_fields=['name'])
        self.quote_a, self.quote_b = _quote(self.a), _quote(self.b)
        self.sale_a, self.sale_b = _sale(self.a), _sale(self.b)
        self.owner_a = _member(self.a, 'owner')
        self.client_a = _login(self.owner_a, self.a.business)
        # Pedido existente de A, con reserva de stock (confirmado), para las ediciones.
        created = self._post({'customer': str(self.a.customer.pk), 'items': [self._item(self.a)]})
        self.assertEqual(created.status_code, 201, created.content)
        self.order_a = Order.objects.get(business=self.a.business)
        confirm = self.client_a.post(f'{ORDERS}{self.order_a.pk}/confirm/', {}, format='json')
        self.assertEqual(confirm.status_code, 200, confirm.content)

    def _item(self, s):
        return {'product_id': str(s.A.pk), 'quantity': 2}

    def _post(self, payload):
        return self.client_a.post(ORDERS, payload, format='json')

    def _patch(self, payload):
        return self.client_a.patch(f'{ORDERS}{self.order_a.pk}/', payload, format='json')

    def _assert_rejected(self, response, field, sent_id, before):
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn(field, response.json())
        body = response.content.decode()
        self.assertNotIn(SECRET_NAME, body)
        self.assertNotIn(str(self.b.business.pk) + '"', body)
        self.assertNotIn(self.b.business.name, body)
        self.assertEqual(_state(), before)

    # ── Creación ─────────────────────────────────────────────────────────────

    def test_create_with_own_customer_and_quote_is_allowed(self):
        response = self._post({
            'customer': str(self.a.customer.pk), 'quote': str(self.quote_a.pk), 'items': [self._item(self.a)],
        })
        self.assertEqual(response.status_code, 201, response.content)
        order = Order.objects.filter(business=self.a.business).order_by('-created_at').first()
        self.assertEqual((order.customer_id, order.quote_id), (self.a.customer.pk, self.quote_a.pk))

    def test_create_with_foreign_customer_is_rejected_without_side_effects(self):
        before = _state()
        response = self._post({'customer': str(self.b.customer.pk), 'items': [self._item(self.a)]})
        self._assert_rejected(response, 'customer', self.b.customer.pk, before)

    def test_create_with_foreign_quote_is_rejected_without_side_effects(self):
        before = _state()
        response = self._post({
            'customer': str(self.a.customer.pk), 'quote': str(self.quote_b.pk), 'items': [self._item(self.a)],
        })
        self._assert_rejected(response, 'quote', self.quote_b.pk, before)

    def test_foreign_id_error_is_identical_to_nonexistent_id(self):
        missing = uuid.uuid4()
        foreign = self._post({'customer': str(self.b.customer.pk), 'items': [self._item(self.a)]})
        absent = self._post({'customer': str(missing), 'items': [self._item(self.a)]})
        self.assertEqual(foreign.status_code, absent.status_code)
        self.assertEqual(_error_text(foreign, self.b.customer.pk), _error_text(absent, missing))
        foreign_q = self._post({'customer': str(self.a.customer.pk), 'quote': str(self.quote_b.pk), 'items': [self._item(self.a)]})
        absent_q = self._post({'customer': str(self.a.customer.pk), 'quote': str(missing), 'items': [self._item(self.a)]})
        self.assertEqual(_error_text(foreign_q, self.quote_b.pk), _error_text(absent_q, missing))

    # ── Edición: PATCH parcial y PUT ─────────────────────────────────────────

    def test_patch_with_own_relations_is_allowed(self):
        # Cliente y presupuesto propios se editan. La venta no: ver pruebas de
        # `sale` de solo lectura más abajo.
        other_customer = type(self.a.customer).objects.create(business=self.a.business, name='Otro cliente propio')
        response = self._patch({'customer': str(other_customer.pk), 'quote': str(self.quote_a.pk)})
        self.assertEqual(response.status_code, 200, response.content)
        self.order_a.refresh_from_db()
        self.assertEqual(
            (self.order_a.customer_id, self.order_a.quote_id, self.order_a.sale_id),
            (other_customer.pk, self.quote_a.pk, None),
        )

    def test_patch_with_foreign_customer_is_rejected_without_side_effects(self):
        before = _state()
        self._assert_rejected(self._patch({'customer': str(self.b.customer.pk)}), 'customer', self.b.customer.pk, before)

    def test_patch_with_foreign_quote_is_rejected_without_side_effects(self):
        before = _state()
        self._assert_rejected(self._patch({'quote': str(self.quote_b.pk)}), 'quote', self.quote_b.pk, before)

    def test_patch_with_foreign_sale_is_rejected_without_side_effects(self):
        before = _state()
        self._assert_rejected(self._patch({'sale': str(self.sale_b.pk)}), 'sale', self.sale_b.pk, before)

    # ── `sale` de solo lectura: ninguna asociación manual aparenta una conversión ──

    def test_patch_with_own_sale_is_rejected_without_side_effects(self):
        before = _state()
        response = self._patch({'sale': str(self.sale_a.pk)})
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json(), {'sale': ['La venta de un pedido no se asigna a mano.']})
        self.assertEqual(_state(), before)

    def test_sale_error_is_identical_for_own_foreign_missing_and_null(self):
        bodies = {
            label: self._patch({'sale': value}).json()
            for label, value in (('propia', str(self.sale_a.pk)), ('ajena', str(self.sale_b.pk)),
                                 ('inexistente', str(uuid.uuid4())), ('null', None))
        }
        self.assertEqual(len({json.dumps(b, sort_keys=True) for b in bodies.values()}), 1, bodies)
        self.assertNotIn(str(self.sale_b.pk), json.dumps(bodies['ajena']))

    def test_sale_with_other_valid_fields_changes_nothing(self):
        before = _state()
        response = self._patch({'notes': 'no debe quedar', 'sale': str(self.sale_a.pk)})
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(_state(), before)
        self.order_a.refresh_from_db()
        self.assertNotEqual(self.order_a.notes, 'no debe quedar')

    def test_put_and_create_with_sale_are_rejected(self):
        before = _state()
        put = self.client_a.put(f'{ORDERS}{self.order_a.pk}/', {
            'customer': str(self.a.customer.pk), 'notes': 'x', 'metadata': {}, 'sale': str(self.sale_a.pk),
        }, format='json')
        self.assertEqual(put.status_code, 400, put.content)
        created = self._post({'customer': str(self.a.customer.pk), 'items': [self._item(self.a)], 'sale': str(self.sale_a.pk)})
        self.assertEqual(created.status_code, 400, created.content)
        self.assertIn('sale', created.json())
        self.assertEqual(_state(), before)

    def test_existing_sale_link_is_kept_and_still_readable(self):
        # Un vínculo que ponga el sistema (futura conversión) no se pierde al
        # editar otros campos y se sigue mostrando.
        Order.objects.filter(pk=self.order_a.pk).update(sale=self.sale_a)
        response = self._patch({'notes': 'nota nueva'})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['sale'], str(self.sale_a.pk))
        self.order_a.refresh_from_db()
        self.assertEqual((self.order_a.sale_id, self.order_a.notes), (self.sale_a.pk, 'nota nueva'))

    def test_patch_mixing_valid_field_and_foreign_relation_changes_nothing(self):
        before = _state()
        response = self._patch({'notes': 'cambio que no debe quedar', 'customer': str(self.b.customer.pk)})
        self._assert_rejected(response, 'customer', self.b.customer.pk, before)
        self.order_a.refresh_from_db()
        self.assertNotEqual(self.order_a.notes, 'cambio que no debe quedar')

    def test_put_with_foreign_customer_is_rejected_without_side_effects(self):
        before = _state()
        response = self.client_a.put(f'{ORDERS}{self.order_a.pk}/', {
            'customer': str(self.b.customer.pk), 'notes': 'x', 'metadata': {},
        }, format='json')
        self._assert_rejected(response, 'customer', self.b.customer.pk, before)

    def test_other_business_member_cannot_patch_order(self):
        client_b = _login(_member(self.b, 'owner'), self.b.business)
        before = _state()
        response = client_b.patch(f'{ORDERS}{self.order_a.pk}/', {'customer': str(self.b.customer.pk)}, format='json')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(_state(), before)

    def test_reservation_of_existing_order_is_kept(self):
        item = self.order_a.items.get()
        self.assertEqual(item.reserved_quantity, Decimal('2'))
        stock = ProductStock.objects.get(business=self.a.business, product=self.a.A, location=self.a.local)
        self._patch({'customer': str(self.b.customer.pk)})
        item.refresh_from_db()
        self.assertEqual(item.reserved_quantity, Decimal('2'))
        self.assertEqual(ProductStock.objects.get(pk=stock.pk).reserved_quantity, stock.reserved_quantity)
