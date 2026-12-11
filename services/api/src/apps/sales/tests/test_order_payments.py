"""
Cobro de pedidos: POST /api/v1/sales/orders/{id}/add_payment/.

Run with: python manage.py test apps.sales.tests.test_order_payments

- Autorización: `manage_cash` (mismo permiso que caja) + módulo de caja del
  plan (`gestion.cash`). Permisos efectivos: rol + valores por persona.
- Validaciones: caja abierta del negocio, importe > 0, método válido, pedido
  no cancelado ni ya pagado, pedido del negocio (404), importe no mayor al
  saldo pendiente (también entre cobros simultáneos).
- Idempotencia: header Idempotency-Key obligatorio; la misma clave (doble
  clic, reintento, reenvío) no registra otro pago.
- Cobrar no crea ventas ni movimientos de stock ni toca reservas.

Login real (cookie JWT), datos ficticios. La carrera requiere PostgreSQL.
"""
import threading
import uuid
from decimal import Decimal
from unittest import skipUnless

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings

from apps.accounts.models import Membership
from apps.business.models import Subscription
from apps.cash.models import CashMovement, CashSession
from apps.inventory.models import ProductStock, StockMovement
from apps.sales.models import Order, OrderHistory, OrderPayment, Sale
from apps.sales.tests.test_order_http_transitions import LOCMEM, PASSWORD, _login, _member, _scenario

ORDERS = '/api/v1/sales/orders/'


def _with_cash_plan(s):
    Subscription.objects.filter(business=s.business).update(plan='business')
    return s


def _open_session(s, user):
    return CashSession.objects.create(business=s.business, opened_by=user, status='open')


def _effects(s=None):
    """Todo lo que un cobro rechazado no debe tocar (y lo que uno válido no debe tocar fuera del pago)."""
    return {
        'payments': OrderPayment.objects.count(),
        'movements': CashMovement.objects.count(),
        'payment_history': OrderHistory.objects.filter(action='payment').count(),
        'orders': sorted(
            (str(o['id']), str(o['total_paid']), str(o['pending_balance']), o['payment_status'], o['status'])
            for o in Order.objects.values('id', 'total_paid', 'pending_balance', 'payment_status', 'status')
        ),
        'sales': Sale.objects.count(),
        'stock_movements': StockMovement.objects.count(),
        'stock': sorted(
            (str(p['product_id']), str(p['quantity']), str(p['reserved_quantity']))
            for p in ProductStock.objects.values('product_id', 'quantity', 'reserved_quantity')
        ),
    }


class _Base:

    def _setup_order(self):
        self.s = _with_cash_plan(_scenario())
        self.owner = _member(self.s, 'owner')
        self.client = _login(self.owner, self.s.business)
        created = self.client.post(ORDERS, {
            'customer': str(self.s.customer.pk),
            'items': [{'product_id': str(self.s.A.pk), 'quantity': 2, 'unit_price': '6500.00'}],
        }, format='json')
        assert created.status_code == 201, created.content
        self.order = Order.objects.get(business=self.s.business)
        confirm = self.client.post(f'{ORDERS}{self.order.pk}/confirm/', {}, format='json')
        assert confirm.status_code == 200, confirm.content
        self.session = _open_session(self.s, self.owner)

    def _second_order(self):
        created = self.client.post(ORDERS, {
            'customer': str(self.s.customer.pk),
            'items': [{'product_id': str(self.s.B.pk), 'quantity': 1}],
        }, format='json')
        assert created.status_code == 201, created.content
        other = Order.objects.filter(business=self.s.business).exclude(pk=self.order.pk).order_by('-created_at').first()
        assert self.client.post(f'{ORDERS}{other.pk}/confirm/', {}, format='json').status_code == 200
        return other

    def _pay(self, client, amount, key=None, method='cash', order=None):
        headers = {} if key is False else {'HTTP_IDEMPOTENCY_KEY': key or str(uuid.uuid4())}
        return client.post(
            f'{ORDERS}{(order or self.order).pk}/add_payment/', {'amount': amount, 'method': method}, format='json', **headers,
        )


@override_settings(CACHES=LOCMEM)
class OrderPaymentTests(_Base, TestCase):

    def setUp(self):
        self._setup_order()

    # ── Cobro parcial y completo ─────────────────────────────────────────────

    def test_partial_then_full_payment(self):
        before = _effects()
        r1 = self._pay(self.client, '5000')
        self.assertEqual(r1.status_code, 200, r1.content)
        self.assertEqual(
            (r1.json()['payment_status'], Decimal(r1.json()['total_paid']), Decimal(r1.json()['pending_balance'])),
            ('partial', Decimal('5000'), Decimal('8000')),
        )
        r2 = self._pay(self.client, '8000', method='transfer')
        self.assertEqual(r2.status_code, 200, r2.content)
        body = r2.json()
        self.assertEqual(
            (body['payment_status'], Decimal(body['total_paid']), Decimal(body['pending_balance'])),
            ('paid', Decimal('13000'), Decimal('0')),
        )
        self.assertEqual(sorted(Decimal(p['amount']) for p in body['payments']), [Decimal('5000'), Decimal('8000')])

        after = _effects()
        self.assertEqual(after['payments'], before['payments'] + 2)
        self.assertEqual(after['movements'], before['movements'] + 2)
        movements = CashMovement.objects.filter(session=self.session).order_by('created_at')
        self.assertEqual([(m.movement_type, m.method, m.amount) for m in movements],
                         [('in', 'cash', Decimal('5000')), ('in', 'transfer', Decimal('8000'))])
        # Cobrar no crea ventas, ni movimientos de stock, ni toca stock o reservas.
        for key in ('sales', 'stock_movements', 'stock'):
            self.assertEqual(after[key], before[key], key)

    # ── Saldo pendiente: no se cobra de más ──────────────────────────────────

    def test_exact_balance_is_accepted(self):
        response = self._pay(self.client, '13000.00')
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual((body['payment_status'], Decimal(body['total_paid']), Decimal(body['pending_balance'])),
                         ('paid', Decimal('13000'), Decimal('0')))

    def test_amount_over_balance_is_rejected_without_writing(self):
        before = _effects()
        response = self._pay(self.client, '13000.01')
        self.assertEqual(response.status_code, 400, response.content)
        body = response.json()
        self.assertEqual((body['code'], Decimal(body['pending_balance'])), ('amount_exceeds_balance', Decimal('13000')))
        self.assertEqual(body['error'], 'El importe $13000.01 supera el saldo pendiente $13000.00.')
        self.assertEqual(_effects(), before)

    def test_partial_payment_then_over_remaining_is_rejected(self):
        self.assertEqual(self._pay(self.client, '5000').status_code, 200)
        before = _effects()
        over = self._pay(self.client, '8000.01', method='transfer')
        self.assertEqual((over.status_code, over.json()['code']), (400, 'amount_exceeds_balance'))
        self.assertEqual(Decimal(over.json()['pending_balance']), Decimal('8000'))
        self.assertEqual(_effects(), before)
        rest = self._pay(self.client, '8000', method='transfer')
        self.assertEqual((rest.status_code, rest.json()['payment_status']), (200, 'paid'))

    def test_rejected_overpayment_does_not_consume_the_key(self):
        # El rechazo no deja historial: la misma clave sirve para reintentar
        # con el importe corregido.
        key = str(uuid.uuid4())
        self.assertEqual(self._pay(self.client, '20000', key=key).status_code, 400)
        retry = self._pay(self.client, '13000', key=key)
        self.assertEqual(retry.status_code, 200, retry.content)
        self.assertNotIn('Idempotent-Replayed', retry)

    def test_replay_of_registered_key_after_order_is_paid_returns_previous_result(self):
        first_key, last_key = str(uuid.uuid4()), str(uuid.uuid4())
        self.assertEqual(self._pay(self.client, '5000', key=first_key).status_code, 200)
        self.assertEqual(self._pay(self.client, '8000', key=last_key).status_code, 200)
        before = _effects()
        for key, amount in ((first_key, '5000'), (last_key, '8000')):
            again = self._pay(self.client, amount, key=key)
            self.assertEqual(again.status_code, 200, again.content)
            self.assertEqual(again['Idempotent-Replayed'], 'true')
            self.assertEqual(again.json()['payment_status'], 'paid')
        self.assertEqual(_effects(), before)

    # ── Doble clic / reenvío ─────────────────────────────────────────────────

    def test_same_key_resend_registers_one_payment(self):
        key = str(uuid.uuid4())
        first = self._pay(self.client, '5000', key=key)
        self.assertEqual(first.status_code, 200, first.content)
        before = _effects()
        again = self._pay(self.client, '5000', key=key)
        self.assertEqual(again.status_code, 200, again.content)
        self.assertEqual(again['Idempotent-Replayed'], 'true')
        self.assertEqual(again.json()['total_paid'], first.json()['total_paid'])
        self.assertEqual(_effects(), before)

    def test_key_reused_with_other_amount_method_or_order_is_rejected_without_writing(self):
        key = str(uuid.uuid4())
        self.assertEqual(self._pay(self.client, '5000', key=key).status_code, 200)
        other = self._second_order()
        before = _effects()
        for kwargs in ({'amount': '4000'}, {'amount': '5000', 'method': 'transfer'},
                       {'amount': '5000', 'order': other}, {'amount': 'abc'}):
            amount = kwargs.pop('amount')
            response = self._pay(self.client, amount, key=key, **kwargs)
            self.assertEqual(response.status_code, 409, (amount, kwargs, response.content))
            self.assertEqual(response.json()['code'], 'idempotency_key_reused')
            self.assertNotIn('Idempotent-Replayed', response)
        self.assertEqual(_effects(), before)
        # El mismo intento sigue siendo reconocido después de los rechazos.
        self.assertEqual(self._pay(self.client, '5000.00', key=key)['Idempotent-Replayed'], 'true')
        self.assertEqual(_effects(), before)

    def test_replay_does_not_depend_on_process_state(self):
        # La clave vive en la base: otra sesión, sin caché ni memoria del
        # proceso (equivalente a reiniciar la API), sigue sin duplicar.
        key = str(uuid.uuid4())
        self.assertEqual(self._pay(self.client, '5000', key=key).status_code, 200)
        history = OrderHistory.objects.get(order=self.order, action='payment')
        payment = OrderPayment.objects.get(order=self.order)
        self.assertEqual(history.payload, {
            'amount': '5000', 'method': 'cash', 'idempotency_key': key, 'payment_id': str(payment.pk),
        })
        cache.clear()
        before = _effects()
        fresh = _login(self.owner, self.s.business)
        response = self._pay(fresh, '5000', key=key)
        self.assertEqual((response.status_code, response['Idempotent-Replayed']), (200, 'true'))
        self.assertEqual(_effects(), before)

    def test_replay_still_requires_authorization(self):
        key = str(uuid.uuid4())
        self.assertEqual(self._pay(self.client, '5000', key=key).status_code, 200)
        seller = _login(_member(self.s, 'staff'), self.s.business)
        cashier = _member(self.s, 'cashier')
        cashier_client = _login(cashier, self.s.business)
        other = _with_cash_plan(_scenario())
        other_owner = _member(other, 'owner')
        _open_session(other, other_owner)
        foreign_client = _login(other_owner, other.business)
        before = _effects()

        self.assertEqual(self._pay(seller, '5000', key=key).status_code, 403)

        Membership.objects.filter(user=cashier, business=self.s.business).update(status=Membership.Status.SUSPENDED)
        self.assertIn(self._pay(cashier_client, '5000', key=key).status_code, (401, 403))

        foreign = self._pay(foreign_client, '5000', key=key)
        self.assertEqual(foreign.status_code, 404)
        self.assertNotIn(self.order.number.encode(), foreign.content)

        Subscription.objects.filter(business=self.s.business).update(plan='starter')
        cache.clear()
        self.assertEqual(self._pay(_login(self.owner, self.s.business), '5000', key=key).status_code, 403)
        self.assertEqual(_effects(), before)

    def test_same_key_is_independent_between_businesses(self):
        # Cada negocio tiene su propio espacio de claves: una clave usada en
        # otro negocio no bloquea ni revela nada.
        key = str(uuid.uuid4())
        self.assertEqual(self._pay(self.client, '5000', key=key).status_code, 200)
        other = _with_cash_plan(_scenario())
        other_owner = _member(other, 'owner')
        _open_session(other, other_owner)
        other_client = _login(other_owner, other.business)
        created = other_client.post(ORDERS, {
            'customer': str(other.customer.pk),
            'items': [{'product_id': str(other.A.pk), 'quantity': 1, 'unit_price': '6500.00'}],
        }, format='json')
        other_order = Order.objects.get(business=other.business)
        self.assertEqual(other_client.post(f'{ORDERS}{other_order.pk}/confirm/', {}, format='json').status_code, 200)
        response = self._pay(other_client, '1000', key=key, order=other_order)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn('Idempotent-Replayed', response)

    def test_missing_idempotency_key_is_rejected(self):
        before = _effects()
        response = self._pay(self.client, '5000', key=False)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['code'], 'idempotency_key_required')
        self.assertEqual(_effects(), before)

    # ── Autorización ─────────────────────────────────────────────────────────

    def test_cashier_role_can_collect(self):
        client = _login(_member(self.s, 'cashier'), self.s.business)
        self.assertEqual(self._pay(client, '1000').status_code, 200)

    def test_seller_without_cash_permission_is_forbidden(self):
        client = _login(_member(self.s, 'staff'), self.s.business)
        before = _effects()
        response = self._pay(client, '5000')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(_effects(), before)

    def test_per_person_grant_and_deny_use_effective_permissions(self):
        seller = _member(self.s, 'staff')
        Membership.objects.filter(user=seller, business=self.s.business).update(
            permissions={'v': 1, 'services': {'gestion': {'manage_cash': True}}})
        self.assertEqual(self._pay(_login(seller, self.s.business), '1000').status_code, 200)

        cashier = _member(self.s, 'cashier')
        Membership.objects.filter(user=cashier, business=self.s.business).update(
            permissions={'v': 1, 'services': {'gestion': {'manage_cash': False}}})
        before = _effects()
        self.assertEqual(self._pay(_login(cashier, self.s.business), '1000').status_code, 403)
        self.assertEqual(_effects(), before)

    def test_suspended_membership_is_rejected(self):
        cashier = _member(self.s, 'cashier')
        client = _login(cashier, self.s.business)
        Membership.objects.filter(user=cashier, business=self.s.business).update(status=Membership.Status.SUSPENDED)
        before = _effects()
        response = self._pay(client, '5000')
        self.assertIn(response.status_code, (401, 403))
        self.assertEqual(_effects(), before)

    def test_other_business_gets_404_and_nothing_changes(self):
        other = _with_cash_plan(_scenario())
        other_owner = _member(other, 'owner')
        _open_session(other, other_owner)
        client = _login(other_owner, other.business)
        before = _effects()
        response = self._pay(client, '5000')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(_effects(), before)

    def test_payment_status_cannot_be_set_by_patch(self):
        # Con edit_orders (vendedor) no se marca un pedido como pagado sin
        # cobrarlo; tampoco el dueño por PATCH: solo add_payment lo cambia.
        for client in (_login(_member(self.s, 'staff'), self.s.business), self.client):
            before = _effects()
            response = client.patch(f'{ORDERS}{self.order.pk}/', {'payment_status': 'paid'}, format='json')
            self.assertIn(response.status_code, (200, 400), response.content)
            self.assertEqual(_effects(), before)
        self.assertEqual(self._pay(self.client, '5000').status_code, 200)

    def test_plan_without_cash_module_is_rejected(self):
        Subscription.objects.filter(business=self.s.business).update(plan='starter')
        cache.clear()
        client = _login(self.owner, self.s.business)
        before = _effects()
        response = self._pay(client, '5000')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(_effects(), before)

    # ── Validaciones conservadas y de estado ────────────────────────────────

    def test_validations_reject_without_side_effects(self):
        before = _effects()
        for amount, method, code in (('0', 'cash', None), ('-5', 'cash', None), ('abc', 'cash', None),
                                      ('100', 'credit_card', 'invalid_payment_method'),
                                      ('100', 'account', 'invalid_payment_method')):
            response = self._pay(self.client, amount, method=method)
            self.assertEqual(response.status_code, 400, (amount, method, response.content))
            if code:
                self.assertEqual(response.json()['code'], code)
        self.assertEqual(_effects(), before)

    def test_requires_open_cash_session(self):
        CashSession.objects.filter(pk=self.session.pk).update(status='closed')
        before = _effects()
        response = self._pay(self.client, '5000')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(_effects(), before)

    def test_cancelled_or_paid_order_is_rejected(self):
        self.assertEqual(self._pay(self.client, '13000').status_code, 200)
        before = _effects()
        paid = self._pay(self.client, '1')
        self.assertEqual((paid.status_code, paid.json()['code']), (400, 'order_already_paid'))
        self.assertEqual(_effects(), before)

        other = self.client.post(ORDERS, {
            'customer': str(self.s.customer.pk), 'items': [{'product_id': str(self.s.B.pk), 'quantity': 1}],
        }, format='json')
        cancelled = Order.objects.exclude(pk=self.order.pk).get(business=self.s.business)
        self.assertEqual(self.client.post(f'{ORDERS}{cancelled.pk}/cancel/', {}, format='json').status_code, 200)
        before = _effects()
        response = self._pay(self.client, '10', order=cancelled)
        self.assertEqual((response.status_code, response.json()['code']), (400, 'order_cancelled'))
        self.assertEqual(_effects(), before)


@override_settings(CORS_ALLOWED_ORIGINS=['http://web.example.test'])
class OrderPaymentCorsTests(TestCase):
    """La web (otro origen) envía Idempotency-Key: el preflight debe permitirlo.
    Regresión: sin esto el navegador bloquea el cobro aunque la API lo acepte."""

    def test_preflight_allows_idempotency_key(self):
        response = self.client.options(
            f'{ORDERS}00000000-0000-0000-0000-000000000000/add_payment/',
            HTTP_ORIGIN='http://web.example.test',
            HTTP_ACCESS_CONTROL_REQUEST_METHOD='POST',
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS='content-type,idempotency-key',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Access-Control-Allow-Origin'], 'http://web.example.test')
        allowed = {h.strip().lower() for h in response['Access-Control-Allow-Headers'].split(',')}
        self.assertIn('idempotency-key', allowed)


@skipUnless(connection.vendor == 'postgresql', 'Requiere PostgreSQL: bloqueo de fila real.')
@override_settings(CACHES=LOCMEM)
class OrderPaymentDoubleClickRaceTests(_Base, TransactionTestCase):
    """Doble clic: dos envíos con la misma clave, el segundo mientras el primero
    está dentro de su transacción. Se prueba que el segundo queda bloqueado
    (pg_blocking_pids) y que al final hay un solo pago."""

    def _fixture_teardown(self):
        # Mismo workaround que las pruebas de carrera de inventario: el flush
        # por TRUNCATE falla contra tablas unmanaged. Cada prueba usa su negocio.
        pass

    def _race(self, orders, amounts=None, distinct_keys=False):
        """orders: {'first': Order, 'second': Order}. Devuelve (results, overlap).

        amounts: importe por envío (por defecto 5000 ambos). distinct_keys: una
        clave por envío (dos cobros distintos) en vez de la misma (doble clic)."""
        import time

        from django.db import close_old_connections
        from django.db.models.signals import post_save

        clients = {name: _login(self.owner, self.s.business) for name in ('first', 'second')}
        key = self.race_key = str(uuid.uuid4())
        keys = {name: (str(uuid.uuid4()) if distinct_keys else key) for name in ('first', 'second')}
        amounts = amounts or {'first': '5000', 'second': '5000'}
        self.race_bodies = {}
        tag = threading.local()
        first_paused, release_first = threading.Event(), threading.Event()
        pids, results, overlap = {}, {}, {'blocked': False}

        def pause(sender, instance, **kwargs):
            if getattr(tag, 'name', None) == 'first' and not first_paused.is_set():
                first_paused.set()
                release_first.wait(15)

        def run(name):
            close_old_connections()
            tag.name = name
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_backend_pid()')
                pids[name] = cursor.fetchone()[0]
            try:
                response = self._pay(clients[name], amounts[name], key=keys[name], order=orders[name])
                results[name] = response.status_code
                self.race_bodies[name] = response.json()
            finally:
                connection.close()

        post_save.connect(pause, sender=OrderPayment, dispatch_uid='race-pause')
        try:
            first = threading.Thread(target=run, args=('first',))
            first.start()
            self.assertTrue(first_paused.wait(15), 'el primer cobro no llegó a registrar el pago')
            second = threading.Thread(target=run, args=('second',))
            second.start()
            deadline = time.time() + 10
            while time.time() < deadline and not overlap['blocked']:
                if 'second' in pids:
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT cardinality(pg_blocking_pids(%s))', [pids['second']])
                        overlap['blocked'] = cursor.fetchone()[0] > 0
                time.sleep(0.05)
            release_first.set()
            first.join(20)
            second.join(20)
        finally:
            release_first.set()
            post_save.disconnect(dispatch_uid='race-pause', sender=OrderPayment)

        return results, overlap

    def test_concurrent_same_key_registers_one_payment(self):
        self._setup_order()
        results, overlap = self._race({'first': self.order, 'second': self.order})
        self.assertTrue(overlap['blocked'], 'el segundo envío no quedó esperando el bloqueo del pedido')
        self.assertEqual(results, {'first': 200, 'second': 200})
        self.order.refresh_from_db()
        self.assertEqual(OrderPayment.objects.filter(order=self.order).count(), 1)
        self.assertEqual(CashMovement.objects.filter(session=self.session).count(), 1)
        self.assertEqual(self.order.total_paid, Decimal('5000'))


    def test_concurrent_same_key_on_two_orders_registers_one_payment(self):
        # Sin el bloqueo por clave, cada pedido tiene su propio bloqueo de fila
        # y ambos registrarían un pago con la misma clave.
        self._setup_order()
        other = self._second_order()
        results, overlap = self._race({'first': self.order, 'second': other})
        self.assertTrue(overlap['blocked'], 'el segundo envío no esperó el bloqueo de la clave')
        self.assertEqual(results, {'first': 200, 'second': 409})
        self.assertEqual(OrderPayment.objects.filter(order__business=self.s.business).count(), 1)
        self.assertEqual(CashMovement.objects.filter(session=self.session).count(), 1)
        other.refresh_from_db()
        self.assertEqual(other.total_paid, Decimal('0'))

    def test_two_concurrent_payments_exceeding_balance_register_only_one(self):
        # Dos cobros distintos (claves distintas) de 8000 sobre un total de
        # 13000: el segundo espera el bloqueo del pedido, lee el saldo ya
        # actualizado (5000) y se rechaza sin escribir.
        self._setup_order()
        results, overlap = self._race({'first': self.order, 'second': self.order},
                                      amounts={'first': '8000', 'second': '8000'}, distinct_keys=True)
        self.assertTrue(overlap['blocked'], 'el segundo cobro no esperó el bloqueo del pedido')
        self.assertEqual(results, {'first': 200, 'second': 400})
        self.assertEqual(self.race_bodies['second']['code'], 'amount_exceeds_balance')
        self.assertEqual(Decimal(self.race_bodies['second']['pending_balance']), Decimal('5000'))
        self.order.refresh_from_db()
        self.assertEqual((self.order.total_paid, self.order.pending_balance), (Decimal('8000'), Decimal('5000')))
        self.assertEqual(OrderPayment.objects.filter(order=self.order).count(), 1)
        self.assertEqual(CashMovement.objects.filter(session=self.session).count(), 1)
        self.assertEqual(OrderHistory.objects.filter(order=self.order, action='payment').count(), 1)
