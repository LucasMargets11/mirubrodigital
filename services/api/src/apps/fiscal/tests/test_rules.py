from django.test import SimpleTestCase

from apps.fiscal.rules import is_valid_cuit, province_code, voucher_class

from .factories import ISSUER_CUIT, OTHER_ISSUER_CUIT, RECEIVER_CUIT


class CuitTests(SimpleTestCase):
    def test_valid_and_invalid(self):
        for value in (ISSUER_CUIT, OTHER_ISSUER_CUIT, RECEIVER_CUIT, '20-12345678-6'):
            self.assertTrue(is_valid_cuit(value), value)
        for value in ('20123456787', '2012345678', '', None, '20.12345678.6', 'ab123456786'):
            self.assertFalse(is_valid_cuit(value), value)


class ProvinceTests(SimpleTestCase):
    def test_exact_names_only(self):
        self.assertEqual(province_code('Buenos Aires'), 2)
        self.assertEqual(province_code('  córdoba '), 6)
        self.assertEqual(province_code('Ciudad Autónoma de Buenos Aires'), 1)
        self.assertIsNone(province_code('CABA'))
        self.assertIsNone(province_code('Bs As'))
        self.assertIsNone(province_code(''))


class VoucherClassMatrixTests(SimpleTestCase):
    def cls(self, issuer, receiver, auth='plain'):
        letter, issues = voucher_class(
            issuer_vat_condition=issuer, class_a_authorization=auth, receiver_condition=receiver,
        )
        return letter, [issue.code for issue in issues]

    def test_registered_issuer(self):
        self.assertEqual(self.cls('responsable_inscripto', 'RI'), ('A', []))
        # ARCA: RI → monotributista es clase A (leyenda impresa por el proveedor).
        self.assertEqual(self.cls('responsable_inscripto', 'M'), ('A', []))
        self.assertEqual(self.cls('responsable_inscripto', 'CF'), ('B', []))
        self.assertEqual(self.cls('responsable_inscripto', 'E'), ('B', []))

    def test_class_a_variants_and_missing_authorization_block(self):
        for auth, code in (('cbu', 'class_a_variant_unsupported'), ('retention', 'class_a_variant_unsupported'),
                           ('', 'class_a_authorization_missing'), ('none', 'class_a_authorization_missing')):
            for receiver in ('RI', 'M'):
                self.assertEqual(self.cls('responsable_inscripto', receiver, auth), (None, [code]))
        # B no depende de la autorización A.
        self.assertEqual(self.cls('responsable_inscripto', 'CF', ''), ('B', []))

    def test_monotributo_and_exempt_issue_c(self):
        for issuer in ('monotributo', 'exento'):
            for receiver in ('RI', 'M', 'CF', 'E'):
                self.assertEqual(self.cls(issuer, receiver, ''), ('C', []))

    def test_unsupported_cases_block(self):
        for issuer in ('consumidor_final', 'no_responsable', ''):
            self.assertEqual(self.cls(issuer, 'CF'), (None, ['issuer_condition_unsupported']))
        for receiver in ('CDEX', 'IVNA', '', None):
            self.assertEqual(self.cls('responsable_inscripto', receiver), (None, ['receiver_condition_unsupported']))
