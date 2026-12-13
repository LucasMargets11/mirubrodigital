import tempfile
from pathlib import Path

from django.test import SimpleTestCase, override_settings

from apps.fiscal import dev_credentials as dc

FAKE = {
    'TUSFACTURAS_DEV_APIKEY': 'key-ficticia-dev',
    'TUSFACTURAS_DEV_APITOKEN': 'tok-ficticio-dev==',
    'TUSFACTURAS_DEV_USERTOKEN': 'usr-ficticio-dev',
    'TUSFACTURAS_DEV_PUNTO_VENTA': '7',
}


class DevCredentialsTests(SimpleTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / 'credenciales.env'

    def write(self, values=None, extra=''):
        values = FAKE if values is None else values
        body = '# comentario\n' + ''.join(f'{k}={v}\n' for k, v in values.items()) + extra
        self.path.write_text(body, encoding='utf-8')

    def test_complete_file(self):
        self.write()
        report = dc.inspect_file(self.path)
        self.assertTrue(report.complete)
        self.assertEqual(set(report.fields.values()), {dc.STATUS_OK})

    def test_template_is_incomplete(self):
        self.write({k: '' for k in FAKE})
        report = dc.inspect_file(self.path)
        self.assertFalse(report.complete)
        self.assertEqual(set(report.fields.values()), {dc.STATUS_EMPTY})

    def test_missing_file(self):
        self.assertFalse(dc.inspect_file(self.path).path_exists)

    def test_invalid_values_never_reported(self):
        values = dict(FAKE, TUSFACTURAS_DEV_PUNTO_VENTA='0', TUSFACTURAS_DEV_APIKEY='"con-comillas"')
        values.pop('TUSFACTURAS_DEV_USERTOKEN')
        self.write(values, extra='token-suelto-secreto\nOTRA=valor-secreto\n')
        report = dc.inspect_file(self.path)
        self.assertEqual(report.fields['punto_venta'], dc.STATUS_BAD_POS)
        self.assertEqual(report.fields['apikey'], dc.STATUS_QUOTED)
        self.assertEqual(report.fields['usertoken'], dc.STATUS_MISSING)
        self.assertFalse(report.complete)
        self.assertNotIn('secreto', repr(report))

    def test_bom_is_accepted(self):
        self.path.write_bytes(b'\xef\xbb\xbf' + ''.join(f'{k}={v}\n' for k, v in FAKE.items()).encode())
        self.assertTrue(dc.inspect_file(self.path).complete)

    @override_settings(DEBUG=False)
    def test_load_refused_without_debug(self):
        self.write()
        with override_settings(FISCAL_DEV_CREDENTIALS_FILE=str(self.path)):
            with self.assertRaises(dc.DevCredentialsError):
                dc.load_dev_credentials()

    @override_settings(DEBUG=True, FISCAL_DEV_CREDENTIALS_FILE='')
    def test_load_refused_without_setting(self):
        with self.assertRaises(dc.DevCredentialsError):
            dc.load_dev_credentials()

    @override_settings(DEBUG=True)
    def test_load_and_repr_hides_values(self):
        self.write()
        with override_settings(FISCAL_DEV_CREDENTIALS_FILE=str(self.path)):
            creds = dc.load_dev_credentials()
        self.assertEqual(creds.point_of_sale, 7)
        self.assertEqual(creds.provider_credentials()['apitoken'], 'tok-ficticio-dev==')
        for secret in ('key-ficticia', 'tok-ficticio', 'usr-ficticio'):
            self.assertNotIn(secret, repr(creds))
            self.assertNotIn(secret, str(creds))

    @override_settings(DEBUG=True)
    def test_incomplete_error_names_fields_only(self):
        self.write(dict(FAKE, TUSFACTURAS_DEV_APIKEY=''))
        with override_settings(FISCAL_DEV_CREDENTIALS_FILE=str(self.path)):
            with self.assertRaises(dc.DevCredentialsError) as ctx:
                dc.load_dev_credentials()
        self.assertIn('apikey', str(ctx.exception))
        self.assertNotIn('ficticio', str(ctx.exception))

    def test_file_inside_repository_is_rejected(self):
        inside = Path(dc.__file__).resolve()
        self.assertTrue(dc.is_inside_repository(inside))
        self.assertTrue(dc.inspect_file(inside).inside_repository)
