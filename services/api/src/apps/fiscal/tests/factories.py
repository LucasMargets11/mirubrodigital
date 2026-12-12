"""Datos de prueba ficticios (CUIT con dígito verificador válido)."""
from __future__ import annotations

from decimal import Decimal

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model

from apps.accounts.models import Membership
from apps.business.models import Business, BusinessBillingProfile, Subscription
from apps.catalog.models import Product
from apps.customers.models import Customer
from apps.fiscal.models import FiscalPointOfSale, FiscalSettings, ProductFiscalData
from apps.sales.models import Sale, SaleItem

ISSUER_CUIT = '20123456786'
OTHER_ISSUER_CUIT = '30712345671'
RECEIVER_CUIT = '27111111117'
TEST_KEY = Fernet.generate_key().decode()
FAKE_CREDENTIALS = {'apitoken': 'tok-ficticio-1', 'apikey': 'key-ficticia-2', 'usertoken': 'usr-ficticio-3'}


def make_business(name='Negocio fiscal', *, vat_condition='responsable_inscripto', cuit=ISSUER_CUIT,
                  configure=True, prices_include_vat=True, class_a='plain', threshold=Decimal('1000000')):
    business = Business.objects.create(name=name)
    Subscription.objects.create(business=business, plan='pro', status='active')
    BusinessBillingProfile.objects.update_or_create(
        business=business,
        defaults={'legal_name': f'{name} SRL', 'tax_id_type': 'cuit', 'tax_id': cuit, 'vat_condition': vat_condition},
    )
    if configure:
        FiscalSettings.objects.create(
            business=business, enabled=True, environment='dev', issuer_cuit=cuit,
            class_a_authorization=class_a, prices_include_vat=prices_include_vat,
            activity='Pinturería', accounting_group='Ventas', issuer_province_code=2,
            consumer_identification_threshold=threshold,
        )
        FiscalPointOfSale.objects.create(business=business, number=3, billing_scope='products')
    return business


def make_member(business, role='owner', username=None):
    User = get_user_model()
    user = User.objects.create_user(username=username or f'{role}-{business.pk}', password='x-ficticio')
    Membership.objects.create(user=user, business=business, role=role)
    return user


def make_product(business, name='Látex interior 4 L', *, vat_rate='21', unit_code=7, sku=''):
    product = Product.objects.create(business=business, name=name, price=Decimal('1000'), sku=sku)
    if vat_rate is not None or unit_code is not None:
        ProductFiscalData.objects.create(
            product=product, business=business, vat_rate=vat_rate or '', unit_code=unit_code,
        )
    return product


def make_customer(business, *, tax_condition='registered', doc_type='cuit', doc_number=RECEIVER_CUIT,
                  province='Buenos Aires', address='Calle Falsa 123'):
    return Customer.objects.create(
        business=business, name='Cliente Ficticio SA', tax_condition=tax_condition, doc_type=doc_type,
        doc_number=doc_number, province=province, address_line=address,
    )


def make_sale(business, lines, *, discount=Decimal('0'), customer=None):
    """`lines`: lista de (producto, cantidad, line_total). El precio unitario
    guardado es line_total / cantidad (como dato de la venta)."""
    number = Sale.objects.filter(business=business).count() + 1
    subtotal = sum((Decimal(total) for _, _, total in lines), Decimal('0'))
    sale = Sale.objects.create(
        business=business, number=number, customer=customer,
        subtotal=subtotal, discount=Decimal(discount), total=subtotal - Decimal(discount),
    )
    for product, quantity, total in lines:
        quantity, total = Decimal(quantity), Decimal(total)
        SaleItem.objects.create(
            sale=sale, product=product, product_name_snapshot=product.name if product else 'Sin producto',
            quantity=quantity, unit_price=(total / quantity).quantize(Decimal('0.01')), line_total=total,
        )
    return sale
