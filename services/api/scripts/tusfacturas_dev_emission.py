"""Primera emisión SIMULADA en TusFacturasAPP API DEV, en tres pasos separados.

    preparar   Crea (o reutiliza) cliente y producto ficticios en la base local,
               toma el CUIT del emisor del archivo privado
               (TUSFACTURAS_DEV_EMISOR_CUIT), usa la fecha vigente de Argentina y
               prepara el borrador. Con --reemplaza, vuelve a preparar esa venta: el
               borrador anterior queda descartado con motivo y vínculo. Sin red.
    autorizar  Registra la autorización ÚNICA para el pedido revisado (exige
               el SHA-256 impreso por «preparar» y las dos confirmaciones del
               panel). Carga las credenciales cifradas en el punto de venta. Sin red.
    emitir     UNA solicitud a /facturacion/nuevo_encola con esa autorización.
               Sin --ejecutar no sale a la red. Nunca reintenta.
    conciliar  UNA consulta EXT_REF (no consume cupo). Sin --ejecutar no sale a la red.

Solo con DEBUG=True, ambiente DEV y la base local. Nunca imprime credenciales.
El resultado de API DEV es simulado y no tiene validez fiscal.

Uso (desde services/api, con las variables de README del paso):
    python scripts/tusfacturas_dev_emission.py preparar [--reemplaza <comprobante>]
    python scripts/tusfacturas_dev_emission.py autorizar --comprobante <id> --sha256 <hash> \
        --plan-api-dev-confirmado --arca-no-enlazado --responsable-inscripto --configuracion-pdv-confirmada
    python scripts/tusfacturas_dev_emission.py emitir --autorizacion <id> --ejecutar
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import uuid
from decimal import Decimal
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / 'src'
sys.path.insert(0, str(SRC))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

FICTITIOUS_ISSUER_CUIT = '20123456786'  # el de pruebas: se rechaza como emisor del paquete
EXPECTED_TOTAL = '1210.00'
FICTITIOUS_RECEIVER_DNI = '20111222'
BUSINESS_NAME = 'DEV TusFacturas (ficticio)'
OPERATOR_USERNAME = 'dev-fiscal-operador'
KEY_FILE_NAME = 'clave-cifrado-dev.key'


def _private_dir() -> Path:
    from apps.fiscal.dev_credentials import default_path

    configured = os.environ.get('FISCAL_DEV_CREDENTIALS_FILE') or str(default_path())
    return Path(configured).expanduser().parent


def _ensure_encryption_key() -> None:
    """Clave Fernet solo para la base local de desarrollo, en la carpeta privada.
    Se crea una única vez (creación exclusiva: nunca sobrescribe)."""
    if os.environ.get('FISCAL_PROVIDER_ENCRYPTION_KEY'):
        return
    from cryptography.fernet import Fernet

    path = _private_dir() / KEY_FILE_NAME
    if not path.exists():
        with open(path, 'x', encoding='ascii') as fh:
            fh.write(Fernet.generate_key().decode())
    os.environ['FISCAL_PROVIDER_ENCRYPTION_KEY'] = path.read_text(encoding='ascii').strip()


def _setup():
    _ensure_encryption_key()
    import django

    django.setup()
    from django.conf import settings

    if not settings.DEBUG:
        sys.exit('Solo con DJANGO_DEBUG=True.')
    host = settings.DATABASES['default'].get('HOST')
    if host not in ('127.0.0.1', 'localhost'):
        sys.exit('Solo contra una base local (127.0.0.1).')


def _seed(issuer_cuit: str, point_of_sale_number: int):
    from django.contrib.auth import get_user_model

    from apps.accounts.models import Membership
    from apps.business.models import Business, BusinessBillingProfile, Subscription
    from apps.catalog.models import Product
    from apps.customers.models import Customer
    from apps.fiscal.models import FiscalPointOfSale, FiscalSettings, ProductFiscalData

    business, _ = Business.objects.get_or_create(name=BUSINESS_NAME)
    Subscription.objects.get_or_create(business=business, defaults={'plan': 'pro', 'status': 'active'})
    BusinessBillingProfile.objects.update_or_create(business=business, defaults={
        'legal_name': 'Emisor ficticio DEV', 'tax_id_type': 'cuit', 'tax_id': issuer_cuit,
        'vat_condition': 'responsable_inscripto'})
    FiscalSettings.objects.update_or_create(business=business, defaults={
        'enabled': True, 'environment': 'dev', 'issuer_cuit': issuer_cuit,
        'class_a_authorization': 'plain', 'prices_include_vat': True, 'activity': 'Pruebas',
        'accounting_group': 'Ventas', 'issuer_province_code': 2,
        'consumer_identification_threshold': Decimal('1000000')})
    pos, _ = FiscalPointOfSale.objects.get_or_create(business=business, defaults={'number': point_of_sale_number})
    # Configuración real del PDV en el panel, declarada por el operador el 2026-12-11.
    scope = FiscalPointOfSale.BillingScope.PRODUCTS_SERVICES
    if pos.number != point_of_sale_number or pos.billing_scope != scope:
        pos.number, pos.billing_scope = point_of_sale_number, scope
        pos.save(update_fields=['number', 'billing_scope'])
    User = get_user_model()
    user, created = User.objects.get_or_create(username=OPERATOR_USERNAME)
    if created:
        user.set_unusable_password()
        user.save()
    Membership.objects.get_or_create(user=user, business=business, defaults={'role': 'owner'})
    product, _ = Product.objects.get_or_create(business=business, sku='DEV-PRUEBA-1', defaults={
        'name': 'Producto de prueba DEV', 'price': Decimal('1210')})
    ProductFiscalData.objects.get_or_create(product=product, business=business,
                                            defaults={'vat_rate': '21', 'unit_code': 7})
    customer, _ = Customer.objects.get_or_create(business=business, doc_number=FICTITIOUS_RECEIVER_DNI, defaults={
        'name': 'Consumidor Ficticio DEV', 'tax_condition': 'consumer', 'doc_type': 'dni',
        'province': 'Buenos Aires', 'address_line': 'Calle Ficticia 123'})
    return business, user, product, customer


def _new_sale(business, product, customer):
    from apps.sales.models import Sale, SaleItem

    number = (Sale.objects.filter(business=business).order_by('-number').values_list('number', flat=True).first() or 0) + 1
    total = Decimal('1210.00')
    sale = Sale.objects.create(business=business, number=number, customer=customer,
                               subtotal=total, discount=Decimal('0'), total=total)
    SaleItem.objects.create(sale=sale, product=product, product_name_snapshot=product.name,
                            quantity=Decimal('1'), unit_price=total, line_total=total)
    return sale


def _issuer_matches_private_file(snap) -> bool:
    from apps.fiscal.dev_credentials import load_dev_issuer_cuit

    expected = load_dev_issuer_cuit()  # se compara, nunca se imprime
    return bool(expected) and (snap.get('issuer') or {}).get('cuit') == expected


def review_package(voucher) -> dict:
    from apps.fiscal import emission
    from apps.fiscal.emission_gate import send_blockers
    from apps.fiscal.presend import presend_issues

    request = emission.enqueue_request(voucher)
    presend = [i.code for i in presend_issues(voucher)]
    gate = [i.code for i in send_blockers(voucher)]
    snap = voucher.snapshot or {}
    return {
        'ambiente': 'dev (API DEV: resultado simulado, sin validez fiscal)',
        'comprobante_id': str(voucher.pk),
        'external_reference': voucher.external_reference,
        'tipo': voucher.voucher_type,
        'importe_total': str(voucher.total),
        'calculo': snap.get('calculation'),
        'regla_vencimiento': snap.get('payment_due_date_rule'),
        'configuracion_pdv': snap.get('billing_scope'),
        'regla_periodo_facturado': snap.get('billing_period_rule'),
        'fecha_emision_argentina': snap.get('issue_date'),
        'emisor_coincide_con_archivo_privado': _issuer_matches_private_file(snap),
        'emisor_es_el_ficticio': (snap.get('issuer') or {}).get('cuit') == FICTITIOUS_ISSUER_CUIT,
        'reemplaza_a': [str(pk) for pk in voucher.supersedes.values_list('pk', flat=True)],
        'pedido_sha256': emission.request_sha256(request),
        'pedido_sin_credenciales': request,
        'comprobacion_previa': presend or ['ok'],
        'puerta': gate,
        'interruptor_emision_dev': emission.dev_emission_switch_on(),
    }


def cmd_preparar(args):
    from django.conf import settings

    from apps.fiscal.dev_credentials import load_dev_credentials, load_dev_issuer_cuit, valid_cuit
    from apps.fiscal.models import ElectronicVoucher
    from apps.fiscal.preparation import argentina_today, prepare_invoice

    if not getattr(settings, 'FISCAL_DEV_CASH_SAME_DAY_DUE_DATE', False):
        sys.exit('Falta FISCAL_DEV_CASH_SAME_DAY_DUE_DATE=true (vencimiento de prueba de contado).')
    if not getattr(settings, 'FISCAL_DEV_BILLING_PERIOD_ISSUE_DATE', False):
        sys.exit('Falta FISCAL_DEV_BILLING_PERIOD_ISSUE_DATE=true (período de prueba: el PDV DEV es '
                 '«Productos y servicios»).')
    cuit = load_dev_issuer_cuit()  # nunca se imprime ni se toma de la línea de comandos
    if not cuit or not valid_cuit(cuit):
        sys.exit('Falta TUSFACTURAS_DEV_EMISOR_CUIT válido en el archivo privado '
                 '(comprobalo con scripts/check_tusfacturas_dev.py).')
    if cuit == FICTITIOUS_ISSUER_CUIT:
        sys.exit('El CUIT del archivo privado es el ficticio de pruebas: cargá el del espacio API DEV.')
    point_of_sale = load_dev_credentials().point_of_sale  # solo el número
    business, _user, product, customer = _seed(cuit, point_of_sale)
    if args.reemplaza:
        old = ElectronicVoucher.objects.select_related('sale').get(pk=args.reemplaza, business=business)
        # Un borrador se descarta y se vincula; un rechazado se conserva intacto
        # (solo se reutiliza su venta para preparar otro comprobante).
        if old.status not in (ElectronicVoucher.Status.DRAFT, ElectronicVoucher.Status.REJECTED):
            sys.exit(f'Solo se reemplaza un borrador o se repite tras un rechazo (estado: {old.status}).')
        sale = old.sale
        if str(sale.total) != EXPECTED_TOTAL or sale.customer_id != customer.pk or \
                list(sale.items.values_list('product_id', flat=True)) != [product.pk]:
            sys.exit('La venta del borrador anterior no es la ficticia esperada.')
        reason = (f'Nueva preparación {argentina_today().isoformat()}: CUIT del emisor del espacio '
                  'API DEV (archivo privado) y fecha vigente de Argentina.')
    else:
        sale, reason = _new_sale(business, product, customer), ''
    result = prepare_invoice(sale, payment_condition=201, replace_reason=reason)
    if not result.prepared:
        print(json.dumps({'preparado': False, 'bloqueos': [i.code for i in result.blocking]}, indent=2))
        sys.exit(1)
    package = review_package(result.voucher)
    if args.reemplaza:
        old.refresh_from_db()
        package['comprobante_anterior'] = {'id': str(old.pk), 'estado': old.status,
                                           'external_reference': old.external_reference,
                                           'motivo_descarte': old.discard_reason or None,
                                           'reemplazado_por': str(old.superseded_by_id) if old.superseded_by_id else None}
    print(json.dumps(package, indent=2, ensure_ascii=False, default=str))


def cmd_revisar(args):
    from apps.fiscal.models import ElectronicVoucher

    print(json.dumps(review_package(ElectronicVoucher.objects.get(pk=args.comprobante)),
                     indent=2, ensure_ascii=False, default=str))


def cmd_autorizar(args):
    from django.contrib.auth import get_user_model

    from apps.fiscal import emission
    from apps.fiscal.dev_credentials import load_dev_credentials
    from apps.fiscal.models import ElectronicVoucher, FiscalPointOfSale

    voucher = ElectronicVoucher.objects.select_related('business').get(pk=args.comprobante)
    current = emission.request_sha256(emission.enqueue_request(voucher))
    if current != args.sha256:
        sys.exit('El pedido cambió desde la revisión (SHA-256 distinto). Revisá de nuevo.')
    creds = load_dev_credentials()
    pos = FiscalPointOfSale.objects.get(pk=voucher.point_of_sale_id)
    if pos.number != creds.point_of_sale:
        sys.exit('El punto de venta del borrador no es el del archivo privado.')
    pos.set_credentials(creds.provider_credentials())
    pos.save()
    user = get_user_model().objects.get(username=OPERATOR_USERNAME)
    auth = emission.create_dev_authorization(
        voucher.pk, business=voucher.business, user=user,
        plan_api_dev_confirmed=args.plan_api_dev_confirmado, arca_not_linked_confirmed=args.arca_no_enlazado,
        responsable_inscripto_confirmed=args.responsable_inscripto,
        billing_scope_confirmed=args.configuracion_pdv_confirmada, note=args.nota or '')
    print(json.dumps({'autorizacion_id': str(auth.pk), 'vence': auth.expires_at.isoformat(),
                      'pedido_sha256': auth.request_sha256}, indent=2))


def _log(record: dict) -> None:
    path = _private_dir() / 'registro-pruebas.jsonl'
    with open(path, 'a', encoding='utf-8') as fh:
        fh.write(json.dumps(record, ensure_ascii=False, default=str) + '\n')


def cmd_emitir(args):
    from apps.fiscal import dev_emission
    from apps.fiscal.models import DevEmissionAuthorization, ElectronicVoucherAttempt

    auth = DevEmissionAuthorization.objects.get(pk=args.autorizacion)
    if not args.ejecutar:
        print(json.dumps({'ensayo': True, 'autorizacion_id': str(auth.pk), 'consumida': auth.consumed_at is not None,
                          'external_reference': auth.external_reference, 'importe_total': str(auth.total)}, indent=2))
        return
    correlation = str(uuid.uuid4())
    started = dt.datetime.now(dt.timezone.utc)
    try:
        result = dev_emission.run_authorized_dev_emission(auth.pk)
    except Exception as exc:  # noqa: BLE001
        codes = getattr(exc, 'codes', ())
        _log({'correlation_id': correlation, 'at': started.isoformat(), 'environment': 'dev',
              'operation': 'encolar', 'blocked': type(exc).__name__, 'codes': list(codes)})
        print(json.dumps({'enviado': False, 'motivo': type(exc).__name__, 'codigos': list(codes)}, indent=2))
        sys.exit(1)
    attempt = ElectronicVoucherAttempt.objects.get(pk=result.attempt_id)
    record = {'correlation_id': correlation, 'at': started.isoformat(), 'environment': 'dev',
              'operation': 'encolar', 'voucher_status': result.status, 'http_status': attempt.http_status,
              'duration_ms': attempt.duration_ms, 'detail': attempt.error_detail,
              'external_reference': auth.external_reference}
    _log(record)
    print(json.dumps(record, indent=2, ensure_ascii=False))


def cmd_conciliar(args):
    from apps.fiscal import emission
    from apps.fiscal.http_transport import https_post_json
    from apps.fiscal.models import ElectronicVoucher

    voucher = ElectronicVoucher.objects.select_related('business').get(pk=args.comprobante)
    if not args.ejecutar:
        print(json.dumps({'ensayo': True, 'estado': voucher.status, 'external_reference': voucher.external_reference}, indent=2))
        return
    result = emission.reconcile(voucher.pk, business=voucher.business, transport=https_post_json)
    voucher.refresh_from_db()
    record = {'correlation_id': str(uuid.uuid4()), 'at': dt.datetime.now(dt.timezone.utc).isoformat(),
              'environment': 'dev', 'operation': 'conciliar', 'voucher_status': result.status,
              'fiscal_validity': voucher.fiscal_validity, 'number': voucher.number}
    _log(record)
    print(json.dumps(record, indent=2, ensure_ascii=False))


def cmd_eventos(args):
    from apps.fiscal.models import FiscalWebhookEvent

    rows = FiscalWebhookEvent.objects.order_by('-received_at')[:args.ultimos]
    print(json.dumps([{'recibido': e.received_at.isoformat(), 'evento': e.event, 'recurso': e.resource,
                       'external_reference': e.external_reference, 'intento': e.attempt_number,
                       'entregas': e.deliveries, 'comprobante': str(e.voucher_id) if e.voucher_id else None,
                       'msg': (e.payload or {}).get('msg')} for e in rows], indent=2, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('preparar')
    p.add_argument('--reemplaza', help='Borrador anterior de la venta ficticia (queda descartado y vinculado).')
    p = sub.add_parser('revisar')
    p.add_argument('--comprobante', required=True)
    p = sub.add_parser('autorizar')
    p.add_argument('--comprobante', required=True)
    p.add_argument('--sha256', required=True)
    p.add_argument('--plan-api-dev-confirmado', action='store_true')
    p.add_argument('--arca-no-enlazado', action='store_true')
    p.add_argument('--responsable-inscripto', action='store_true', help='El punto de venta es RI (panel).')
    p.add_argument('--configuracion-pdv-confirmada', action='store_true',
                   help='La configuración del CUIT/PDV en el panel es la del paquete (configuracion_pdv).')
    p.add_argument('--nota')
    p = sub.add_parser('emitir')
    p.add_argument('--autorizacion', required=True)
    p.add_argument('--ejecutar', action='store_true')
    p = sub.add_parser('conciliar')
    p.add_argument('--comprobante', required=True)
    p.add_argument('--ejecutar', action='store_true')
    p = sub.add_parser('eventos', help='Webhooks recibidos (sin cabeceras ni token).')
    p.add_argument('--ultimos', type=int, default=10)
    args = parser.parse_args()
    _setup()
    {'preparar': cmd_preparar, 'revisar': cmd_revisar, 'autorizar': cmd_autorizar,
     'emitir': cmd_emitir, 'conciliar': cmd_conciliar, 'eventos': cmd_eventos}[args.cmd](args)


if __name__ == '__main__':
    main()
