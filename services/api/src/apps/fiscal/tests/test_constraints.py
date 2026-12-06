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
    def test_pending_confirmations_match_registered_questions(self):
        from apps.fiscal.constants import PROVIDER_CONFIRMATIONS_PENDING

        labels = [message.split(':')[0] for _, message in PROVIDER_CONFIRMATIONS_PENDING]
        self.assertEqual(labels, [f'P{n:02d}' for n in range(1, 21)])
        self.assertEqual(len({code for code, _ in PROVIDER_CONFIRMATIONS_PENDING}), 20)
