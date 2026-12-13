from django.db import connection
from django.test import TestCase, override_settings

from apps.fiscal.crypto import FiscalCredentialsError
from apps.fiscal.models import FiscalPointOfSale

from .factories import FAKE_CREDENTIALS, TEST_KEY, make_business


class CredentialStorageTests(TestCase):
    def setUp(self):
        self.business = make_business()
        self.pos = FiscalPointOfSale.objects.get(business=self.business)

    @override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY='')
    def test_without_key_cannot_save_or_use(self):
        with self.assertRaises(FiscalCredentialsError):
            self.pos.set_credentials(FAKE_CREDENTIALS)
        self.pos.refresh_from_db()
        self.assertFalse(self.pos.has_credentials)
        self.pos.credentials_ciphertext = 'gAAAA-cifrado-previo'
        with self.assertRaises(FiscalCredentialsError):
            self.pos.get_credentials()

    @override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY='no-es-fernet')
    def test_invalid_key_cannot_save(self):
        with self.assertRaises(FiscalCredentialsError):
            self.pos.set_credentials(FAKE_CREDENTIALS)

    @override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
    def test_stored_encrypted_and_round_trips(self):
        self.pos.set_credentials(FAKE_CREDENTIALS)
        with connection.cursor() as cursor:
            cursor.execute('SELECT credentials_ciphertext FROM fiscal_fiscalpointofsale WHERE id = %s', [self.pos.pk])
            (stored,) = cursor.fetchone()
        for value in FAKE_CREDENTIALS.values():
            self.assertNotIn(value, stored)
        fresh = FiscalPointOfSale.objects.get(pk=self.pos.pk)
        self.assertEqual(fresh.get_credentials(), FAKE_CREDENTIALS)
        self.assertNotIn('tok-ficticio', repr(fresh) + str(fresh))

    @override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY)
    def test_partial_credentials_rejected(self):
        with self.assertRaises(ValueError):
            self.pos.set_credentials({'apitoken': 'x', 'apikey': '', 'usertoken': 'y'})

    def test_reading_settings_rows_does_not_need_key(self):
        with override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=TEST_KEY):
            self.pos.set_credentials(FAKE_CREDENTIALS)
        with override_settings(FISCAL_PROVIDER_ENCRYPTION_KEY=''):
            fresh = FiscalPointOfSale.objects.get(pk=self.pos.pk)
            self.assertTrue(fresh.has_credentials)
            with self.assertRaises(FiscalCredentialsError):
                fresh.get_credentials()
