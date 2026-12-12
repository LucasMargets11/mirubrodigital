"""Puerta de envío: qué bloquea cada borrador (sin envío ni red)."""
from decimal import Decimal as D

from django.test import TestCase

from apps.fiscal.constants import PROVIDER_QUESTIONS
from apps.fiscal.emission_gate import draft_operations, send_blockers
from apps.fiscal.models import ElectronicVoucher
from apps.fiscal.preparation import prepare_invoice

from .factories import make_business, make_customer, make_product, make_sale

ALL_CODES = frozenset(q[1] for q in PROVIDER_QUESTIONS)
# P02 pasó a decisión interna (2026-12-11): regla conservadora propia.
GENERAL = {'P01', 'P03', 'P04', 'P05', 'P08'}
NONE = frozenset()


def question_ids(issues):
    return {i.detail['question'] for i in issues if i.code == 'provider_answer_pending'}


def other_codes(issues):
    return {i.code for i in issues if i.code != 'provider_answer_pending'}


class SendBlockersTests(TestCase):
    def setUp(self):
        self.business = make_business()
        self.product = make_product(self.business)
        self.customer = make_customer(self.business, tax_condition='consumer', doc_type='dni', doc_number='30111222')

    def draft(self, sale, payment_condition=201):
        result = prepare_invoice(sale, payment_condition=payment_condition)
        self.assertTrue(result.prepared, [i.code for i in result.blocking])
        return result.voucher

    def test_simple_b_sale_needs_only_general_questions(self):
        voucher = self.draft(make_sale(self.business, [(self.product, '2', '2420.00')], customer=self.customer))
        self.assertEqual(draft_operations(voucher.snapshot), set())
        blockers = send_blockers(voucher, answered=NONE)
        # Operaciones ajenas (C, anónimo, descuento, A a monotributo, plazo,
        # recargo, nota de crédito, numeración) no exigen respuesta.
        self.assertEqual(question_ids(blockers), GENERAL)
        self.assertEqual(other_codes(blockers), {'emission_not_implemented', 'payment_due_date_provisional'})

    def test_operation_questions_apply_only_to_their_operation(self):
        cases = [
            ([(self.product, '1', '1749.98')], None, D('0'), 201, {'P07', 'P10'}),
            ([(self.product, '1', '1210.00')], self.customer, D('121.00'), 201, {'P09'}),
            ([(self.product, '1', '1210.00')], self.customer, D('0'), 202, {'P13'}),
        ]
        for lines, customer, discount, condition, expected in cases:
            voucher = self.draft(make_sale(self.business, lines, customer=customer, discount=discount), condition)
            with self.subTest(expected=expected):
                self.assertEqual(question_ids(send_blockers(voucher, answered=NONE)) - GENERAL, expected)

    def test_a_to_monotributo_and_invoice_c(self):
        mono = make_customer(self.business, tax_condition='monotax', doc_number='20123456786')
        voucher = self.draft(make_sale(self.business, [(self.product, '1', '1210.00')], customer=mono))
        self.assertEqual(question_ids(send_blockers(voucher, answered=NONE)) - GENERAL, {'P12'})

        business_c = make_business('Mono', vat_condition='monotributo', prices_include_vat=None, class_a='')
        product_c = make_product(business_c, 'Rodillo lana', vat_rate=None)
        customer_c = make_customer(business_c, tax_condition='consumer', doc_type='dni', doc_number='30111222')
        voucher_c = self.draft(make_sale(business_c, [(product_c, '1', '150.00')], customer=customer_c))
        self.assertEqual(question_ids(send_blockers(voucher_c, answered=NONE)) - GENERAL, {'P06'})

    def test_validated_operation_does_not_wait_for_out_of_scope_answers(self):
        voucher = self.draft(make_sale(self.business, [(self.product, '2', '2420.00')], customer=self.customer))
        general_codes = frozenset(q[1] for q in PROVIDER_QUESTIONS if q[0] in GENERAL)
        # Con solo las generales respondidas, no queda ninguna pregunta pendiente.
        blockers = send_blockers(voucher, answered=general_codes)
        self.assertEqual(question_ids(blockers), set())
        # Aun así no se envía: F1 no emite y el vencimiento de pago es provisorio.
        self.assertEqual(other_codes(blockers), {'emission_not_implemented', 'payment_due_date_provisional'})

    def test_registered_answers_leave_simple_b_without_questions(self):
        # Respuestas documentadas registradas en PROVIDER_ANSWERED: una Factura B
        # simple ya no espera preguntas, pero sigue sin poder enviarse.
        voucher = self.draft(make_sale(self.business, [(self.product, '2', '2420.00')], customer=self.customer))
        blockers = send_blockers(voucher)
        self.assertEqual(question_ids(blockers), set())
        self.assertIn('emission_not_implemented', other_codes(blockers))

    def test_never_empty_even_with_every_answer(self):
        voucher = self.draft(make_sale(self.business, [(self.product, '1', '1210.00')], customer=self.customer))
        blockers = send_blockers(voucher, answered=ALL_CODES)
        self.assertIn('emission_not_implemented', other_codes(blockers))
        self.assertIn('payment_due_date_provisional', other_codes(blockers))

    def test_non_draft_is_blocked(self):
        voucher = self.draft(make_sale(self.business, [(self.product, '1', '1210.00')], customer=self.customer))
        ElectronicVoucher.objects.filter(pk=voucher.pk).update(status=ElectronicVoucher.Status.DISCARDED)
        voucher.refresh_from_db()
        self.assertIn('voucher_not_draft', other_codes(send_blockers(voucher, answered=ALL_CODES)))
