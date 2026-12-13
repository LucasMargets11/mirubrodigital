"""Exclusión persistida entre procesos (diseño §5.1)."""
from decimal import Decimal as D

from django.db import IntegrityError, transaction
from django.test import TestCase

from apps.accounts.rbac import SERVICE_ROLE_PERMISSIONS
from apps.fiscal.models import ElectronicVoucher, FiscalPointOfSale
from apps.fiscal.preparation import prepare_invoice

from .factories import make_business, make_product, make_sale


class PendingVoucherExclusionTests(TestCase):
    def setUp(self):
        self.business = make_business()
        self.product = make_product(self.business)
        self.pos = FiscalPointOfSale.objects.get(business=self.business)

    def draft(self):
        sale = make_sale(self.business, [(self.product, '1', '121.00')])
        return prepare_invoice(sale, payment_condition=201).voucher

    def test_only_one_unresolved_voucher_per_point_of_sale(self):
        first, second = self.draft(), self.draft()
        for state in ElectronicVoucher.PENDING_RESOLUTION:
            ElectronicVoucher.objects.filter(pk=first.pk).update(status=state)
            for other_state in ElectronicVoucher.PENDING_RESOLUTION:
                with self.assertRaises(IntegrityError), transaction.atomic():
                    ElectronicVoucher.objects.filter(pk=second.pk).update(status=other_state)
        # Resuelto el primero, el punto de venta vuelve a quedar libre.
        ElectronicVoucher.objects.filter(pk=first.pk).update(status=ElectronicVoucher.Status.ISSUED)
        ElectronicVoucher.objects.filter(pk=second.pk).update(status=ElectronicVoucher.Status.SENDING)

    def test_one_active_invoice_per_sale_in_database(self):
        voucher = self.draft()
        clone = {f.attname: getattr(voucher, f.attname) for f in ElectronicVoucher._meta.concrete_fields if f.attname != 'id'}
        clone['external_reference'] = 'MR-otra-referencia'
        with self.assertRaises(IntegrityError), transaction.atomic():
            ElectronicVoucher.objects.create(**clone)


class FiscalPermissionTests(TestCase):
    def test_manage_fiscal_settings_only_owner_and_admin(self):
        roles = SERVICE_ROLE_PERMISSIONS['gestion']
        holders = sorted(role for role, perms in roles.items() if 'manage_fiscal_settings' in perms)
        self.assertEqual(holders, ['admin', 'owner'])


class ProviderQuestionsTests(TestCase):
    def test_questions_are_classified(self):
        from apps.fiscal.constants import PROVIDER_ANSWERED, PROVIDER_QUESTIONS

        self.assertEqual([q[0] for q in PROVIDER_QUESTIONS], [f'P{n:02d}' for n in range(1, 21)])
        self.assertEqual(len({q[1] for q in PROVIDER_QUESTIONS}), 20)
        by_category = {}
        for qid, _, category, scope, _ in PROVIDER_QUESTIONS:
            by_category.setdefault(category, []).append(qid)
            # Solo las de operación declaran a qué operación afectan.
            self.assertEqual(scope is not None, category == 'operation', qid)
        self.assertEqual(by_category['general'], ['P01', 'P03', 'P04', 'P05', 'P08'])
        self.assertEqual(by_category['operation'], ['P06', 'P07', 'P09', 'P10', 'P11', 'P12', 'P13', 'P15', 'P18'])
        self.assertEqual(by_category['internal'], ['P02', 'P14', 'P16', 'P17', 'P19', 'P20'])
        # Respondidas por documentación/observación el 2026-12-11 (todas las generales y P11).
        codes = {q[0]: q[1] for q in PROVIDER_QUESTIONS}
        self.assertEqual(PROVIDER_ANSWERED, frozenset(codes[q] for q in ('P01', 'P03', 'P04', 'P05', 'P08', 'P11')))
