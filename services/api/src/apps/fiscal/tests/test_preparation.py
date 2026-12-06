"""Preparación del comprobante desde la venta guardada (sin emisión)."""
from decimal import Decimal as D

from django.test import TestCase

from apps.cash.models import Payment
from apps.fiscal.models import ElectronicVoucher, FiscalPointOfSale, FiscalSettings, ProductFiscalData
from apps.fiscal.preparation import prepare_invoice
from apps.sales.models import Sale

from .factories import make_business, make_customer, make_product, make_sale


def codes(result):
    return sorted(issue.code for issue in result.blocking)


class PrepareInvoiceTests(TestCase):
    def setUp(self):
        self.business = make_business()
        self.product = make_product(self.business)

    def prepare(self, sale, **kwargs):
        kwargs.setdefault('payment_condition', 201)
        return prepare_invoice(sale, **kwargs)

    def test_b_to_anonymous_consumer_uses_sale_amounts_not_catalog(self):
        sale = make_sale(self.business, [(self.product, '1.75', '1749.98')])
        self.product.price = D('5000')
        self.product.save(update_fields=['price'])

        result = self.prepare(sale)

        self.assertTrue(result.prepared, codes(result))
        voucher = result.voucher
        self.assertEqual(voucher.voucher_type, 'FACTURA B')
        self.assertEqual(voucher.status, ElectronicVoucher.Status.DRAFT)
        self.assertEqual((voucher.net_total, voucher.vat_total, voucher.total), (D('1446.26'), D('303.72'), D('1749.98')))
        self.assertEqual(voucher.total_difference, D('0'))
        item = voucher.snapshot['payload']['comprobante']['detalle'][0]
        self.assertEqual(item['cantidad'], '1.75')
        self.assertEqual(item['producto']['precio_unitario_sin_iva'], '826.437')
        self.assertEqual(item['producto']['alicuota'], '21')
        self.assertEqual(item['producto']['unidad_medida'], '7')
        self.assertEqual(item['afecta_stock'], 'N')
        self.assertEqual(item['producto']['actualiza_precio'], 'N')
        self.assertEqual(voucher.snapshot['payload']['cliente']['condicion_iva'], 'CF')
        self.assertEqual(voucher.snapshot['items'][0]['vat_rate'], '21')
        self.assertEqual(voucher.snapshot['operations'], ['anonymous_consumer', 'unit_price_3_decimals'])
        self.assertTrue(voucher.external_reference.startswith('MR-'))
        # Vencimiento de pago provisorio; el del CAE solo llega con la respuesta fiscal.
        comprobante = voucher.snapshot['payload']['comprobante']
        self.assertEqual(comprobante['vencimiento'], comprobante['fecha'])
        self.assertEqual(voucher.snapshot['payment_due_date_rule'], 'provisional_issue_date')
        self.assertEqual(voucher.snapshot['payment_due_date'], voucher.snapshot['issue_date'])
        self.assertIsNone(voucher.cae_due_date)
        self.assertEqual(voucher.cae, '')
        self.assertIsNone(voucher.number)

    def test_snapshot_has_no_credentials(self):
        pos = FiscalPointOfSale.objects.get(business=self.business)
        pos.credentials_ciphertext = 'cifrado-ficticio'
        pos.save()
        result = self.prepare(make_sale(self.business, [(self.product, '1', '121.00')]))
        text = str(result.voucher.snapshot)
        for key in ('apitoken', 'apikey', 'usertoken', 'cifrado-ficticio'):
            self.assertNotIn(key, text)

    def test_a_to_registered_and_monotributo_customers(self):
        for condition in ('registered', 'monotax'):
            customer = make_customer(self.business, tax_condition=condition, doc_number='27111111117' if condition == 'registered' else '20123456786')
            result = self.prepare(make_sale(self.business, [(self.product, '1', '1210.00')], customer=customer))
            self.assertTrue(result.prepared, codes(result))
            self.assertEqual(result.voucher.voucher_type, 'FACTURA A')
            cliente = result.voucher.snapshot['payload']['cliente']
            self.assertEqual(cliente['documento_tipo'], 'CUIT')
            self.assertEqual(cliente['provincia'], '2')
            self.assertEqual(cliente['condicion_iva'], 'RI' if condition == 'registered' else 'M')

    def test_several_rates_exempt_untaxed(self):
        rates = [('21', '121.00', '1'), ('10.5', '221.00', '2'), ('-1', '50.00', '1'), ('-2', '30.00', '1')]
        lines = [(make_product(self.business, f'Producto {rate}', vat_rate=rate), qty, total) for rate, total, qty in rates]
        result = self.prepare(make_sale(self.business, lines))
        self.assertTrue(result.prepared, codes(result))
        self.assertEqual((result.voucher.net_total, result.voucher.vat_total, result.voucher.total),
                         (D('380.00'), D('42.00'), D('422.00')))

    def test_single_rate_discount_becomes_net_bonificacion(self):
        sale = make_sale(self.business, [(self.product, '1', '1210.00'), (self.product, '2', '2420.00')], discount=D('363.00'))
        result = self.prepare(sale)
        self.assertTrue(result.prepared, codes(result))
        self.assertEqual(result.voucher.snapshot['payload']['comprobante']['bonificacion'], '300.00')
        self.assertEqual(result.voucher.total, D('3267.00'))

    def test_invoice_c_for_monotributo_issuer(self):
        business = make_business('Mono', vat_condition='monotributo', prices_include_vat=None, class_a='')
        unit_only = make_product(business, 'Rodillo lana', vat_rate=None, unit_code=7)
        other = make_product(business, 'Pincel N 10', vat_rate=None, unit_code=7)
        sale = make_sale(business, [(unit_only, '1.5', '150.00'), (other, '3', '100.00')], discount=D('10.00'))
        result = self.prepare(sale)
        self.assertTrue(result.prepared, codes(result))
        self.assertEqual(result.voucher.voucher_type, 'FACTURA C')
        self.assertEqual(result.voucher.vat_total, D('0'))
        self.assertEqual(result.voucher.total, D('240.00'))
        self.assertEqual(result.voucher.snapshot['payload']['comprobante']['bonificacion'], '10.00')

    def test_small_rounding_difference_is_warning(self):
        sale = make_sale(self.business, [(self.product, '10', '123.45')])
        result = self.prepare(sale)
        self.assertTrue(result.prepared, codes(result))
        self.assertEqual(result.voucher.total, D('123.44'))
        self.assertEqual(result.voucher.total_difference, D('-0.01'))
        self.assertEqual([w.code for w in result.warnings], ['total_rounding_difference'])
        self.assertEqual(result.voucher.snapshot['warnings'][0]['code'], 'total_rounding_difference')

    def test_large_rounding_difference_blocks(self):
        result = self.prepare(make_sale(self.business, [(self.product, '1000', '1234.00')]))
        self.assertEqual(codes(result), ['total_difference_exceeded'])
        self.assertEqual(result.calculation['total'], '1234.20')

    def test_preparation_does_not_modify_sale_or_payments(self):
        sale = make_sale(self.business, [(self.product, '10', '123.45')])
        before = Sale.objects.values().get(pk=sale.pk)
        items_before = list(sale.items.values())
        payments_before = Payment.objects.count()
        self.prepare(sale)
        self.assertEqual(Sale.objects.values().get(pk=sale.pk), before)
        self.assertEqual(list(sale.items.values()), items_before)
        self.assertEqual(Payment.objects.count(), payments_before)

    def test_reprepare_discards_previous_draft(self):
        sale = make_sale(self.business, [(self.product, '1', '121.00')])
        first = self.prepare(sale).voucher
        second = self.prepare(sale).voucher
        first.refresh_from_db()
        self.assertEqual(first.status, ElectronicVoucher.Status.DISCARDED)
        self.assertEqual(second.status, ElectronicVoucher.Status.DRAFT)
        self.assertNotEqual(first.external_reference, second.external_reference)

    def test_unresolved_invoice_blocks_new_preparation(self):
        sale = make_sale(self.business, [(self.product, '1', '121.00')])
        voucher = self.prepare(sale).voucher
        for state in ('sending', 'uncertain', 'review', 'issued'):
            ElectronicVoucher.objects.filter(pk=voucher.pk).update(status=state)
            self.assertEqual(codes(self.prepare(sale)), ['invoice_already_in_progress'])

    def test_explicit_blocks(self):
        fiscal = FiscalSettings.objects.get(business=self.business)
        plain = make_sale(self.business, [(self.product, '1', '121.00')])
        fiscal.prices_include_vat = None
        fiscal.save()
        self.assertIn('prices_include_vat_pending', codes(self.prepare(plain)))
        fiscal.prices_include_vat = False
        fiscal.save()
        self.assertIn('prices_exclude_vat_unsupported', codes(self.prepare(plain)))
        fiscal.prices_include_vat = True
        fiscal.save()

        no_data = make_product(self.business, 'Sin datos fiscales', vat_rate=None, unit_code=None)
        self.assertEqual(codes(self.prepare(make_sale(self.business, [(no_data, '1', '10.00')]))),
                         ['product_unit_missing', 'product_vat_rate_missing'])
        rate_only = make_product(self.business, 'Solo alícuota', vat_rate='21', unit_code=None)
        self.assertEqual(codes(self.prepare(make_sale(self.business, [(rate_only, '1', '10.00')]))), ['product_unit_missing'])

        other = make_customer(self.business, tax_condition='other')
        self.assertIn('receiver_condition_missing', codes(self.prepare(make_sale(self.business, [(self.product, '1', '10.00')], customer=other))))

        bad_cuit = make_customer(self.business, doc_number='27111111118')
        self.assertIn('receiver_cuit_invalid', codes(self.prepare(make_sale(self.business, [(self.product, '1', '10.00')], customer=bad_cuit))))

        dni_ri = make_customer(self.business, doc_type='dni', doc_number='30111222')
        self.assertIn('class_a_requires_cuit', codes(self.prepare(make_sale(self.business, [(self.product, '1', '10.00')], customer=dni_ri))))

        no_province = make_customer(self.business, tax_condition='consumer', doc_type='dni', doc_number='30111223', province='CABA')
        self.assertIn('receiver_province_unknown', codes(self.prepare(make_sale(self.business, [(self.product, '1', '10.00')], customer=no_province))))

        ten = make_product(self.business, 'Diez y medio', vat_rate='10.5')
        multi = make_sale(self.business, [(self.product, '1', '121.00'), (ten, '1', '110.50')], discount=D('10.00'))
        self.assertEqual(codes(self.prepare(multi)), ['discount_multiple_rates_unsupported'])

        surcharge = make_sale(self.business, [(self.product, '1', '121.00')], discount=D('-10.00'))
        self.assertIn('sale_surcharge_unsupported', codes(self.prepare(surcharge)))

        cancelled = make_sale(self.business, [(self.product, '1', '121.00')])
        cancelled.status = Sale.Status.CANCELLED
        cancelled.save()
        self.assertIn('sale_not_completed', codes(self.prepare(cancelled)))

        inconsistent = make_sale(self.business, [(self.product, '1', '121.00')])
        Sale.objects.filter(pk=inconsistent.pk).update(subtotal=D('120.00'))
        inconsistent.refresh_from_db()
        self.assertIn('sale_subtotal_mismatch', codes(self.prepare(inconsistent)))

        self.assertIn('payment_condition_required',
                      codes(self.prepare(make_sale(self.business, [(self.product, '1', '121.00')]), payment_condition=999)))
        self.assertFalse(ElectronicVoucher.objects.filter(business=self.business).exists())

    def test_class_a_authorization_variants_block(self):
        fiscal = FiscalSettings.objects.get(business=self.business)
        customer = make_customer(self.business)
        for auth, code in (('cbu', 'class_a_variant_unsupported'), ('', 'class_a_authorization_missing')):
            fiscal.class_a_authorization = auth
            fiscal.save()
            sale = make_sale(self.business, [(self.product, '1', '121.00')], customer=customer)
            self.assertIn(code, codes(self.prepare(sale)))

    def test_consumer_threshold(self):
        fiscal = FiscalSettings.objects.get(business=self.business)
        fiscal.consumer_identification_threshold = None
        fiscal.save()
        sale = make_sale(self.business, [(self.product, '1', '121.00')])
        self.assertEqual(codes(self.prepare(sale)), ['consumer_threshold_missing'])
        fiscal.consumer_identification_threshold = D('100.00')
        fiscal.save()
        self.assertEqual(codes(self.prepare(sale)), ['consumer_identification_required'])

    def test_issuer_cuit_mismatch_and_disabled(self):
        fiscal = FiscalSettings.objects.get(business=self.business)
        fiscal.issuer_cuit = '30712345671'
        fiscal.save()
        sale = make_sale(self.business, [(self.product, '1', '121.00')])
        self.assertIn('issuer_cuit_mismatch', codes(self.prepare(sale)))
        fiscal.enabled = False
        fiscal.save()
        self.assertEqual(codes(self.prepare(sale)), ['fiscal_disabled'])

    def test_other_business_product_fiscal_data_is_ignored(self):
        other = make_business('Otro negocio', cuit='30712345671')
        foreign = make_product(other, 'Producto ajeno', vat_rate='21')
        ProductFiscalData.objects.filter(product=foreign).update(business=self.business)
        # Los datos fiscales se buscan por producto y negocio de la venta.
        sale = make_sale(other, [(foreign, '1', '121.00')])
        self.assertIn('product_unit_missing', codes(self.prepare(sale)))
