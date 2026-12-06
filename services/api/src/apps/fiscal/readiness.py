"""Estado de preparación de la facturación electrónica de un negocio (F1)."""
from __future__ import annotations

from apps.business.models import BusinessBillingProfile
from apps.catalog.models import Product
from apps.customers.models import Customer

from .constants import PROVIDER_ANSWERED, PROVIDER_QUESTIONS
from .crypto import encryption_available
from .models import FiscalPointOfSale, FiscalSettings, ProductFiscalData
from .rules import RECEIVER_CONDITION, is_valid_cuit, only_digits, province_code


def _check(code: str, ok: bool, message: str) -> dict:
    return {'code': code, 'ok': bool(ok), 'message': message}


def business_readiness(business) -> dict:
    fiscal = FiscalSettings.objects.filter(business=business).first()
    profile = BusinessBillingProfile.objects.filter(business=business).first()
    points = list(FiscalPointOfSale.objects.filter(business=business, is_active=True))

    cuit = only_digits(profile.tax_id) if profile else ''
    vat_condition = profile.vat_condition if profile else ''
    checks = [
        _check('settings_exist', fiscal is not None, 'Configuración fiscal creada.'),
        _check('enabled', bool(fiscal and fiscal.enabled), 'Facturación electrónica habilitada.'),
        _check('encryption_key', encryption_available(), 'Clave de cifrado de credenciales configurada.'),
        _check('issuer_cuit', bool(profile and profile.tax_id_type == 'cuit' and is_valid_cuit(profile.tax_id)),
               'CUIT del emisor válido en el perfil de facturación.'),
        _check('issuer_cuit_match', bool(fiscal and cuit and fiscal.issuer_cuit == cuit),
               'CUIT de la configuración fiscal igual al del perfil.'),
        _check('issuer_legal_name', bool(profile and profile.legal_name.strip()), 'Razón social del emisor.'),
        _check('issuer_vat_condition', vat_condition in ('responsable_inscripto', 'monotributo', 'exento'),
               'Condición de IVA del emisor soportada.'),
        _check('activity', bool(fiscal and fiscal.activity.strip() and fiscal.accounting_group.strip()),
               'Rubro y grupo contable.'),
        _check('point_of_sale', bool(points), 'Punto de venta fiscal activo.'),
        _check('point_of_sale_credentials', bool(points) and all(p.has_credentials for p in points),
               'Credenciales cargadas en los puntos de venta activos.'),
    ]
    if vat_condition == 'responsable_inscripto':
        checks += [
            _check('prices_include_vat', bool(fiscal and fiscal.prices_include_vat is True),
                   'Confirmado que los precios cargados incluyen IVA.'),
            _check('class_a_authorization', bool(fiscal and fiscal.class_a_authorization == 'plain'),
                   'Autorización de clase A soportada declarada.'),
        ]
    checks += [
        _check('consumer_threshold', bool(fiscal and fiscal.consumer_identification_threshold is not None),
               'Tope de identificación de consumidor final.'),
        _check('issuer_province', bool(fiscal and fiscal.issuer_province_code), 'Provincia del emisor.'),
    ]

    active_products = Product.objects.filter(business=business, is_active=True)
    complete = ProductFiscalData.objects.filter(business=business, unit_code__isnull=False)
    if vat_condition == 'responsable_inscripto':
        complete = complete.exclude(vat_rate='')
    products_missing = active_products.exclude(pk__in=complete.values('product_id')).count()

    customers = Customer.objects.filter(business=business).only('tax_condition', 'doc_type', 'doc_number', 'province', 'address_line')
    customers_missing = 0
    for customer in customers.iterator():
        if (customer.tax_condition not in RECEIVER_CONDITION
                or customer.doc_type not in ('dni', 'cuit', 'passport')
                or not only_digits(customer.doc_number)
                or not customer.address_line.strip()
                or province_code(customer.province) is None):
            customers_missing += 1

    configured = all(item['ok'] for item in checks)
    return {
        'status': 'configured' if configured else ('not_configured' if fiscal is None else 'incomplete'),
        # F1 no emite: ninguna configuración habilita la emisión.
        'emission_available': False,
        'checks': checks,
        'products_missing_fiscal_data': products_missing,
        'customers_missing_fiscal_data': customers_missing,
        'provider_questions': [
            {'id': qid, 'code': code, 'category': category, 'operation': scope, 'message': message,
             'answered': code in PROVIDER_ANSWERED}
            for qid, code, category, scope, message in PROVIDER_QUESTIONS
        ],
    }
