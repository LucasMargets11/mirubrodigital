"""`numeracion` solo con transporte simulado: ninguna prueba sale a internet."""
import inspect
import json

from django.test import TestCase, override_settings

from apps.fiscal import client as client_module
from apps.fiscal.client import TransportError, TransportTimeout, TusFacturasClient
from apps.fiscal.crypto import FiscalCredentialsError
from apps.fiscal.models import ElectronicVoucherAttempt, FiscalPointOfSale

from .factories import FAKE_CREDENTIALS, TEST_KEY, make_business


class FakeTransport:
    def __init__(self, status=200, body=None, exc=None):
        self.status, self.body, self.exc = status, body, exc
        self.calls = []

    def __call__(self, url, payload, timeout):
        self.calls.append((url, payload, timeout))
        if self.exc:
            raise self.exc
        return self.status, self.body if isinstance(self.body, str) else json.dumps(self.body)


@override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
class NumberingTests(TestCase):
    def setUp(self):
        self.business = make_business()
        self.pos = FiscalPointOfSale.objects.get(business=self.business)
        self.pos.set_credentials(FAKE_CREDENTIALS)

    def run_numbering(self, transport):
        return TusFacturasClient(transport).last_number(self.pos, voucher_type='FACTURA B')

    def assert_attempt_clean(self, attempt_id):
        attempt = ElectronicVoucherAttempt.objects.get(pk=attempt_id)
        text = json.dumps(attempt.request_redacted) + json.dumps(attempt.response_body) + attempt.error_detail
        for value in FAKE_CREDENTIALS.values():
            self.assertNotIn(value, text)
        return attempt

    def test_success(self):
        transport = FakeTransport(body={'error': 'N', 'errores': [''], 'rta': 'OK', 'comprobante': {
            'tipo': 'FACTURA B', 'operacion': 'V', 'punto_venta': 3, 'numero': 41}})
        result = self.run_numbering(transport)
        self.assertTrue(result.verified)
        self.assertEqual(result.last_number, 41)
        url, payload, _ = transport.calls[0]
        self.assertTrue(url.endswith('/facturacion/numeracion'))
        self.assertEqual(payload['comprobante'], {'tipo': 'FACTURA B', 'operacion': 'V', 'punto_venta': '3'})
        self.assertEqual(payload['apitoken'], FAKE_CREDENTIALS['apitoken'])
        attempt = self.assert_attempt_clean(result.attempt_id)
        self.assertEqual(attempt.outcome, 'ok')

    def test_provider_error(self):
        result = self.run_numbering(FakeTransport(body={'error': 'S', 'errores': ['Punto de venta inexistente']}))
        self.assertFalse(result.verified)
        self.assertEqual(result.outcome, 'provider_error')
        self.assertEqual(result.errors, ('Punto de venta inexistente',))
        self.assert_attempt_clean(result.attempt_id)

    def test_timeout_and_network_errors_are_unverified(self):
        for exc, detail in ((TransportTimeout(), 'timeout'), (TransportError('x'), 'transport_error:TransportError')):
            result = self.run_numbering(FakeTransport(exc=exc))
            self.assertEqual(result.outcome, 'unverified')
            self.assertIsNone(result.last_number)
            self.assertEqual(self.assert_attempt_clean(result.attempt_id).error_detail, detail)

    def test_http_errors_and_unreadable_are_unverified(self):
        for transport in (FakeTransport(status=429, body='{}'), FakeTransport(status=500, body='oops'),
                          FakeTransport(body='<html>'), FakeTransport(body={'error': 'N'}),
                          FakeTransport(body={'error': 'N', 'comprobante': {'numero': '41'}})):
            self.assertEqual(self.run_numbering(transport).outcome, 'unverified')

    def test_echoed_credentials_are_redacted(self):
        body = {'error': 'S', 'errores': [f"token {FAKE_CREDENTIALS['usertoken']} inválido"], 'apikey': FAKE_CREDENTIALS['apikey']}
        result = self.run_numbering(FakeTransport(body=body))
        self.assert_attempt_clean(result.attempt_id)

    def test_without_key_fails_before_calling(self):
        transport = FakeTransport(body={})
        with override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=''):
            with self.assertRaises(FiscalCredentialsError):
                self.run_numbering(transport)
        self.assertEqual(transport.calls, [])
        self.assertFalse(ElectronicVoucherAttempt.objects.exists())

    def test_requires_explicit_transport(self):
        with self.assertRaises(ValueError):
            TusFacturasClient(None)

    def test_attempts_are_append_only(self):
        result = self.run_numbering(FakeTransport(exc=TransportTimeout()))
        attempt = ElectronicVoucherAttempt.objects.get(pk=result.attempt_id)
        with self.assertRaises(RuntimeError):
            attempt.save()
        with self.assertRaises(RuntimeError):
            attempt.delete()


class NoEmissionTests(TestCase):
    def test_client_has_no_emission_operation(self):
        public = {name for name in dir(TusFacturasClient) if not name.startswith('_')}
        # Solo consultas: numeración y búsqueda por referencia. Ningún envío.
        self.assertEqual(public, {'NUMBERING_PATH', 'CONSULT_PATH', 'last_number', 'query_numbering',
                                  'query_by_external_reference'})
        source = inspect.getsource(client_module)
        self.assertNotIn('facturacion/nuevo', source)
        self.assertNotIn('nuevo_encola', source)
        from apps.fiscal import http_transport
        transport_source = inspect.getsource(http_transport)
        self.assertNotIn('facturacion/', transport_source)
        self.assertNotIn('retry', transport_source.lower())

    def test_query_numbering_single_call_and_no_secrets(self):
        calls = []

        def transport(url, payload, timeout):
            calls.append(url)
            return 200, json.dumps({'error': 'S', 'errores': [f"token {payload['apitoken']} invalido"]})

        query = TusFacturasClient(transport).query_numbering(
            dict(FAKE_CREDENTIALS), point_of_sale_number=3, voucher_type='FACTURA B')
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].endswith('/facturacion/numeracion'))
        self.assertEqual(query.outcome, ElectronicVoucherAttempt.Outcome.PROVIDER_ERROR)
        text = json.dumps(query.response_clean) + ' '.join(query.errors) + json.dumps(query.request_redacted)
        for value in FAKE_CREDENTIALS.values():
            self.assertNotIn(value, text)
        self.assertEqual(ElectronicVoucherAttempt.objects.count(), 0)

    def test_no_route_calls_the_provider(self):
        import apps.fiscal.views as views_module

        source = inspect.getsource(views_module)
        self.assertNotIn('TusFacturasClient', source)
        self.assertNotIn('facturacion/', source)
