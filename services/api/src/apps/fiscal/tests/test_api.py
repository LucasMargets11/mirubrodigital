from decimal import Decimal as D

from django.test import override_settings
from rest_framework.test import APITestCase

from apps.fiscal.models import ElectronicVoucher, FiscalPointOfSale, FiscalSettings

from .factories import FAKE_CREDENTIALS, OTHER_ISSUER_CUIT, TEST_KEY, make_business, make_member, make_product, make_sale

BASE = '/api/v1/fiscal'


class FiscalApiTests(APITestCase):
    def setUp(self):
        self.business = make_business()
        self.other = make_business('Otro negocio', cuit=OTHER_ISSUER_CUIT)
        self.owner = make_member(self.business, 'owner')
        self.pos = FiscalPointOfSale.objects.get(business=self.business)
        self.other_pos = FiscalPointOfSale.objects.get(business=self.other)

    def login(self, user, business=None):
        self.client.force_authenticate(user=user)
        self.client.cookies['bid'] = str((business or self.business).id)

    @override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
    def test_credentials_write_only(self):
        self.login(self.owner)
        response = self.client.put(f'{BASE}/points-of-sale/{self.pos.pk}/credentials/', FAKE_CREDENTIALS, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()['has_credentials'])
        listing = self.client.get(f'{BASE}/points-of-sale/')
        for body in (response.content, listing.content):
            for value in FAKE_CREDENTIALS.values():
                self.assertNotIn(value.encode(), body)

    @override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY='')
    def test_credentials_rejected_without_key(self):
        self.login(self.owner)
        response = self.client.put(f'{BASE}/points-of-sale/{self.pos.pk}/credentials/', FAKE_CREDENTIALS, format='json')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['code'], 'fiscal_encryption_unavailable')
        self.pos.refresh_from_db()
        self.assertFalse(self.pos.has_credentials)

    @override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
    def test_business_isolation(self):
        self.login(self.owner)
        other_sale = make_sale(self.other, [(make_product(self.other), '1', '121.00')])
        other_product = make_product(self.other, 'Producto ajeno')
        self.assertEqual(self.client.put(f'{BASE}/points-of-sale/{self.other_pos.pk}/credentials/', FAKE_CREDENTIALS, format='json').status_code, 404)
        self.assertEqual(self.client.post(f'{BASE}/sales/{other_sale.pk}/prepare-invoice/', {'payment_condition': 201}, format='json').status_code, 404)
        self.assertEqual(self.client.get(f'{BASE}/sales/{other_sale.pk}/vouchers/').status_code, 404)
        self.assertEqual(self.client.put(f'{BASE}/products/{other_product.pk}/', {'vat_rate': '21'}, format='json').status_code, 404)
        self.other_pos.refresh_from_db()
        self.assertFalse(self.other_pos.has_credentials)
        # Con la cookie del otro negocio, sin membresía, nunca ve sus datos.
        self.login(self.owner, self.other)
        response = self.client.get(f'{BASE}/settings/')
        if response.status_code == 200:
            self.assertNotEqual(response.json()['settings']['issuer_cuit'], OTHER_ISSUER_CUIT)
        else:
            self.assertIn(response.status_code, (403, 404))

    def test_permissions_by_role(self):
        manager = make_member(self.business, 'manager')
        cashier = make_member(self.business, 'cashier')
        sale = make_sale(self.business, [(make_product(self.business), '1', '121.00')])
        for user in (manager, cashier):
            self.login(user)
            self.assertEqual(self.client.get(f'{BASE}/settings/').status_code, 403)
            self.assertEqual(self.client.put(f'{BASE}/points-of-sale/{self.pos.pk}/credentials/', FAKE_CREDENTIALS, format='json').status_code, 403)
        self.login(cashier)
        self.assertEqual(self.client.get(f'{BASE}/readiness/').status_code, 200)
        response = self.client.post(f'{BASE}/sales/{sale.pk}/prepare-invoice/', {'payment_condition': 201}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertFalse(response.json()['emission_available'])
        blocker_codes = {b['code'] for b in response.json()['send_blockers']}
        self.assertTrue({'emission_not_implemented', 'payment_due_date_provisional'} <= blocker_codes)

    def test_settings_and_product_data(self):
        self.login(self.owner)
        response = self.client.put(f'{BASE}/settings/', {'issuer_cuit': '20-1234-56786'}, format='json')
        self.assertEqual(response.status_code, 400)
        response = self.client.put(f'{BASE}/settings/', {'prices_include_vat': None, 'consumer_identification_threshold': '0'}, format='json')
        self.assertEqual(response.status_code, 400)
        product = make_product(self.business, 'Nuevo', vat_rate=None, unit_code=None)
        empty = self.client.get(f'{BASE}/products/{product.pk}/').json()
        self.assertEqual((empty['vat_rate'], empty['unit_code']), ('', None))
        response = self.client.put(f'{BASE}/products/{product.pk}/', {'vat_rate': '10.5', 'unit_code': 5}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['vat_rate'], '10.5')
        self.assertEqual(self.client.put(f'{BASE}/products/{product.pk}/', {'vat_rate': '22'}, format='json').status_code, 400)

    def test_prepare_blocked_returns_reasons_and_saves_nothing(self):
        self.login(self.owner)
        FiscalSettings.objects.filter(business=self.business).update(prices_include_vat=None)
        sale = make_sale(self.business, [(make_product(self.business), '1', '121.00')])
        response = self.client.post(f'{BASE}/sales/{sale.pk}/prepare-invoice/', {'payment_condition': 201}, format='json')
        self.assertEqual(response.status_code, 422)
        self.assertIn('prices_include_vat_pending', [b['code'] for b in response.json()['blocking']])
        self.assertFalse(ElectronicVoucher.objects.exists())

    @override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY='')
    def test_readiness_without_key_and_unconfigured_business(self):
        bare = make_business('Sin configurar', configure=False)
        owner = make_member(bare, 'owner', username='owner-bare')
        self.login(owner, bare)
        response = self.client.get(f'{BASE}/readiness/')
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['status'], 'not_configured')
        self.assertFalse(body['emission_available'])
        self.assertEqual(len(body['provider_questions']), 20)
        from apps.fiscal.constants import PROVIDER_ANSWERED
        self.assertEqual({q['code'] for q in body['provider_questions'] if q['answered']}, set(PROVIDER_ANSWERED))
        checks = {c['code']: c['ok'] for c in body['checks']}
        self.assertFalse(checks['encryption_key'])
        # Sin configuración fiscal ni clave, el resto de la API sigue respondiendo.
        self.assertEqual(self.client.get('/api/v1/sales/').status_code, 200)
        self.assertEqual(self.client.get(f'{BASE}/settings/').json(), {'configured': False, 'settings': None})

    @override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
    def test_readiness_counts_missing_product_data(self):
        self.login(self.owner)
        make_product(self.business, 'Completo')
        make_product(self.business, 'Sin datos', vat_rate=None, unit_code=None)
        make_product(self.business, 'Sin unidad', vat_rate='21', unit_code=None)
        body = self.client.get(f'{BASE}/readiness/').json()
        self.assertEqual(body['products_missing_fiscal_data'], 2)
        self.assertEqual(body['status'], 'incomplete')  # sin credenciales
