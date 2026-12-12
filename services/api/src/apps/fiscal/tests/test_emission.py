"""F2: envío, comprobaciones previas, conciliación, autorización DEV única,
protección de ventas y webhook de desarrollo. Sin red: el sender y el
transporte de consulta son siempre simulados."""
import json
import tempfile
import threading
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.db import connection
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework import serializers as drf_serializers

from apps.customers.models import Customer
from apps.fiscal import dev_emission, emission
from apps.fiscal.client import TransportTimeout
from apps.fiscal.dev_webhook import DevTusFacturasWebhookView
from apps.fiscal.emission_gate import DEV_CASH_SAME_DAY_RULE, PROVISIONAL_DUE_DATE_RULE
from apps.fiscal.models import DevEmissionAuthorization
from apps.fiscal.models import ElectronicVoucher as V
from apps.fiscal.models import ElectronicVoucherAttempt as A
from apps.fiscal.models import FiscalPointOfSale, FiscalSettings, FiscalWebhookEvent, ProductFiscalData
from apps.fiscal.preparation import prepare_invoice
from apps.fiscal.sale_guard import SaleFiscallyLocked, guard_sale_change
from apps.sales.models import Sale

from .factories import FAKE_CREDENTIALS, TEST_KEY, make_business, make_customer, make_member, make_product, make_sale

OPEN_GATE = mock.patch('apps.fiscal.emission.send_blockers', return_value=[])
DOC = '30111222'
DEV_ON = override_settings(DEBUG=True, FISCAL_DEV_EMISSION_ENABLED=True, FISCAL_DEV_CASH_SAME_DAY_DUE_DATE=True)


class FakeSender:
    def __init__(self, status=200, body=None, exc=None, before=None):
        self.status, self.body, self.exc, self.before = status, body, exc, before
        self.calls = []

    def __call__(self, request, timeout):
        self.calls.append(request)
        if self.before:
            self.before()
        if self.exc:
            raise self.exc
        body = self.body if self.body is not None else {
            'error': 'N', 'errores': [], 'rta': 'El comprobante se ha guardado correctamente',
            'external_reference': request['comprobante']['external_reference'], 'cae': ' ',
        }
        return self.status, body if isinstance(body, str) else json.dumps(body)


def ext_ref_transport(items=(), *, error='N', exc=None, calls=None):
    def transport(url, payload, timeout):
        if calls is not None:
            calls.append(payload)
        if exc:
            raise exc
        return 200, json.dumps({'error': error, 'errores': [], 'total': len(items), 'comprobantes': list(items)})
    return transport


def found(voucher, client=None, **over):
    comp = {'tipo': voucher.voucher_type, 'punto_venta': 3, 'numero': 7, 'total': float(voucher.total),
            'external_reference': voucher.external_reference, 'status': 'EMITIDO', 'cae': ' ',
            'vencimiento_cae': ''}
    comp.update(over)
    return {'cliente': client if client is not None else {'documento_tipo': 'DNI', 'documento_nro': DOC},
            'comprobante': comp}


class Base:
    def make_draft(self, business=None, payment_condition=201):
        business = business or self.business
        product = make_product(business, sku=f'S{V.objects.count()}-{business.pk}')
        customer = Customer.objects.filter(business=business, doc_number=DOC).first() or make_customer(
            business, tax_condition='consumer', doc_type='dni', doc_number=DOC)
        sale = make_sale(business, [(product, '2', '2420.00')], customer=customer)
        result = prepare_invoice(sale, payment_condition=payment_condition)
        assert result.prepared, [i.code for i in result.blocking]
        return result.voucher

    def setup_business(self, name='Negocio fiscal'):
        business = make_business(name)
        FiscalPointOfSale.objects.get(business=business).set_credentials(FAKE_CREDENTIALS)
        return business


@override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
class DispatchTests(Base, TestCase):
    def setUp(self):
        self.business = self.setup_business()
        self.user = make_member(self.business)
        self.voucher = self.make_draft()

    def test_real_gate_keeps_emission_closed(self):
        sender = FakeSender()
        with self.assertRaises(emission.EmissionBlocked) as ctx:
            emission.dispatch(self.voucher.pk, business=self.business, sender=sender)
        self.assertIn('emission_not_implemented', ctx.exception.codes)
        self.assertIn('authorization_missing', ctx.exception.codes)
        self.assertEqual(sender.calls, [])
        self.voucher.refresh_from_db()
        self.assertEqual(self.voucher.status, V.Status.DRAFT)

    @OPEN_GATE
    def test_production_never_dispatches(self, _):
        FiscalSettings.objects.filter(business=self.business).update(environment='prod')
        sender = FakeSender()
        with self.assertRaises(emission.EmissionBlocked) as ctx:
            emission.dispatch(self.voucher.pk, business=self.business, sender=sender)
        self.assertIn('environment_not_enabled', ctx.exception.codes)
        self.assertEqual(sender.calls, [])

    @OPEN_GATE
    def test_accepted_is_queued_not_issued_and_attempt_is_redacted(self, _):
        sender = FakeSender(body={'error': 'N', 'errores': [f"eco {FAKE_CREDENTIALS['apitoken']}"],
                                  'external_reference': self.voucher.external_reference})
        result = emission.dispatch(self.voucher.pk, business=self.business, sender=sender, user=self.user)
        self.assertEqual(result.status, V.Status.QUEUED)
        self.assertEqual(len(sender.calls), 1)
        sent = sender.calls[0]
        self.assertEqual(sent['comprobante']['numero'], 0)
        self.assertEqual(sent['comprobante']['external_reference'], self.voucher.external_reference)
        attempt = A.objects.get(pk=result.attempt_id)
        self.assertEqual((attempt.operation, attempt.environment, attempt.outcome), ('encolar', 'dev', 'ok'))
        text = json.dumps(attempt.request_redacted) + json.dumps(attempt.response_body)
        for value in FAKE_CREDENTIALS.values():
            self.assertNotIn(value, text)
        self.voucher.refresh_from_db()
        self.assertEqual((self.voucher.dispatch_count, self.voucher.dispatch_environment), (1, 'dev'))
        self.assertEqual((self.voucher.cae, self.voucher.fiscal_validity), ('', ''))

    @OPEN_GATE
    def test_duplicate_dispatch_of_same_voucher_is_refused(self, _):
        sender = FakeSender()
        emission.dispatch(self.voucher.pk, business=self.business, sender=sender)
        with self.assertRaises(emission.EmissionError) as ctx:
            emission.dispatch(self.voucher.pk, business=self.business, sender=sender)
        self.assertIn('voucher_not_sendable', ctx.exception.codes)
        self.assertEqual(len(sender.calls), 1)

    @OPEN_GATE
    def test_pending_voucher_occupies_point_of_sale(self, _):
        emission.dispatch(self.voucher.pk, business=self.business, sender=FakeSender())
        other = self.make_draft()
        sender = FakeSender()
        with self.assertRaises(emission.PointOfSaleBusy):
            emission.dispatch(other.pk, business=self.business, sender=sender)
        self.assertEqual(sender.calls, [])
        other.refresh_from_db()
        self.assertEqual(other.status, V.Status.DRAFT)

    @OPEN_GATE
    def test_rejection_and_maintenance(self, _):
        rejected = emission.dispatch(self.voucher.pk, business=self.business, sender=FakeSender(
            body={'error': 'S', 'errores': ['dato inválido']}))
        self.assertEqual(rejected.status, V.Status.REJECTED)
        other = self.make_draft()
        maint = emission.dispatch(other.pk, business=self.business, sender=FakeSender(
            body={'error': 'S', 'mantenimiento': 1, 'errores': ['mantenimiento']}))
        self.assertEqual(maint.status, V.Status.UNCERTAIN)

    @OPEN_GATE
    def test_reference_not_echoed_or_different_goes_to_review(self, _):
        result = emission.dispatch(self.voucher.pk, business=self.business, sender=FakeSender(
            body={'error': 'N', 'errores': [], 'external_reference': 'MR-otra'}))
        self.assertEqual(result.status, V.Status.REVIEW)
        V.objects.filter(pk=self.voucher.pk).update(status=V.Status.REJECTED)
        other = self.make_draft()
        self.assertEqual(emission.dispatch(other.pk, business=self.business, sender=FakeSender(
            body={'error': 'N', 'errores': []})).status, V.Status.REVIEW)

    @OPEN_GATE
    def test_timeout_is_uncertain_and_never_resent(self, _):
        sender = FakeSender(exc=TransportTimeout())
        result = emission.dispatch(self.voucher.pk, business=self.business, sender=sender)
        self.assertEqual(result.status, V.Status.UNCERTAIN)
        self.assertEqual(A.objects.get(pk=result.attempt_id).error_detail, 'timeout')
        with self.assertRaises(emission.EmissionError):
            emission.dispatch(self.voucher.pk, business=self.business, sender=sender)
        self.assertEqual(len(sender.calls), 1)
        self.assertFalse(hasattr(emission, 'authorize_resend'))

    @OPEN_GATE
    def test_http_error_is_uncertain(self, _):
        self.assertEqual(emission.dispatch(self.voucher.pk, business=self.business,
                                           sender=FakeSender(status=502, body='bad gateway')).status,
                         V.Status.UNCERTAIN)

    def test_stale_sending_becomes_uncertain(self):
        V.objects.filter(pk=self.voucher.pk).update(
            status=V.Status.SENDING, last_dispatch_at=timezone.now() - timedelta(minutes=30))
        self.assertEqual(emission.expire_stale_sending(), 1)
        self.voucher.refresh_from_db()
        self.assertEqual(self.voucher.status, V.Status.UNCERTAIN)


@override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
class PresendTests(Base, TestCase):
    def setUp(self):
        self.business = self.setup_business()
        self.voucher = self.make_draft()

    def blocked_codes(self):
        with OPEN_GATE, self.assertRaises(emission.EmissionError) as ctx:
            emission.dispatch(self.voucher.pk, business=self.business, sender=FakeSender())
        self.voucher.refresh_from_db()
        return set(ctx.exception.codes)

    def test_sale_change_blocks_and_discards_draft(self):
        Sale.objects.filter(pk=self.voucher.sale_id).update(discount=D('10'), total=D('2410'))
        self.assertIn('sale_changed', self.blocked_codes())
        self.assertEqual(self.voucher.status, V.Status.DISCARDED)
        self.assertIn('sale_changed', self.voucher.discard_reason)
        self.assertIsNotNone(self.voucher.discarded_at)

    def test_fiscal_data_change_blocks_and_discards_draft(self):
        ProductFiscalData.objects.filter(business=self.business).update(vat_rate='10.5')
        self.assertIn('fiscal_data_changed', self.blocked_codes())
        self.assertEqual(self.voucher.status, V.Status.DISCARDED)

    def test_draft_from_another_day_is_not_sent(self):
        snapshot = dict(self.voucher.snapshot, issue_date='2020-01-01')
        V.objects.filter(pk=self.voucher.pk).update(snapshot=snapshot)
        self.assertIn('issue_date_changed', self.blocked_codes())
        self.assertEqual(self.voucher.status, V.Status.DISCARDED)

    def test_point_of_sale_number_change_blocks(self):
        FiscalPointOfSale.objects.filter(business=self.business).update(number=9)
        self.assertIn('point_of_sale_changed', self.blocked_codes())

    def test_inactive_point_of_sale_blocks(self):
        FiscalPointOfSale.objects.filter(business=self.business).update(is_active=False)
        self.assertIn('point_of_sale_inactive', self.blocked_codes())

    def test_cancelled_sale_blocks(self):
        Sale.objects.filter(pk=self.voucher.sale_id).update(status=Sale.Status.CANCELLED)
        self.assertIn('sale_not_completed', self.blocked_codes())

    def test_dev_due_date_rule_never_valid_outside_dev(self):
        snapshot = dict(self.voucher.snapshot, payment_due_date_rule=DEV_CASH_SAME_DAY_RULE)
        V.objects.filter(pk=self.voucher.pk).update(snapshot=snapshot)
        FiscalSettings.objects.filter(business=self.business).update(environment='prod')
        self.assertIn('dev_rule_outside_dev', self.blocked_codes())


@override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
class DueDateRuleTests(Base, TestCase):
    def setUp(self):
        self.business = self.setup_business()

    def test_default_rule_is_provisional(self):
        self.assertEqual(self.make_draft().snapshot['payment_due_date_rule'], PROVISIONAL_DUE_DATE_RULE)

    @DEV_ON
    def test_dev_cash_uses_issue_date(self):
        voucher = self.make_draft()
        self.assertEqual(voucher.snapshot['payment_due_date_rule'], DEV_CASH_SAME_DAY_RULE)
        comp = voucher.snapshot['payload']['comprobante']
        self.assertEqual(comp['vencimiento'], comp['fecha'])

    @DEV_ON
    def test_dev_rule_does_not_apply_to_deferred_or_production(self):
        self.assertEqual(self.make_draft(payment_condition=202).snapshot['payment_due_date_rule'],
                         PROVISIONAL_DUE_DATE_RULE)
        FiscalSettings.objects.filter(business=self.business).update(environment='prod')
        self.assertEqual(self.make_draft().snapshot['payment_due_date_rule'], PROVISIONAL_DUE_DATE_RULE)

    @override_settings(DEBUG=False, FISCAL_DEV_CASH_SAME_DAY_DUE_DATE=True)
    def test_dev_rule_requires_debug(self):
        self.assertEqual(self.make_draft().snapshot['payment_due_date_rule'], PROVISIONAL_DUE_DATE_RULE)


@override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
class DevAuthorizationTests(Base, TestCase):
    def setUp(self):
        self.business = self.setup_business()
        self.user = make_member(self.business)
        with DEV_ON:
            self.voucher = self.make_draft()

    def authorize(self, **kw):
        params = dict(business=self.business, user=self.user, plan_api_dev_confirmed=True,
                      arca_not_linked_confirmed=True, responsable_inscripto_confirmed=True,
                      billing_scope_confirmed=True)
        params.update(kw)
        return emission.create_dev_authorization(self.voucher.pk, **params)

    @DEV_ON
    def test_single_authorized_request_then_never_again(self):
        auth = self.authorize()
        self.assertEqual((auth.environment, auth.external_reference, auth.total),
                         ('dev', self.voucher.external_reference, self.voucher.total))
        sender = FakeSender()
        result = emission.dispatch(self.voucher.pk, business=self.business, sender=sender, authorization_id=auth.pk)
        self.assertEqual(result.status, V.Status.QUEUED)
        auth.refresh_from_db()
        self.assertIsNotNone(auth.consumed_at)
        with self.assertRaises(emission.EmissionError) as ctx:
            emission.dispatch(self.voucher.pk, business=self.business, sender=sender, authorization_id=auth.pk)
        self.assertTrue({'voucher_not_sendable', 'authorization_consumed'} <= set(ctx.exception.codes))
        self.assertEqual(len(sender.calls), 1)
        with self.assertRaises(Exception):
            self.authorize()  # una sola autorización por comprobante

    @DEV_ON
    def test_authorization_requires_attestation_and_user(self):
        for flag in ('plan_api_dev_confirmed', 'arca_not_linked_confirmed',
                     'responsable_inscripto_confirmed', 'billing_scope_confirmed'):
            with self.subTest(flag=flag), self.assertRaises(emission.EmissionBlocked):
                self.authorize(**{flag: False})
        with self.assertRaises(emission.EmissionBlocked):
            self.authorize(user=None)

    @DEV_ON
    def test_authorization_cannot_be_used_for_another_voucher(self):
        auth = self.authorize()
        V.objects.filter(pk=self.voucher.pk).update(status=V.Status.DISCARDED)
        other = self.make_draft()
        with self.assertRaises(emission.EmissionBlocked) as ctx:
            emission.dispatch(other.pk, business=self.business, sender=FakeSender(), authorization_id=auth.pk)
        self.assertIn('authorization_other_voucher', ctx.exception.codes)

    def test_switch_off_keeps_emission_closed(self):
        with DEV_ON:
            auth = self.authorize()
        sender = FakeSender()
        with override_settings(DEBUG=True, FISCAL_DEV_EMISSION_ENABLED=False, FISCAL_DEV_CASH_SAME_DAY_DUE_DATE=True):
            with self.assertRaises(emission.EmissionBlocked) as ctx:
                emission.dispatch(self.voucher.pk, business=self.business, sender=sender, authorization_id=auth.pk)
        self.assertIn('dev_emission_switch_off', ctx.exception.codes)
        self.assertIn('emission_not_implemented', ctx.exception.codes)
        auth.refresh_from_db()
        self.assertIsNone(auth.consumed_at)
        self.assertEqual(sender.calls, [])

    @DEV_ON
    def test_expired_or_changed_request_is_refused(self):
        auth = self.authorize()
        DevEmissionAuthorization.objects.filter(pk=auth.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        with self.assertRaises(emission.EmissionBlocked) as ctx:
            emission.dispatch(self.voucher.pk, business=self.business, sender=FakeSender(), authorization_id=auth.pk)
        self.assertIn('authorization_expired', ctx.exception.codes)
        DevEmissionAuthorization.objects.filter(pk=auth.pk).update(
            expires_at=timezone.now() + timedelta(hours=1), request_sha256='0' * 64)
        with self.assertRaises(emission.EmissionBlocked) as ctx:
            emission.dispatch(self.voucher.pk, business=self.business, sender=FakeSender(), authorization_id=auth.pk)
        self.assertIn('authorization_request_changed', ctx.exception.codes)

    @DEV_ON
    def test_production_cannot_be_authorized(self):
        FiscalSettings.objects.filter(business=self.business).update(environment='prod')
        with self.assertRaises(emission.EmissionBlocked) as ctx:
            self.authorize()
        self.assertIn('environment_not_dev', ctx.exception.codes)

    def test_provisional_due_date_cannot_be_authorized(self):
        voucher = self.make_draft()  # sin la configuración de prueba DEV
        with DEV_ON, self.assertRaises(emission.EmissionBlocked) as ctx:
            emission.create_dev_authorization(voucher.pk, business=self.business, user=self.user,
                                              plan_api_dev_confirmed=True, arca_not_linked_confirmed=True,
                                              responsable_inscripto_confirmed=True,
                                              billing_scope_confirmed=True)
        self.assertIn('payment_due_date_provisional', ctx.exception.codes)

    def test_dev_sender_requires_switch_and_dev_environment(self):
        with self.assertRaises(dev_emission.DevEmissionUnavailable):
            dev_emission.dev_enqueue_sender(self.business)
        with DEV_ON:
            self.assertTrue(callable(dev_emission.dev_enqueue_sender(self.business)))
            FiscalSettings.objects.filter(business=self.business).update(environment='prod')
            with self.assertRaises(dev_emission.DevEmissionUnavailable):
                dev_emission.dev_enqueue_sender(self.business)


@override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
class ReconcileTests(Base, TestCase):
    def setUp(self):
        self.business = self.setup_business()
        self.voucher = self.make_draft()
        with OPEN_GATE:
            emission.dispatch(self.voucher.pk, business=self.business, sender=FakeSender(exc=TransportTimeout()))
        self.voucher.refresh_from_db()

    def reconcile(self, items=(), **kw):
        return emission.reconcile(self.voucher.pk, business=self.business, transport=ext_ref_transport(items, **kw))

    def test_dev_emitted_match_is_simulated_without_fiscal_validity(self):
        result = self.reconcile([found(self.voucher)])
        self.assertEqual(result.status, V.Status.ISSUED)
        self.voucher.refresh_from_db()
        self.assertEqual((self.voucher.number, self.voucher.cae, self.voucher.fiscal_validity),
                         (7, '', V.FiscalValidity.SIMULATED))

    def test_dev_response_with_cae_goes_to_review(self):
        self.assertEqual(self.reconcile([found(self.voucher, cae='74123456789012')]).status, V.Status.REVIEW)

    def test_production_requires_cae(self):
        V.objects.filter(pk=self.voucher.pk).update(dispatch_environment='prod')
        FiscalSettings.objects.filter(business=self.business).update(environment='prod')
        self.assertEqual(self.reconcile([found(self.voucher)]).status, V.Status.REVIEW)

    def test_not_found_never_frees_it_goes_to_manual_review(self):
        self.assertEqual(self.reconcile().status, V.Status.REVIEW)
        with OPEN_GATE, self.assertRaises(emission.EmissionError):
            emission.dispatch(self.voucher.pk, business=self.business, sender=FakeSender())

    def test_review_can_still_be_confirmed_by_an_exact_match(self):
        self.reconcile()
        self.assertEqual(self.reconcile([found(self.voucher)]).status, V.Status.ISSUED)

    def test_multiple_matches_go_to_review(self):
        self.assertEqual(self.reconcile([found(self.voucher), found(self.voucher, numero=8)]).status, V.Status.REVIEW)

    def test_every_difference_or_missing_field_goes_to_review(self):
        cases = [
            {'total': 1.0}, {'tipo': 'FACTURA A'}, {'punto_venta': 9}, {'external_reference': 'MR-otra'},
            {'status': 'ENVIADO A PROCESAR - CON ERROR'}, {'status': 'DESCONOCIDO'},
        ]
        clients = [{'documento_tipo': 'DNI', 'documento_nro': '99999999'}, {'documento_tipo': 'CUIT', 'documento_nro': DOC},
                   {'documento_tipo': 'DNI'}, {}]
        for over in cases:
            V.objects.filter(pk=self.voucher.pk).update(status=V.Status.UNCERTAIN)
            with self.subTest(over=over):
                self.assertEqual(self.reconcile([found(self.voucher, **over)]).status, V.Status.REVIEW)
        for client in clients:
            V.objects.filter(pk=self.voucher.pk).update(status=V.Status.UNCERTAIN)
            with self.subTest(client=client):
                self.assertEqual(self.reconcile([found(self.voucher, client=client)]).status, V.Status.REVIEW)
        V.objects.filter(pk=self.voucher.pk).update(status=V.Status.UNCERTAIN)
        self.assertEqual(self.reconcile([{'comprobante': found(self.voucher)['comprobante']}]).status, V.Status.REVIEW)

    def test_queued_status_keeps_waiting(self):
        self.assertEqual(self.reconcile([found(self.voucher, status='EN COLA, ESPERANDO APROBACION')]).status,
                         V.Status.QUEUED)
        self.assertEqual(self.reconcile().status, V.Status.QUEUED)  # sin resultados: sigue en cola

    def test_query_failure_changes_nothing(self):
        result = emission.reconcile(self.voucher.pk, business=self.business,
                                    transport=ext_ref_transport(exc=TransportTimeout()))
        self.assertEqual(result.status, V.Status.UNCERTAIN)

    def test_reconcile_uses_same_environment_only(self):
        FiscalSettings.objects.filter(business=self.business).update(environment='prod')
        calls = []
        with self.assertRaises(emission.EnvironmentMismatch):
            emission.reconcile(self.voucher.pk, business=self.business, transport=ext_ref_transport(calls=calls))
        self.assertEqual(calls, [])


@override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
class BusinessIsolationTests(Base, TestCase):
    def setUp(self):
        self.business = self.setup_business('Negocio A')
        self.other = self.setup_business('Negocio B')
        FiscalPointOfSale.objects.get(business=self.other).set_credentials(
            {'apitoken': 'tok-b', 'apikey': 'key-b', 'usertoken': 'usr-b'})
        self.voucher = self.make_draft()

    @OPEN_GATE
    def test_other_business_cannot_dispatch_or_reconcile(self, _):
        sender = FakeSender()
        with self.assertRaises(V.DoesNotExist):
            emission.dispatch(self.voucher.pk, business=self.other, sender=sender)
        self.assertEqual(sender.calls, [])
        emission.dispatch(self.voucher.pk, business=self.business, sender=FakeSender(exc=TransportTimeout()))
        with self.assertRaises(V.DoesNotExist):
            emission.reconcile(self.voucher.pk, business=self.other, transport=ext_ref_transport())

    @OPEN_GATE
    def test_uses_only_own_point_of_sale_credentials(self, _):
        sender = FakeSender()
        emission.dispatch(self.voucher.pk, business=self.business, sender=sender)
        self.assertEqual(sender.calls[0]['apitoken'], FAKE_CREDENTIALS['apitoken'])
        calls = []
        V.objects.filter(pk=self.voucher.pk).update(status=V.Status.UNCERTAIN)
        emission.reconcile(self.voucher.pk, business=self.business, transport=ext_ref_transport(calls=calls))
        self.assertEqual(calls[0]['apitoken'], FAKE_CREDENTIALS['apitoken'])

    @OPEN_GATE
    def test_points_of_sale_of_different_businesses_do_not_block_each_other(self, _):
        emission.dispatch(self.voucher.pk, business=self.business, sender=FakeSender())
        other_voucher = self.make_draft(self.other)
        self.assertEqual(emission.dispatch(other_voucher.pk, business=self.other, sender=FakeSender()).status,
                         V.Status.QUEUED)


@override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
class SaleGuardTests(Base, TestCase):
    def setUp(self):
        self.business = self.setup_business()
        self.user = make_member(self.business)
        self.voucher = self.make_draft()
        self.sale = Sale.objects.get(pk=self.voucher.sale_id)

    def cancel(self):
        from apps.sales.serializers import SaleCancelSerializer
        serializer = SaleCancelSerializer(data={'reason': 'prueba'}, context={'sale': self.sale, 'user': self.user})
        serializer.is_valid(raise_exception=True)
        return serializer.save()

    def test_cancel_with_draft_discards_it(self):
        self.assertEqual(self.cancel().status, Sale.Status.CANCELLED)
        self.voucher.refresh_from_db()
        self.assertEqual((self.voucher.status, self.voucher.discard_reason), (V.Status.DISCARDED, 'Venta anulada.'))

    def test_cancel_blocked_for_each_pending_or_issued_status(self):
        for status in ('sending', 'queued', 'uncertain', 'review', 'issued'):
            V.objects.filter(pk=self.voucher.pk).update(status=status)
            with self.subTest(status=status), self.assertRaises(drf_serializers.ValidationError):
                self.cancel()
            self.sale.refresh_from_db()
            self.assertEqual(self.sale.status, Sale.Status.COMPLETED)

    def test_order_update_of_amounts_blocked_or_discards_draft(self):
        from apps.orders.models import Order
        from apps.orders.serializers import OrderCloseSerializer

        order = Order.objects.create(business=self.business, number=1, sale=self.sale,
                                     total_amount=self.sale.total)
        serializer = OrderCloseSerializer(context={'business': self.business, 'order': order})
        V.objects.filter(pk=self.voucher.pk).update(status='queued')
        with self.assertRaises(drf_serializers.ValidationError):
            serializer._update_existing_sale(self.sale, order=order, payment_method='cash',
                                             discount=D('100'), notes=None)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.discount, D('0'))
        # Sin cambio de importes (solo notas) no hay bloqueo.
        serializer._update_existing_sale(self.sale, order=order, payment_method='cash', discount=D('0'), notes='x')
        V.objects.filter(pk=self.voucher.pk).update(status='draft')
        serializer._update_existing_sale(self.sale, order=order, payment_method='cash', discount=D('100'), notes=None)
        self.voucher.refresh_from_db()
        self.assertEqual(self.voucher.status, V.Status.DISCARDED)

    def test_guard_function(self):
        V.objects.filter(pk=self.voucher.pk).update(status='issued')
        with self.assertRaises(SaleFiscallyLocked):
            guard_sale_change(self.sale, action='cancel')


class WebhookTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.file = Path(self._tmp.name) / 'credenciales.env'
        self.file.write_text('TUSFACTURAS_DEV_WEBHOOK_TOKEN=tok-webhook-ficticio\n', encoding='utf-8')
        self.factory = RequestFactory()

    def post(self, body, token='tok-webhook-ficticio'):
        data = body if isinstance(body, (bytes, str)) else json.dumps(body)
        headers = {'HTTP_TF_WEBHOOKTOKEN': token} if token is not None else {}
        request = self.factory.post('/api/v1/fiscal/dev/webhooks/tusfacturas/', data=data,
                                    content_type='application/json', **headers)
        with override_settings(DEBUG=True, FISCAL_DEV_CREDENTIALS_FILE=str(self.file)):
            return DevTusFacturasWebhookView.as_view()(request)

    def event(self, **over):
        body = {'creado': '11/12/2026 21:00:00', 'evento': 'encolado', 'recurso': 'facturacion',
                'external_reference': 'MR-ficticia', 'intento': 1, 'msg': [], 'hook_id': 'h-1'}
        body.update(over)
        return body

    def test_not_available_without_debug_or_token(self):
        request = self.factory.post('/x', data='{}', content_type='application/json')
        with override_settings(DEBUG=False, FISCAL_DEV_CREDENTIALS_FILE=str(self.file)):
            self.assertEqual(DevTusFacturasWebhookView.as_view()(request).status_code, 404)
        self.file.write_text('', encoding='utf-8')
        self.assertEqual(self.post(self.event()).status_code, 404)

    def test_bad_token_is_rejected_and_not_stored(self):
        self.assertEqual(self.post(self.event(), token='otro').status_code, 401)
        self.assertEqual(self.post(self.event(), token=None).status_code, 401)
        self.assertEqual(FiscalWebhookEvent.objects.count(), 0)

    def test_stored_before_200_and_duplicates_tolerated(self):
        self.assertEqual(self.post(self.event()).status_code, 200)
        response = self.post(self.event(intento=2))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content)['duplicate'])
        event = FiscalWebhookEvent.objects.get()
        self.assertEqual((event.deliveries, event.event, event.environment), (2, 'encolado', 'dev'))

    def test_without_hook_id_deduplicates_by_body(self):
        body = self.event(hook_id='')
        self.post(body)
        self.post(body)
        self.post(self.event(hook_id='', evento='emitido'))
        self.assertEqual(FiscalWebhookEvent.objects.count(), 2)

    def test_invalid_json_is_kept_and_token_never_stored(self):
        self.assertEqual(self.post('no-json tok-webhook-ficticio').status_code, 200)
        self.post(self.event(hook_id='h-2', msg=['tok-webhook-ficticio']))
        dump = json.dumps(list(FiscalWebhookEvent.objects.values('payload', 'raw_excerpt')))
        self.assertNotIn('tok-webhook-ficticio', dump)

    def test_storage_failure_returns_500(self):
        with mock.patch.object(FiscalWebhookEvent.objects, 'get_or_create', side_effect=RuntimeError('db')):
            self.assertEqual(self.post(self.event()).status_code, 500)


@override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
class WebhookDoesNotChangeVoucherTests(Base, TestCase):
    def test_event_links_voucher_without_changing_status(self):
        self.business = self.setup_business()
        voucher = self.make_draft()
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / 'c.env'
            f.write_text('TUSFACTURAS_DEV_WEBHOOK_TOKEN=tok-w\n', encoding='utf-8')
            request = RequestFactory().post('/x', data=json.dumps({'evento': 'emitido', 'hook_id': 'h',
                                                                   'external_reference': voucher.external_reference}),
                                            content_type='application/json', HTTP_TF_WEBHOOKTOKEN='tok-w')
            with override_settings(DEBUG=True, FISCAL_DEV_CREDENTIALS_FILE=str(f)):
                self.assertEqual(DevTusFacturasWebhookView.as_view()(request).status_code, 200)
        self.assertEqual(FiscalWebhookEvent.objects.get().voucher_id, voucher.pk)
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, V.Status.DRAFT)


@override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
class ConcurrencyTests(Base, TransactionTestCase):
    """Dos procesos reales (hilos con conexiones propias) contra PostgreSQL."""

    available_apps = list(settings.INSTALLED_APPS)  # flush con CASCADE (patrón del repo)

    def setUp(self):
        self.business = self.setup_business()
        self.first = self.make_draft()
        self.second = self.make_draft()

    def run_pair(self, ids):
        release = threading.Event()
        sender = FakeSender(before=lambda: release.wait(10))
        results, errors = [], []

        def worker(voucher_id):
            try:
                results.append(emission.dispatch(voucher_id, business=self.business, sender=sender))
            except emission.EmissionError as exc:
                errors.append(exc)
            finally:
                connection.close()

        with OPEN_GATE:
            threads = [threading.Thread(target=worker, args=(pk,)) for pk in ids]
            threads[0].start()
            for _ in range(100):
                if sender.calls:
                    break
                threading.Event().wait(0.05)
            threads[1].start()
            threads[1].join(10)
            release.set()
            threads[0].join(10)
        return sender, results, errors

    def test_two_vouchers_same_point_of_sale(self):
        sender, results, errors = self.run_pair([self.first.pk, self.second.pk])
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual(len(results), 1)
        self.assertEqual([type(e) for e in errors], [emission.PointOfSaleBusy])

    def test_same_voucher_twice(self):
        sender, results, errors = self.run_pair([self.first.pk, self.first.pk])
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertIn('voucher_not_sendable', errors[0].codes)


class EmissionPathTests(TestCase):
    def test_only_the_dev_module_targets_the_enqueue_endpoint(self):
        import apps.fiscal as pkg
        root = Path(pkg.__file__).parent
        for path in root.glob('*.py'):
            text = path.read_text(encoding='utf-8')
            with self.subTest(path=path.name):
                if path.name == 'dev_emission.py':
                    self.assertIn("'/facturacion/nuevo_encola'", text)
                    self.assertNotIn("'/facturacion/nuevo'", text)
                else:
                    self.assertNotIn('/facturacion/nuevo', text)


@override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
class ReplacementAndDateTests(Base, TestCase):
    def setUp(self):
        self.business = self.setup_business()

    def test_reprepare_keeps_old_draft_discarded_with_reason_and_link(self):
        old = self.make_draft()
        result = prepare_invoice(old.sale, payment_condition=201, replace_reason='Nuevo CUIT del emisor.')
        self.assertTrue(result.prepared)
        old.refresh_from_db()
        self.assertEqual(old.status, V.Status.DISCARDED)
        self.assertEqual(old.discard_reason, 'Nuevo CUIT del emisor.')
        self.assertEqual(old.superseded_by_id, result.voucher.pk)
        self.assertNotEqual(old.external_reference, result.voucher.external_reference)
        self.assertEqual(list(result.voucher.supersedes.all()), [old])
        # El borrador viejo conserva su pedido original.
        self.assertEqual(old.snapshot['payload']['comprobante']['total'], result.voucher.snapshot['payload']['comprobante']['total'])

    def test_issue_date_is_argentina_date_not_utc(self):
        from datetime import datetime, timezone as dt_tz
        from apps.fiscal.preparation import argentina_today
        # 01:30 UTC del 12/12 = 22:30 del 11/12 en Argentina.
        at = datetime(2026, 12, 12, 1, 30, tzinfo=dt_tz.utc)
        self.assertEqual(argentina_today(at).isoformat(), '2026-12-11')
        with override_settings(TIME_ZONE='UTC'), mock.patch('apps.fiscal.preparation.timezone.now', return_value=at):
            voucher = self.make_draft()
        self.assertEqual(voucher.snapshot['issue_date'], '2026-12-11')
        self.assertEqual(voucher.snapshot['payload']['comprobante']['fecha'], '11/12/2026')


class IssuerCuitConfigTests(TestCase):
    def test_issuer_cuit_only_from_private_file_and_validated(self):
        from apps.fiscal import dev_credentials as dc
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / 'c.env'
            f.write_text('TUSFACTURAS_DEV_EMISOR_CUIT=20123456785\n', encoding='utf-8')
            self.assertEqual(dc.inspect_file(f).optional_fields['issuer_cuit'], dc.STATUS_BAD_CUIT)
            f.write_text('TUSFACTURAS_DEV_EMISOR_CUIT=30712345671\n', encoding='utf-8')
            self.assertEqual(dc.inspect_file(f).optional_fields['issuer_cuit'], dc.STATUS_OK)
            self.assertEqual(dc.inspect_file(f).unknown_lines, ())
            with override_settings(DEBUG=True, FISCAL_DEV_CREDENTIALS_FILE=str(f)):
                self.assertEqual(dc.load_dev_issuer_cuit(), '30712345671')
            with override_settings(DEBUG=False, FISCAL_DEV_CREDENTIALS_FILE=str(f), FISCAL_DEV_WEBHOOK_RECEIVER=True):
                self.assertEqual(dc.load_dev_issuer_cuit(), '')  # el receptor no lee el CUIT


class WebhookOnlyProcessTests(TestCase):
    def test_urlconf_has_a_single_route(self):
        from config import urls_webhook_dev
        self.assertEqual([str(p.pattern) for p in urls_webhook_dev.urlpatterns],
                         ['api/v1/fiscal/dev/webhooks/tusfacturas/'])

    def test_receiver_works_without_debug_only_in_dedicated_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / 'c.env'
            f.write_text('TUSFACTURAS_DEV_WEBHOOK_TOKEN=tok-w\n', encoding='utf-8')
            body = json.dumps({'evento': 'test', 'recurso': 'test', 'hook_id': 'h-only'})

            def post():
                request = RequestFactory().post('/x', data=body, content_type='application/json',
                                                HTTP_TF_WEBHOOKTOKEN='tok-w')
                return DevTusFacturasWebhookView.as_view()(request).status_code

            with override_settings(DEBUG=False, FISCAL_DEV_CREDENTIALS_FILE=str(f)):
                self.assertEqual(post(), 404)
            with override_settings(DEBUG=False, FISCAL_DEV_CREDENTIALS_FILE=str(f), FISCAL_DEV_WEBHOOK_RECEIVER=True):
                self.assertEqual(post(), 200)
        self.assertEqual(FiscalWebhookEvent.objects.count(), 1)

    def test_dedicated_settings_are_minimal(self):
        text = (Path(settings.BASE_DIR) / 'config' / 'settings_webhook_dev.py').read_text(encoding='utf-8')
        for needle in ("DEBUG = False", "ROOT_URLCONF = 'config.urls_webhook_dev'",
                       "FISCAL_DEV_EMISSION_ENABLED = False", "ADMINS = []"):
            self.assertIn(needle, text)


class CheckScriptTests(TestCase):
    def test_check_script_reports_required_and_optional_without_values(self):
        import contextlib
        import importlib.util
        import io
        script = Path(settings.BASE_DIR).parent / 'scripts' / 'check_tusfacturas_dev.py'
        spec = importlib.util.spec_from_file_location('check_tf_dev', script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / 'c.env'
            f.write_text('TUSFACTURAS_DEV_APIKEY=valor-a\nTUSFACTURAS_DEV_APITOKEN=valor-b\n'
                         'TUSFACTURAS_DEV_USERTOKEN=valor-c\nTUSFACTURAS_DEV_PUNTO_VENTA=1\n'
                         'TUSFACTURAS_DEV_EMISOR_CUIT=30712345671\n', encoding='utf-8')
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = module.main(['--file', str(f)])
        text = out.getvalue()
        self.assertEqual(code, 0)
        self.assertIn('TUSFACTURAS_DEV_EMISOR_CUIT (opcional)', text)
        self.assertIn('TUSFACTURAS_DEV_WEBHOOK_TOKEN (opcional)', text)
        for value in ('valor-a', 'valor-b', 'valor-c', '30712345671'):
            self.assertNotIn(value, text)


@override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
class BillingScopeTests(Base, TestCase):
    PERIOD_ON = override_settings(DEBUG=True, FISCAL_DEV_BILLING_PERIOD_ISSUE_DATE=True)

    def setUp(self):
        self.business = self.setup_business()

    def set_scope(self, scope):
        FiscalPointOfSale.objects.filter(business=self.business).update(billing_scope=scope)

    def blocked(self):
        product = make_product(self.business, sku=f'BS{V.objects.count()}')
        customer = Customer.objects.filter(business=self.business, doc_number=DOC).first() or make_customer(
            self.business, tax_condition='consumer', doc_type='dni', doc_number=DOC)
        sale = make_sale(self.business, [(product, '1', '1210.00')], customer=customer)
        return [i.code for i in prepare_invoice(sale, payment_condition=201).blocking]

    def test_products_only_omits_period(self):
        voucher = self.make_draft()
        self.assertNotIn('periodo_facturado_desde', voucher.snapshot['payload']['comprobante'])
        self.assertEqual(voucher.snapshot['billing_period_rule'], '')

    def test_without_test_rule_period_is_undefined_and_blocks(self):
        for scope in ('products_services', 'services', ''):
            self.set_scope(scope)
            with self.subTest(scope=scope):
                self.assertIn('billing_period_undefined', self.blocked())

    def test_dev_test_rule_sends_period_equal_to_issue_date(self):
        self.set_scope('products_services')
        with self.PERIOD_ON:
            voucher = self.make_draft()
        comp = voucher.snapshot['payload']['comprobante']
        self.assertEqual((comp['periodo_facturado_desde'], comp['periodo_facturado_hasta']), (comp['fecha'], comp['fecha']))
        self.assertEqual(voucher.snapshot['billing_period_rule'], 'dev_test_issue_date_period')

    def test_dev_test_rule_never_outside_dev(self):
        self.set_scope('products_services')
        FiscalSettings.objects.filter(business=self.business).update(environment='prod')
        with self.PERIOD_ON:
            self.assertIn('billing_period_undefined', self.blocked())

    def test_dev_rule_snapshot_refused_outside_dev(self):
        self.set_scope('products_services')
        with self.PERIOD_ON:
            voucher = self.make_draft()
        FiscalSettings.objects.filter(business=self.business).update(environment='prod')
        with self.PERIOD_ON, OPEN_GATE, self.assertRaises(emission.EmissionError) as ctx:
            emission.dispatch(voucher.pk, business=self.business, sender=FakeSender())
        self.assertIn('dev_rule_outside_dev', ctx.exception.codes)

    def test_scope_change_after_preparation_blocks_and_discards(self):
        voucher = self.make_draft()
        self.set_scope('products_services')
        with self.PERIOD_ON, OPEN_GATE, self.assertRaises(emission.EmissionError) as ctx:
            emission.dispatch(voucher.pk, business=self.business, sender=FakeSender())
        self.assertIn('fiscal_data_changed', ctx.exception.codes)
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, V.Status.DISCARDED)


@override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
class WebhookOrderTests(Base, TestCase):
    """Webhooks fuera de orden o repetidos: se guardan todos, ninguno cambia el
    estado; solo la conciliación decide."""

    def test_out_of_order_and_repeated_events_do_not_change_state(self):
        self.business = self.setup_business()
        voucher = self.make_draft()
        with OPEN_GATE:
            emission.dispatch(voucher.pk, business=self.business, sender=FakeSender())
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / 'c.env'
            f.write_text('TUSFACTURAS_DEV_WEBHOOK_TOKEN=tok-w\n', encoding='utf-8')

            def post(event, hook_id, attempt=1):
                body = json.dumps({'evento': event, 'recurso': 'facturacion', 'hook_id': hook_id,
                                   'intento': attempt, 'external_reference': voucher.external_reference})
                request = RequestFactory().post('/x', data=body, content_type='application/json',
                                                HTTP_TF_WEBHOOKTOKEN='tok-w')
                with override_settings(DEBUG=True, FISCAL_DEV_CREDENTIALS_FILE=str(f)):
                    return DevTusFacturasWebhookView.as_view()(request).status_code

            # «emitido» llega antes que «encolado», y luego se repite.
            self.assertEqual([post('emitido', 'h-2'), post('encolado', 'h-1'), post('emitido', 'h-2', 2)],
                             [200, 200, 200])
        events = FiscalWebhookEvent.objects.filter(voucher=voucher)
        self.assertEqual(sorted(events.values_list('event', 'deliveries')), [('emitido', 2), ('encolado', 1)])
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, V.Status.QUEUED)
        # La conciliación es la que resuelve, con coincidencia exacta.
        result = emission.reconcile(voucher.pk, business=self.business,
                                    transport=ext_ref_transport([found(voucher)]))
        self.assertEqual(result.status, V.Status.ISSUED)
