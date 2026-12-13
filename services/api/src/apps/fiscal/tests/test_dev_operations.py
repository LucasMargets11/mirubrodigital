"""Incremento 3: API y proceso aparte de la emisión simulada en API DEV.

Todo contra el proveedor falso local (HTTPS en 127.0.0.1) con el transporte
real. Ninguna prueba sale a internet ni llama a TusFacturasAPP.
"""
import json
import tempfile
import threading
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.db import connection
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import Membership
from apps.fiscal import dev_operations as ops
from apps.fiscal import emission
from apps.fiscal.dev_emission import dev_enqueue_sender
from apps.fiscal.dev_webhook import DevTusFacturasWebhookView
from apps.fiscal.models import DevEmissionAuthorization, DevEmissionRequest as R, DevReconcileRequest
from apps.fiscal.models import ElectronicVoucher as V
from apps.fiscal.models import ElectronicVoucherAttempt, FiscalPointOfSale, FiscalSettings, FiscalWebhookEvent
from apps.fiscal.preparation import prepare_invoice

from .factories import FAKE_CREDENTIALS, OTHER_ISSUER_CUIT, TEST_KEY, make_business, make_customer, make_member
from .factories import make_product, make_sale
from .fake_provider import FakeProvider

BASE = '/api/v1/fiscal'
DOC = '30111222'
CONFIRMATIONS = {'plan_api_dev_confirmed': True, 'arca_not_linked_confirmed': True,
                 'responsable_inscripto_confirmed': True, 'billing_scope_confirmed': True}
SECRET_MARKERS = [v.encode() for v in FAKE_CREDENTIALS.values()] + [b'apitoken', b'usertoken', b'apikey']


class Crash(BaseException):
    """Simula la muerte del proceso (no la atrapa `except Exception`)."""


class ProviderMixin:
    provider: FakeProvider

    @classmethod
    def start_provider(cls):
        cls.provider = FakeProvider()
        cls.dev = override_settings(
            DEBUG=True, FISCAL_DEV_EMISSION_ENABLED=True, FISCAL_DEV_CASH_SAME_DAY_DUE_DATE=True,
            FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY, FISCAL_PROVIDER_BASE_URL=cls.provider.base_url,
            FISCAL_DEV_PROVIDER_CA_FILE=cls.provider.ca_file, FISCAL_PROVIDER_TIMEOUT_SECONDS=2,
            FISCAL_ENQUEUE_TIMEOUT_SECONDS=1,
        )
        cls.dev.enable()

    @classmethod
    def stop_provider(cls):
        cls.dev.disable()
        cls.provider.close()

    def reset_provider(self):
        p = self.provider
        p.enqueue_mode, p.consult_mode, p.consult_status = 'ok', 'auto', 'EMITIDO'
        p.received.clear()
        p.enqueue_calls = p.consult_calls = 0
        p.credentials_seen.clear()

    # -- datos
    def new_business(self, name='Negocio fiscal', cuit=None):
        business = make_business(name, **({'cuit': cuit} if cuit else {}))
        FiscalPointOfSale.objects.get(business=business).set_credentials(FAKE_CREDENTIALS)
        return business

    def new_sale(self, business):
        product = make_product(business, sku=f'S{V.objects.count()}-{business.pk}-{timezone.now().timestamp()}')
        from apps.customers.models import Customer
        customer = Customer.objects.filter(business=business, doc_number=DOC).first() or make_customer(
            business, tax_condition='consumer', doc_type='dni', doc_number=DOC)
        return make_sale(business, [(product, '1', '1210.00')], customer=customer)

    def new_draft(self, business):
        result = prepare_invoice(self.new_sale(business), payment_condition=201)
        assert result.prepared, [i.code for i in result.blocking]
        return result.voucher

    def authorized(self, business, user, voucher=None):
        voucher = voucher or self.new_draft(business)
        sha = emission.request_sha256(emission.enqueue_request(voucher))
        auth = ops.authorize(voucher.pk, business=business, user=user, request_sha256=sha,
                             confirmations=CONFIRMATIONS)
        return voucher, auth

    def requested(self, business, user, key='clave-0001', voucher=None):
        voucher, auth = self.authorized(business, user, voucher)
        membership = Membership.objects.get(user=user, business=business)
        out = ops.request_dev_emission(voucher.pk, business=business, user=user, membership=membership,
                                       authorization_id=auth.pk, idempotency_key=key)
        return voucher, auth, out.request

    def run_worker(self, at=None, **kw):
        return ops.process_dev_queue(now=at, worker='prueba', **kw)


# ============================================================== API completa

class DevOperationsApiTests(ProviderMixin, TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.start_provider()

    @classmethod
    def tearDownClass(cls):
        cls.stop_provider()
        super().tearDownClass()

    def setUp(self):
        self.reset_provider()
        self.business = self.new_business()
        self.owner = make_member(self.business, 'owner')
        self.client = APIClient()
        self.responses = []

    def login(self, user, business=None):
        self.client.force_authenticate(user=user)
        self.client.cookies['bid'] = str((business or self.business).id)

    def call(self, method, path, data=None, key=None):
        headers = {'HTTP_IDEMPOTENCY_KEY': key} if key else {}
        response = getattr(self.client, method)(f'{BASE}{path}', data, format='json', **headers)
        self.responses.append(response.content)
        return response

    def assert_no_secrets(self):
        for body in self.responses:
            for marker in SECRET_MARKERS:
                self.assertNotIn(marker, body)

    def prepare(self):
        sale = self.new_sale(self.business)
        response = self.call('post', f'/sales/{sale.pk}/prepare-invoice/', {'payment_condition': 201})
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def test_full_flow_prepare_review_authorize_request_worker_reconcile(self):
        self.login(self.owner)
        prepared = self.prepare()
        self.assertTrue(prepared['dev_emission_available'])
        voucher_id = prepared['voucher']['id']
        review = self.call('get', f'/vouchers/{voucher_id}/review/').json()
        self.assertTrue(review['simulated'])
        self.assertEqual(review['fiscal_validity_notice'], 'Simulado (API DEV): sin validez fiscal')
        self.assertEqual(review['request']['comprobante']['numero'], 0)
        self.assertEqual(review['presend_issues'], [])
        self.assertEqual([b['code'] for b in review['send_blockers']], ['emission_not_implemented'])

        auth = self.call('post', f'/vouchers/{voucher_id}/dev-authorization/',
                         {'request_sha256': review['request_sha256'], **CONFIRMATIONS})
        self.assertEqual(auth.status_code, 201, auth.content)
        req = self.call('post', f'/vouchers/{voucher_id}/dev-emission-requests/',
                        {'authorization_id': auth.json()['id']}, key='clic-0001')
        self.assertEqual(req.status_code, 202, req.content)
        self.assertEqual(req.json()['status'], 'pending')
        # El request web no llamó al proveedor.
        self.assertEqual(self.provider.enqueue_calls, 0)

        t0 = timezone.now()
        self.run_worker(t0)
        self.assertEqual(self.provider.enqueue_calls, 1)
        self.assertEqual(self.provider.credentials_seen, [True])
        state = self.call('get', f"/dev-emission-requests/{req.json()['id']}/").json()
        self.assertEqual((state['status'], state['result_status']), ('completed', 'queued'))

        self.run_worker(t0 + timedelta(seconds=30))  # todavía no toca conciliar
        self.assertEqual(self.provider.consult_calls, 0)
        self.run_worker(t0 + timedelta(minutes=2))
        self.assertEqual(self.provider.consult_calls, 1)

        detail = self.call('get', f'/vouchers/{voucher_id}/').json()
        self.assertEqual(detail['voucher']['status'], 'issued')
        self.assertEqual(detail['voucher']['fiscal_validity_label'], 'Simulado (API DEV): sin validez fiscal')
        self.assertEqual(detail['voucher']['dispatch_count'], 1)
        self.assertEqual([a['operation'] for a in detail['attempts']], ['encolar', 'conciliar'])
        self.assertNotIn('request_redacted', json.dumps(detail))
        self.assertIsNone(detail['reconciliation']['next_at'])
        self.assertEqual(detail['authorization']['consumed_at'] is not None, True)
        self.assertEqual(self.provider.enqueue_calls, 1)
        self.assert_no_secrets()

    def test_double_click_same_key_is_one_request_and_one_call(self):
        self.login(self.owner)
        voucher, auth = self.authorized(self.business, self.owner)
        first = self.call('post', f'/vouchers/{voucher.pk}/dev-emission-requests/', {'authorization_id': str(auth.pk)},
                          key='doble-clic-1')
        second = self.call('post', f'/vouchers/{voucher.pk}/dev-emission-requests/', {'authorization_id': str(auth.pk)},
                           key='doble-clic-1')
        self.assertEqual((first.status_code, second.status_code), (202, 200))
        self.assertEqual(first.json()['id'], second.json()['id'])
        other_key = self.call('post', f'/vouchers/{voucher.pk}/dev-emission-requests/',
                              {'authorization_id': str(auth.pk)}, key='doble-clic-2')
        self.assertEqual(other_key.status_code, 409)
        self.assertIn('emission_already_requested', other_key.json()['codes'])
        self.run_worker()
        self.run_worker()
        self.assertEqual(self.provider.enqueue_calls, 1)
        self.assertEqual(R.objects.filter(voucher=voucher).count(), 1)

    def test_idempotency_key_required_and_not_reusable_for_another_voucher(self):
        self.login(self.owner)
        voucher, auth = self.authorized(self.business, self.owner)
        missing = self.call('post', f'/vouchers/{voucher.pk}/dev-emission-requests/', {'authorization_id': str(auth.pk)})
        self.assertEqual(missing.status_code, 400)
        self.assertIn('idempotency_key_invalid', missing.json()['codes'])
        self.call('post', f'/vouchers/{voucher.pk}/dev-emission-requests/', {'authorization_id': str(auth.pk)},
                  key='clave-unica-1')
        other, other_auth = self.authorized(self.business, self.owner)
        reused = self.call('post', f'/vouchers/{other.pk}/dev-emission-requests/',
                           {'authorization_id': str(other_auth.pk)}, key='clave-unica-1')
        self.assertEqual(reused.status_code, 409)
        self.assertIn('idempotency_key_reused', reused.json()['codes'])

    def test_authorization_requires_current_hash_and_all_confirmations(self):
        self.login(self.owner)
        voucher = self.new_draft(self.business)
        stale = self.call('post', f'/vouchers/{voucher.pk}/dev-authorization/', {'request_sha256': '0' * 64, **CONFIRMATIONS})
        self.assertEqual(stale.status_code, 409)
        self.assertIn('request_changed', stale.json()['codes'])
        sha = emission.request_sha256(emission.enqueue_request(voucher))
        partial = self.call('post', f'/vouchers/{voucher.pk}/dev-authorization/',
                            {'request_sha256': sha, **CONFIRMATIONS, 'billing_scope_confirmed': False})
        self.assertEqual(partial.status_code, 400)
        self.assertFalse(DevEmissionAuthorization.objects.filter(voucher=voucher).exists())
        ok = self.call('post', f'/vouchers/{voucher.pk}/dev-authorization/', {'request_sha256': sha, **CONFIRMATIONS})
        self.assertEqual(ok.status_code, 201)
        again = self.call('post', f'/vouchers/{voucher.pk}/dev-authorization/', {'request_sha256': sha, **CONFIRMATIONS})
        self.assertEqual(again.status_code, 409)
        self.assertIn('authorization_exists', again.json()['codes'])

    def test_permissions_by_role_and_individual_restrictions(self):
        voucher, auth = self.authorized(self.business, self.owner)
        sha = auth.request_sha256
        # El plan admite 2 usuarios: cada rol se prueba y se quita.
        for role in ('cashier', 'manager'):
            user = make_member(self.business, role)
            self.login(user)
            with self.subTest(role=role):
                self.assertEqual(self.call('post', f'/vouchers/{voucher.pk}/dev-emission-requests/',
                                           {'authorization_id': str(auth.pk)}, key='perm-0001').status_code, 403)
                self.assertEqual(self.call('post', f'/vouchers/{voucher.pk}/dev-authorization/',
                                           {'request_sha256': sha, **CONFIRMATIONS}).status_code, 403)
                # Ver detalle y revisión: sí (view_invoices / issue_invoices).
                self.assertEqual(self.call('get', f'/vouchers/{voucher.pk}/').status_code, 200)
            Membership.objects.filter(user=user).delete()
        admin = make_member(self.business, 'admin')
        # Restricción individual: un admin sin `emit_dev_invoices`, o sin
        # `issue_invoices`, no puede (el permiso nuevo no saltea al otro).
        membership = Membership.objects.get(user=admin, business=self.business)
        self.login(admin)
        for removed in ('emit_dev_invoices', 'issue_invoices'):
            membership.permissions = {'v': 1, 'services': {'gestion': {removed: False}}}
            membership.save(update_fields=['permissions'])
            with self.subTest(removed=removed):
                response = self.call('post', f'/vouchers/{voucher.pk}/dev-emission-requests/',
                                     {'authorization_id': str(auth.pk)}, key=f'perm-{removed}')
                self.assertEqual(response.status_code, 403)
        membership.permissions = {}
        membership.save(update_fields=['permissions'])
        ok = self.call('post', f'/vouchers/{voucher.pk}/dev-emission-requests/', {'authorization_id': str(auth.pk)},
                       key='perm-admin-ok')
        self.assertEqual(ok.status_code, 202, ok.content)
        self.assertFalse(R.objects.filter(idempotency_key__startswith='perm-e').exists())

    def test_permission_revoked_before_execution_blocks_without_call(self):
        admin = make_member(self.business, 'admin')
        voucher, auth, req = self.requested(self.business, admin)
        membership = Membership.objects.get(user=admin, business=self.business)
        membership.permissions = {'v': 1, 'services': {'gestion': {'emit_dev_invoices': False}}}
        membership.save(update_fields=['permissions'])
        self.run_worker()
        req.refresh_from_db()
        self.assertEqual((req.status, req.result_codes), (R.Status.BLOCKED, ['requester_not_allowed']))
        self.assertEqual(self.provider.enqueue_calls, 0)
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, V.Status.DRAFT)

    def test_subscription_suspended_before_execution_blocks_without_call(self):
        from apps.business.models import Subscription

        voucher, auth, req = self.requested(self.business, self.owner)
        Subscription.objects.filter(business=self.business).update(status='suspended')
        self.run_worker()
        req.refresh_from_db()
        self.assertEqual((req.status, req.result_codes), (R.Status.BLOCKED, ['requester_not_allowed']))
        self.assertEqual(self.provider.enqueue_calls, 0)
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, V.Status.DRAFT)

    def test_business_isolation(self):
        voucher, auth, req = self.requested(self.business, self.owner)
        other = self.new_business('Otro negocio', cuit=OTHER_ISSUER_CUIT)
        intruder = make_member(other, 'owner')
        self.login(intruder, other)
        for method, path, data in (
            ('get', f'/vouchers/{voucher.pk}/', None),
            ('get', f'/vouchers/{voucher.pk}/review/', None),
            ('post', f'/vouchers/{voucher.pk}/dev-authorization/', {'request_sha256': auth.request_sha256, **CONFIRMATIONS}),
            ('post', f'/vouchers/{voucher.pk}/dev-emission-requests/', {'authorization_id': str(auth.pk)}),
            ('post', f'/vouchers/{voucher.pk}/reconcile/', None),
            ('get', f'/dev-emission-requests/{req.pk}/', None),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.call(method, path, data, key='intruso-0001').status_code, 404)
        # Con la cookie del negocio ajeno y sin membresía: no entra.
        self.login(intruder, self.business)
        self.assertIn(self.call('get', f'/vouchers/{voucher.pk}/').status_code, (403, 404))
        # Una autorización ajena no sirve para un comprobante propio.
        own, _ = self.authorized(other, intruder)
        with self.assertRaises(emission.EmissionBlocked) as ctx:
            ops.request_dev_emission(own.pk, business=other, user=intruder,
                                     membership=Membership.objects.get(user=intruder),
                                     authorization_id=auth.pk, idempotency_key='ajena-00001')
        self.assertIn('authorization_missing', ctx.exception.codes)

    def test_production_and_switch_off_never_emit(self):
        self.login(self.owner)
        voucher = self.new_draft(self.business)
        sha = emission.request_sha256(emission.enqueue_request(voucher))
        with override_settings(FISCAL_DEV_EMISSION_ENABLED=False):
            off = self.call('post', f'/vouchers/{voucher.pk}/dev-authorization/', {'request_sha256': sha, **CONFIRMATIONS})
        self.assertEqual(off.status_code, 409)
        self.assertIn('dev_emission_unavailable', off.json()['codes'])
        FiscalSettings.objects.filter(business=self.business).update(environment='prod')
        prod = self.call('post', f'/vouchers/{voucher.pk}/dev-authorization/', {'request_sha256': sha, **CONFIRMATIONS})
        self.assertEqual(prod.status_code, 409)
        self.assertEqual(self.provider.enqueue_calls, 0)

    def test_dev_routes_answer_404_without_debug(self):
        self.login(self.owner)
        voucher, auth = self.authorized(self.business, self.owner)
        with override_settings(DEBUG=False):
            for path, data in ((f'/vouchers/{voucher.pk}/dev-authorization/', {'request_sha256': auth.request_sha256, **CONFIRMATIONS}),
                               (f'/vouchers/{voucher.pk}/dev-emission-requests/', {'authorization_id': str(auth.pk)}),
                               (f'/vouchers/{voucher.pk}/reconcile/', None)):
                with self.subTest(path=path):
                    self.assertEqual(self.call('post', path, data, key='sin-debug-01').status_code, 404)
            self.assertEqual(self.call('get', f'/vouchers/{voucher.pk}/').status_code, 200)
        self.assertFalse(R.objects.exists())

    def test_environment_changed_to_prod_after_request_blocks_in_worker(self):
        voucher, auth, req = self.requested(self.business, self.owner)
        FiscalSettings.objects.filter(business=self.business).update(environment='prod')
        self.run_worker()
        req.refresh_from_db()
        self.assertEqual(req.status, R.Status.BLOCKED)
        self.assertIn('environment_not_dev', req.result_codes)
        self.assertEqual(self.provider.enqueue_calls, 0)

    def test_switch_turned_off_after_request_blocks_in_worker(self):
        voucher, auth, req = self.requested(self.business, self.owner)
        with override_settings(FISCAL_DEV_EMISSION_ENABLED=False):
            self.run_worker()
        req.refresh_from_db()
        self.assertEqual(req.status, R.Status.BLOCKED)
        self.assertIn('dev_emission_switch_off', req.result_codes)
        self.assertEqual(self.provider.enqueue_calls, 0)
        auth.refresh_from_db()
        self.assertIsNone(auth.consumed_at)

    # ---- motivo de revisión y auditoría de la conciliación manual

    # Estado real observado en API DEV (2026-12-13), sin documentar: sigue en revisión.
    UNDOCUMENTED_STATUS = 'PROGRAMADO Y APROBADO. SE EMITE EL 13/12/2026'

    def voucher_in_review(self):
        """Envío único → en cola → conciliación automática con un estado
        desconocido → revisión."""
        self.provider.consult_status = self.UNDOCUMENTED_STATUS
        voucher, auth, req = self.requested(self.business, self.owner)
        t0 = timezone.now()
        self.run_worker(t0)
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, V.Status.QUEUED)
        self.run_worker(voucher.next_reconcile_at)
        voucher.refresh_from_db()
        return voucher

    def test_unknown_provider_status_goes_to_review_and_keeps_the_reason(self):
        voucher = self.voucher_in_review()
        self.assertEqual((voucher.status, voucher.review_reason), (V.Status.REVIEW, 'unknown_status'))
        self.assertEqual((voucher.dispatch_count, self.provider.enqueue_calls, self.provider.consult_calls), (1, 1, 1))
        self.login(self.owner)
        history = self.call('get', f'/vouchers/{voucher.pk}/').json()
        self.assertEqual(history['voucher']['review_reason'], 'unknown_status')
        self.assertEqual([a['error_detail'] for a in history['attempts']], ['', 'unknown_status'])
        # El envío lleva como autor a quien pidió la emisión; la conciliación
        # automática no tiene autor.
        self.assertEqual([bool(a['requested_by']) for a in history['attempts']], [True, False])
        self.assertEqual(history['reconcile_requests'], [])

    def test_enqueue_without_reference_echo_goes_to_review_and_keeps_the_reason(self):
        self.provider.enqueue_mode = 'no_echo'
        voucher, auth, req = self.requested(self.business, self.owner)
        self.run_worker()
        voucher.refresh_from_db()
        self.assertEqual((voucher.status, voucher.review_reason), (V.Status.REVIEW, 'reference_not_echoed'))
        self.assertEqual(self.provider.enqueue_calls, 1)

    def test_manual_reconcile_records_requester_and_links_its_attempt(self):
        voucher = self.voucher_in_review()
        admin = make_member(self.business, 'admin')
        self.provider.consult_status = 'EMITIDO'
        V.objects.filter(pk=voucher.pk).update(last_reconcile_at=timezone.now() - timedelta(minutes=2))
        self.login(admin)
        self.assertEqual(self.call('post', f'/vouchers/{voucher.pk}/reconcile/').status_code, 202)
        manual = DevReconcileRequest.objects.get(voucher=voucher)
        self.assertEqual((manual.status, manual.requested_by, manual.voucher_status_before),
                         (DevReconcileRequest.Status.PENDING, admin, V.Status.REVIEW))
        # Un segundo pedido mientras hay uno pendiente: 429, sin otro registro.
        self.assertEqual(self.call('post', f'/vouchers/{voucher.pk}/reconcile/').status_code, 429)
        self.assertEqual(DevReconcileRequest.objects.filter(voucher=voucher).count(), 1)

        self.run_worker(timezone.now())  # lo ejecuta el proceso aparte, no la persona
        manual.refresh_from_db()
        voucher.refresh_from_db()
        self.assertEqual(manual.status, DevReconcileRequest.Status.COMPLETED)
        self.assertIsNotNone(manual.attempt_id)
        self.assertEqual(manual.attempt.created_by, admin)
        self.assertEqual(manual.attempt.operation, 'conciliar')
        self.assertEqual(manual.voucher_status_after, V.Status.ISSUED)
        self.assertEqual((voucher.status, voucher.review_reason, voucher.fiscal_validity),
                         (V.Status.ISSUED, '', V.FiscalValidity.SIMULATED))
        # Sin reenvío: un solo envío; las consultas, la automática y la manual.
        self.assertEqual((voucher.dispatch_count, self.provider.enqueue_calls, self.provider.consult_calls), (1, 1, 2))

        history = self.call('get', f'/vouchers/{voucher.pk}/').json()
        [row] = history['reconcile_requests']
        self.assertEqual((row['status'], row['attempt'], row['voucher_status_before'], row['voucher_status_after']),
                         ('completed', str(manual.attempt_id), 'review', 'issued'))
        self.assertTrue(row['requested_by'])
        linked = [a for a in history['attempts'] if a['reconcile_request']]
        self.assertEqual([(a['id'], a['reconcile_request'], a['requested_by']) for a in linked],
                         [(str(manual.attempt_id), row['id'], row['requested_by'])])
        self.assertEqual(len(history['attempts']), 3)  # envío + automática + manual, todos conservados

    def test_manual_reconcile_not_run_keeps_its_trace_without_attempt(self):
        voucher = self.voucher_in_review()
        V.objects.filter(pk=voucher.pk).update(last_reconcile_at=timezone.now() - timedelta(minutes=2))
        self.login(self.owner)
        self.assertEqual(self.call('post', f'/vouchers/{voucher.pk}/reconcile/').status_code, 202)
        FiscalSettings.objects.filter(business=self.business).update(environment='prod')
        consults = self.provider.consult_calls
        self.run_worker(timezone.now())
        manual = DevReconcileRequest.objects.get(voucher=voucher)
        voucher.refresh_from_db()
        self.assertEqual((manual.status, manual.attempt_id, manual.result_codes),
                         (DevReconcileRequest.Status.NOT_RUN, None, ['environment_mismatch']))
        self.assertEqual(manual.requested_by, self.owner)
        self.assertEqual((voucher.status, voucher.review_reason), (V.Status.REVIEW, 'unknown_status'))
        self.assertEqual(self.provider.consult_calls, consults)

    # ---- B1: el pedido manual se cierra en la misma transacción que libera el comprobante

    def manual_request_in_review(self):
        voucher = self.voucher_in_review()
        V.objects.filter(pk=voucher.pk).update(last_reconcile_at=timezone.now() - timedelta(minutes=2))
        self.login(self.owner)
        self.assertEqual(self.call('post', f'/vouchers/{voucher.pk}/reconcile/').status_code, 202)
        return voucher, DevReconcileRequest.objects.get(voucher=voucher)

    def test_crash_before_commit_rolls_back_request_close_and_voucher_release_together(self):
        voucher, manual = self.manual_request_in_review()
        before = V.objects.get(pk=voucher.pk)
        with mock.patch.object(ops, '_finish_reconcile_request', side_effect=RuntimeError('caída antes del commit')):
            with self.assertRaises(RuntimeError):
                self.run_worker(timezone.now())
        voucher.refresh_from_db()
        manual.refresh_from_db()
        # Ninguna de las dos escrituras quedó: el comprobante sigue con el pedido
        # marcado y sin la última conciliación; el pedido, pendiente y sin intento.
        self.assertEqual((voucher.reconcile_requested_at, voucher.last_reconcile_at),
                         (before.reconcile_requested_at, before.last_reconcile_at))
        self.assertEqual((manual.status, manual.attempt_id), (DevReconcileRequest.Status.PENDING, None))
        # La toma se liberó: el próximo paso lo retoma y lo cierra una sola vez.
        self.provider.consult_status = 'EMITIDO'
        self.run_worker(timezone.now())
        voucher.refresh_from_db()
        manual.refresh_from_db()
        self.assertEqual(manual.status, DevReconcileRequest.Status.COMPLETED)
        self.assertEqual(manual.attempt.reconcile_request, manual)
        self.assertEqual((voucher.status, voucher.reconcile_requested_at), (V.Status.ISSUED, None))
        # Sin emisión nueva: un solo envío.
        self.assertEqual((voucher.dispatch_count, self.provider.enqueue_calls), (1, 1))
        self.assertEqual(R.objects.filter(voucher=voucher).count(), 1)

    def test_after_manual_reconcile_a_new_request_follows_the_contract(self):
        voucher, manual = self.manual_request_in_review()
        self.run_worker(timezone.now())
        manual.refresh_from_db()
        self.assertEqual(manual.status, DevReconcileRequest.Status.COMPLETED)
        self.assertIsNotNone(manual.attempt_id)
        # Enseguida: 429 por el intervalo mínimo, nunca 500.
        resp = self.call('post', f'/vouchers/{voucher.pk}/reconcile/')
        self.assertEqual((resp.status_code, resp.json()['codes']), (429, ['reconcile_too_soon']))
        # Pasado el intervalo: 202 y un pedido nuevo.
        V.objects.filter(pk=voucher.pk).update(last_reconcile_at=timezone.now() - timedelta(minutes=2))
        self.assertEqual(self.call('post', f'/vouchers/{voucher.pk}/reconcile/').status_code, 202)
        self.assertEqual(DevReconcileRequest.objects.filter(voucher=voucher).count(), 2)
        self.assertEqual(self.provider.enqueue_calls, 1)

    def test_orphan_pending_request_answers_429_not_500(self):
        voucher = self.voucher_in_review()
        # Pedido pendiente sin marca en el comprobante (datos previos a la corrección).
        DevReconcileRequest.objects.create(business=self.business, voucher=voucher, requested_by=self.owner,
                                           requested_at=timezone.now(), voucher_status_before=voucher.status)
        V.objects.filter(pk=voucher.pk).update(last_reconcile_at=timezone.now() - timedelta(minutes=2))
        self.login(self.owner)
        resp = self.call('post', f'/vouchers/{voucher.pk}/reconcile/')
        self.assertEqual((resp.status_code, resp.json()['codes']), (429, ['reconcile_too_soon']))
        self.assertEqual(DevReconcileRequest.objects.filter(voucher=voucher).count(), 1)

    # ---- demo local: sus credenciales solo viajan al proveedor falso

    REAL_URL = 'https://www.tusfacturas.app/app/api/v2'

    def use_demo_credentials(self, business):
        from apps.fiscal.demo_guard import DEMO_CREDENTIAL_PREFIX

        FiscalPointOfSale.objects.get(business=business).set_credentials(
            {name: f'{DEMO_CREDENTIAL_PREFIX}{name}' for name in FAKE_CREDENTIALS})

    def test_demo_credentials_work_against_the_local_fake_provider(self):
        self.use_demo_credentials(self.business)
        voucher, auth, req = self.requested(self.business, self.owner)
        self.run_worker()
        req.refresh_from_db()
        self.assertEqual(req.status, R.Status.COMPLETED)
        self.assertEqual(self.provider.enqueue_calls, 1)

    def test_demo_credentials_without_fake_provider_fail_explicitly_before_sending(self):
        self.use_demo_credentials(self.business)
        voucher, auth, req = self.requested(self.business, self.owner)
        with override_settings(FISCAL_PROVIDER_BASE_URL=self.REAL_URL):
            self.run_worker()
        req.refresh_from_db()
        self.assertEqual((req.status, req.result_codes), (R.Status.BLOCKED, ['demo_requires_fake_provider']))
        self.assertEqual(self.provider.enqueue_calls, 0)
        auth.refresh_from_db()
        self.assertIsNone(auth.consumed_at)
        voucher.refresh_from_db()
        self.assertEqual((voucher.status, voucher.dispatch_count), (V.Status.DRAFT, 0))

    def test_demo_reconcile_without_fake_provider_is_refused_and_keeps_state(self):
        voucher, auth, req = self.requested(self.business, self.owner)
        self.run_worker()
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, V.Status.QUEUED)
        before = (voucher.auto_reconcile_count, voucher.next_reconcile_at)
        self.use_demo_credentials(self.business)
        later = timezone.now() + timedelta(hours=1)
        with override_settings(FISCAL_PROVIDER_BASE_URL=self.REAL_URL), self.assertLogs('apps.fiscal', 'ERROR'):
            self.assertEqual(ops.reconcile_due(now=later, transport=_https()), 0)
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, V.Status.QUEUED)
        self.assertEqual((voucher.auto_reconcile_count, voucher.next_reconcile_at), before)
        self.assertIsNone(voucher.reconcile_claimed_until)
        self.assertEqual(self.provider.consult_calls, 0)

    def test_transport_refuses_demo_credentials_to_a_non_local_host(self):
        from apps.fiscal.demo_guard import DEMO_CREDENTIAL_PREFIX
        from apps.fiscal.http_transport import DemoProviderRequired, https_post_json

        payload = {name: f'{DEMO_CREDENTIAL_PREFIX}x' for name in FAKE_CREDENTIALS}
        with self.assertRaises(DemoProviderRequired):
            https_post_json(self.REAL_URL + '/facturacion/nuevo_encola', payload, 1)

    def test_switch_off_sends_no_reconcile_queries(self):
        voucher, auth, req = self.requested(self.business, self.owner)
        self.run_worker()
        consults = self.provider.consult_calls
        with override_settings(FISCAL_DEV_EMISSION_ENABLED=False):
            report = self.run_worker(timezone.now() + timedelta(hours=1))
        self.assertEqual(report.reconciled, 0)
        self.assertEqual(self.provider.consult_calls, consults)

    def test_rejection_with_http_200_is_final_and_never_resent(self):
        self.provider.enqueue_mode = 'reject'
        voucher, auth, req = self.requested(self.business, self.owner)
        t0 = timezone.now()
        self.run_worker(t0)
        voucher.refresh_from_db()
        req.refresh_from_db()
        self.assertEqual((voucher.status, req.result_status), (V.Status.REJECTED, 'rejected'))
        self.assertIsNone(voucher.next_reconcile_at)
        for minutes in (2, 10, 60):
            self.run_worker(t0 + timedelta(minutes=minutes))
        self.assertEqual((self.provider.enqueue_calls, self.provider.consult_calls), (1, 0))
        self.login(self.owner)
        detail = self.call('get', f'/vouchers/{voucher.pk}/').json()
        self.assertEqual(detail['attempts'][0]['provider']['errors'], ['TFC-9999: dato de prueba inválido'])
        again = self.call('post', f'/vouchers/{voucher.pk}/dev-emission-requests/', {'authorization_id': str(auth.pk)},
                          key='reintento-01')
        self.assertEqual(again.status_code, 409)
        self.assert_no_secrets()

    def test_timeout_is_uncertain_then_reconciled_without_resending(self):
        self.provider.enqueue_mode = 'slow'
        voucher, auth, req = self.requested(self.business, self.owner)
        t0 = timezone.now()
        self.run_worker(t0)
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, V.Status.UNCERTAIN)
        self.assertEqual(voucher.attempts.get().error_detail, 'timeout')
        self.run_worker(t0 + timedelta(minutes=2))
        voucher.refresh_from_db()
        self.assertEqual((voucher.status, voucher.fiscal_validity), (V.Status.ISSUED, V.FiscalValidity.SIMULATED))
        self.assertEqual(self.provider.enqueue_calls, 1)

    def test_timeout_and_not_found_goes_to_review_never_resend(self):
        self.provider.enqueue_mode = 'slow'
        self.provider.consult_mode = 'not_found'
        voucher, auth, req = self.requested(self.business, self.owner)
        t0 = timezone.now()
        self.run_worker(t0)
        self.run_worker(t0 + timedelta(minutes=2))
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, V.Status.REVIEW)
        for minutes in (5, 30, 120):
            self.run_worker(t0 + timedelta(minutes=minutes))
        self.assertEqual((self.provider.enqueue_calls, self.provider.consult_calls), (1, 1))

    def test_ambiguous_acceptance_and_http_errors_are_not_resent(self):
        for mode, expected in (('no_echo', V.Status.REVIEW), ('http500', V.Status.UNCERTAIN),
                               ('garbage', V.Status.UNCERTAIN)):
            with self.subTest(mode=mode):
                self.reset_provider()
                self.provider.enqueue_mode = mode
                business = self.new_business(f'Negocio {mode}')
                owner = make_member(business, 'owner', username=f'owner-{mode}')
                voucher, _, _ = self.requested(business, owner, key=f'modo-{mode}')
                self.run_worker()
                voucher.refresh_from_db()
                self.assertEqual(voucher.status, expected)
                self.assertEqual(self.provider.enqueue_calls, 1)

    def test_reconcile_is_bounded_ends_in_review_and_manual_does_not_resend(self):
        self.provider.consult_mode = 'not_found'
        voucher, auth, req = self.requested(self.business, self.owner)
        t0 = timezone.now()
        self.run_worker(t0)
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, V.Status.QUEUED)
        at = t0
        for wait in ops.RECONCILE_BACKOFF:
            # La espera se cuenta desde que terminó el envío o la consulta
            # anterior: se avanza hasta la hora programada (nunca antes de
            # `at + wait`), sin depender de cuánto tardó la pasada.
            voucher.refresh_from_db()
            self.assertGreaterEqual(voucher.next_reconcile_at, at + wait)
            at = voucher.next_reconcile_at
            self.run_worker(at)
        voucher.refresh_from_db()
        self.assertEqual((voucher.status, voucher.review_reason), (V.Status.REVIEW, 'reconcile_exhausted'))
        self.assertEqual(self.provider.consult_calls, len(ops.RECONCILE_BACKOFF))
        self.run_worker(at + timedelta(hours=5))
        self.assertEqual(self.provider.consult_calls, len(ops.RECONCILE_BACKOFF))

        self.login(self.owner)
        # Las pasadas usaron un reloj adelantado; la manual usa el real.
        V.objects.filter(pk=voucher.pk).update(last_reconcile_at=timezone.now() - timedelta(minutes=2))
        manual = self.call('post', f'/vouchers/{voucher.pk}/reconcile/')
        self.assertEqual(manual.status_code, 202, manual.content)
        self.assertEqual(self.call('post', f'/vouchers/{voucher.pk}/reconcile/').status_code, 429)
        self.run_worker(timezone.now())
        self.assertEqual(self.provider.consult_calls, len(ops.RECONCILE_BACKOFF) + 1)
        voucher.refresh_from_db()
        self.assertEqual((voucher.status, voucher.dispatch_count), (V.Status.REVIEW, 1))
        self.assertEqual(self.provider.enqueue_calls, 1)
        # El punto de venta sigue ocupado: otro comprobante ni se autoriza.
        with self.assertRaises(emission.EmissionBlocked) as ctx:
            self.authorized(self.business, self.owner)
        self.assertIn('point_of_sale_busy', ctx.exception.codes)
        self.assertEqual(self.provider.enqueue_calls, 1)

    def test_crash_after_send_never_repeats_and_reconciles(self):
        voucher, auth, req = self.requested(self.business, self.owner)

        def crashing_factory(business):
            real = dev_enqueue_sender(business)

            def send(request, timeout):
                real(request, timeout)  # llegó al proveedor
                raise Crash()
            return send

        t0 = timezone.now()
        with self.assertRaises(Crash):
            self.run_worker(t0, sender_factory=crashing_factory)
        voucher.refresh_from_db()
        req.refresh_from_db()
        self.assertEqual((voucher.status, req.status), (V.Status.SENDING, R.Status.PROCESSING))
        self.assertEqual(self.provider.enqueue_calls, 1)

        later = t0 + ops.STALE_PROCESSING_AFTER + timedelta(seconds=1)
        report = self.run_worker(later)
        self.assertEqual((report.expired_sending, report.interrupted, report.requeued), (1, 1, 0))
        voucher.refresh_from_db()
        req.refresh_from_db()
        self.assertEqual((voucher.status, req.status), (V.Status.UNCERTAIN, R.Status.INTERRUPTED))
        self.run_worker(later + timedelta(minutes=2))
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, V.Status.ISSUED)
        self.assertEqual(self.provider.enqueue_calls, 1)

    def test_crash_before_send_is_safely_requeued_and_sent_once(self):
        voucher, auth, req = self.requested(self.business, self.owner)

        def dying_factory(business):
            raise Crash()

        t0 = timezone.now()
        with self.assertRaises(Crash):
            self.run_worker(t0, sender_factory=dying_factory)
        later = t0 + ops.STALE_PROCESSING_AFTER + timedelta(seconds=1)
        report = self.run_worker(later)
        self.assertEqual(report.requeued, 1)
        req.refresh_from_db()
        self.assertEqual((req.status, req.result_status, req.claim_count), (R.Status.COMPLETED, 'queued', 2))
        self.assertEqual(self.provider.enqueue_calls, 1)

    def test_webhooks_duplicated_or_out_of_order_only_bring_reconcile_forward(self):
        voucher, auth, req = self.requested(self.business, self.owner)
        t0 = timezone.now()
        self.run_worker(t0)
        voucher.refresh_from_db()
        scheduled = voucher.next_reconcile_at
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / 'c.env'
            f.write_text('TUSFACTURAS_DEV_WEBHOOK_TOKEN=tok-w\n', encoding='utf-8')

            def post(event, hook_id, attempt=1):
                body = json.dumps({'evento': event, 'recurso': 'facturacion', 'hook_id': hook_id, 'intento': attempt,
                                   'external_reference': voucher.external_reference})
                request = RequestFactory().post('/x', data=body, content_type='application/json',
                                                HTTP_TF_WEBHOOKTOKEN='tok-w')
                with override_settings(FISCAL_DEV_CREDENTIALS_FILE=str(f)):
                    return DevTusFacturasWebhookView.as_view()(request).status_code

            self.assertEqual([post('emitido', 'w-2'), post('encolado', 'w-1'), post('emitido', 'w-2', 2)],
                             [200, 200, 200])
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, V.Status.QUEUED)
        self.assertLess(voucher.next_reconcile_at, scheduled)
        self.assertEqual(sorted(FiscalWebhookEvent.objects.filter(voucher=voucher).values_list('event', 'deliveries')),
                         [('emitido', 2), ('encolado', 1)])
        self.run_worker(timezone.now() + timedelta(seconds=1))
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, V.Status.ISSUED)
        self.assertEqual((self.provider.enqueue_calls, self.provider.consult_calls), (1, 1))
        # Un webhook tardío sobre un comprobante resuelto no reprograma nada.
        self.assertFalse(ops.note_webhook(voucher.pk))

    # -- pantalla (incremento 4)
    def test_history_exposes_active_request_and_reconcile_limits_for_the_screen(self):
        self.login(self.owner)
        voucher, auth, req = self.requested(self.business, self.owner, key='pantalla-0001')
        detail = self.call('get', f'/vouchers/{voucher.pk}/').json()
        self.assertEqual(detail['active_emission_request'], str(req.pk))
        self.assertEqual(detail['fiscal_validity_notice'], 'Simulado (API DEV): sin validez fiscal')
        self.assertFalse(detail['reconciliation']['reconcilable'])
        self.assertEqual(detail['reconciliation']['auto_max'], 5)
        self.assertEqual(detail['reconciliation']['manual_min_interval_seconds'], 60)

        t0 = timezone.now()
        self.provider.enqueue_mode = 'slow'
        self.run_worker(t0, timeout=1)  # timeout: queda uncertain
        detail = self.call('get', f'/vouchers/{voucher.pk}/').json()
        self.assertIsNone(detail['active_emission_request'])
        self.assertEqual(detail['voucher']['status'], 'uncertain')
        self.assertTrue(detail['reconciliation']['reconcilable'])
        self.assertIsNone(detail['reconciliation']['manual_available_at'])
        first = self.call('post', f'/vouchers/{voucher.pk}/reconcile/')
        self.assertEqual(first.status_code, 202, first.content)
        self.assertIsNotNone(first.json()['manual_requested_at'])
        self.assertIsNone(first.json()['manual_available_at'])
        self.assertEqual(self.call('post', f'/vouchers/{voucher.pk}/reconcile/').status_code, 429)
        self.assertEqual(self.provider.enqueue_calls, 1)
        self.assert_no_secrets()

    def test_prepare_again_is_refused_while_emission_is_pending(self):
        self.login(self.owner)
        voucher, auth, req = self.requested(self.business, self.owner, key='pantalla-0002')
        again = self.call('post', f'/sales/{voucher.sale_id}/prepare-invoice/', {'payment_condition': 201})
        self.assertEqual(again.status_code, 422, again.content)
        self.assertIn('emission_request_in_progress', [b['code'] for b in again.json()['blocking']])
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, 'draft')
        self.run_worker()
        self.assertEqual(self.provider.enqueue_calls, 1)

    def test_prepare_again_replaces_draft_with_unused_authorization(self):
        self.login(self.owner)
        voucher, auth = self.authorized(self.business, self.owner)
        again = self.call('post', f'/sales/{voucher.sale_id}/prepare-invoice/', {'payment_condition': 201})
        self.assertEqual(again.status_code, 201, again.content)
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, 'discarded')
        new_id = again.json()['voucher']['id']
        self.assertNotEqual(new_id, str(voucher.pk))
        # La autorización vieja no sirve para el borrador nuevo.
        req = self.call('post', f'/vouchers/{new_id}/dev-emission-requests/', {'authorization_id': str(auth.pk)},
                        key='pantalla-0003')
        self.assertEqual(req.status_code, 409, req.content)
        self.assertEqual(self.provider.enqueue_calls, 0)


# ============================================================ concurrencia

class DevOperationsConcurrencyTests(ProviderMixin, TransactionTestCase):
    """Procesos reales (hilos con conexiones propias) contra PostgreSQL."""

    available_apps = list(settings.INSTALLED_APPS)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.start_provider()

    @classmethod
    def tearDownClass(cls):
        cls.stop_provider()
        super().tearDownClass()

    def setUp(self):
        self.reset_provider()
        self.business = self.new_business()
        self.owner = make_member(self.business, 'owner')

    def in_parallel(self, *funcs):
        barrier = threading.Barrier(len(funcs))
        results, errors = [None] * len(funcs), []

        def run(i, func):
            try:
                barrier.wait(10)
                results[i] = func()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=(i, f)) for i, f in enumerate(funcs)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        return results, errors

    def test_two_workers_never_send_the_same_request_twice(self):
        voucher, auth, req = self.requested(self.business, self.owner)
        self.in_parallel(self.run_worker, self.run_worker, self.run_worker)
        req.refresh_from_db()
        self.assertEqual((req.status, req.claim_count), (R.Status.COMPLETED, 1))
        self.assertEqual(self.provider.enqueue_calls, 1)

    def test_two_requests_same_point_of_sale_one_call(self):
        _, _, first = self.requested(self.business, self.owner, key='pdv-00001')
        _, _, second = self.requested(self.business, self.owner, key='pdv-00002')
        self.in_parallel(lambda: self.run_worker(max_requests=1), lambda: self.run_worker(max_requests=1))
        statuses = sorted(R.objects.filter(pk__in=[first.pk, second.pk]).values_list('status', flat=True))
        self.assertEqual(statuses, [R.Status.BLOCKED, R.Status.COMPLETED])
        blocked = R.objects.get(pk__in=[first.pk, second.pk], status=R.Status.BLOCKED)
        self.assertIn('point_of_sale_busy', blocked.result_codes)
        self.assertEqual(self.provider.enqueue_calls, 1)

    def test_simultaneous_requests_for_same_voucher_with_different_keys(self):
        voucher, auth = self.authorized(self.business, self.owner)
        membership = Membership.objects.get(user=self.owner, business=self.business)

        def request(key):
            return lambda: ops.request_dev_emission(voucher.pk, business=self.business, user=self.owner,
                                                    membership=membership, authorization_id=auth.pk,
                                                    idempotency_key=key)

        results, errors = self.in_parallel(request('simul-0001'), request('simul-0002'))
        self.assertEqual(len([r for r in results if r is not None]), 1)
        self.assertEqual([type(e) for e in errors], [ops.Conflict])
        self.assertEqual(R.objects.filter(voucher=voucher).count(), 1)

    def test_simultaneous_double_click_same_key(self):
        voucher, auth = self.authorized(self.business, self.owner)
        membership = Membership.objects.get(user=self.owner, business=self.business)

        def request():
            return ops.request_dev_emission(voucher.pk, business=self.business, user=self.owner,
                                            membership=membership, authorization_id=auth.pk,
                                            idempotency_key='mismo-clic-1').request.pk

        results, errors = self.in_parallel(request, request)
        self.assertEqual(errors, [])
        self.assertEqual(len(set(results)), 1)

    def test_concurrent_reconcile_runs_one_query(self):
        self.provider.consult_mode = 'not_found'
        voucher, auth, req = self.requested(self.business, self.owner)
        t0 = timezone.now()
        self.run_worker(t0)
        self.provider.consult_calls = 0
        at = t0 + timedelta(minutes=2)
        self.in_parallel(lambda: ops.reconcile_due(now=at, transport=_https()),
                         lambda: ops.reconcile_due(now=at, transport=_https()))
        self.assertEqual(self.provider.consult_calls, 1)
        voucher.refresh_from_db()
        self.assertEqual(voucher.auto_reconcile_count, 1)


    def test_concurrent_workers_execute_and_close_a_manual_request_once(self):
        self.provider.consult_status = 'PROGRAMADO Y APROBADO. SE EMITE EL 13/12/2026'
        voucher, auth, req = self.requested(self.business, self.owner)
        t0 = timezone.now()
        self.run_worker(t0)
        voucher.refresh_from_db()
        self.run_worker(voucher.next_reconcile_at)
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, V.Status.REVIEW)
        at = timezone.now() + timedelta(minutes=2)
        ops.request_manual_reconcile(voucher.pk, business=self.business, user=self.owner, now=at)
        self.provider.consult_status = 'EMITIDO'
        consults = self.provider.consult_calls
        results, errors = self.in_parallel(lambda: ops.reconcile_due(now=at, transport=_https()),
                                           lambda: ops.reconcile_due(now=at, transport=_https()))
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [0, 1])
        self.assertEqual(self.provider.consult_calls, consults + 1)
        [manual] = DevReconcileRequest.objects.filter(voucher=voucher)
        self.assertEqual(manual.status, DevReconcileRequest.Status.COMPLETED)
        linked = ElectronicVoucherAttempt.objects.filter(voucher=voucher, reconcile_request__isnull=False)
        self.assertEqual(list(linked.values_list('pk', flat=True)), [manual.attempt_id])
        voucher.refresh_from_db()
        self.assertEqual((voucher.status, voucher.dispatch_count, self.provider.enqueue_calls), (V.Status.ISSUED, 1, 1))


def _https():
    from apps.fiscal.http_transport import https_post_json
    return https_post_json


class TransportCaFileTests(TestCase):
    def test_dev_ca_file_is_ignored_without_debug(self):
        from django.conf import settings as s
        with override_settings(DEBUG=False, FISCAL_DEV_PROVIDER_CA_FILE='/no/existe.pem'):
            from apps.fiscal.client import TransportError
            from apps.fiscal.http_transport import https_post_json
            # Sin DEBUG no intenta cargar el archivo (fallaría con FileNotFoundError).
            with self.assertRaises(TransportError):
                https_post_json('https://127.0.0.1:9/x', {}, 0.5)
        self.assertTrue(hasattr(s, 'FISCAL_DEV_PROVIDER_CA_FILE'))
