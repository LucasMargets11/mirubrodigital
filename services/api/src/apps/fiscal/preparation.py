"""Preparación de una factura electrónica a partir de una venta (F1).

Arma el pedido para TusFacturasAPP **sin credenciales y sin enviarlo**, con
los importes y cantidades guardados en la venta (nunca el precio actual del
catálogo), y guarda un borrador con la copia de los datos usados. No modifica
la venta, sus ítems ni sus cobros. Ver DISENO_TUSFACTURAS_ARCA.md §6–§7.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.sales.models import Sale

from .calculation import Line, net_unit_price, provider_totals, round_even
from .constants import (
    MAX_ITEMS_PER_VOUCHER,
    MAX_SALE_TOTAL_DIFFERENCE,
    PAYMENT_CONDITION_CODES,
    VAT_RATE_FACTORS,
)
from .constants import PAYMENT_CONDITION_DAYS
from .emission_gate import DEV_CASH_SAME_DAY_RULE, PROVISIONAL_DUE_DATE_RULE, draft_operations
from .models import (
    DevEmissionAuthorization, DevEmissionRequest, ElectronicVoucher, FiscalPointOfSale, FiscalSettings,
    ProductFiscalData,
)
from .rules import (
    BLOCKING,
    RECEIVER_CONDITION,
    RECEIVER_DOCUMENT,
    WARNING,
    Issue,
    is_valid_cuit,
    only_digits,
    province_code,
    voucher_class,
)

SNAPSHOT_VERSION = 1
PRICE_LIST_LABEL = 'Mi Rubro'


@dataclass
class PreparationResult:
    issues: list[Issue] = field(default_factory=list)
    voucher: ElectronicVoucher | None = None
    voucher_type: str | None = None
    calculation: dict | None = None
    # Solo con persist=False: lo que se habría guardado (para §13.2.4).
    preview: dict | None = None

    @property
    def blocking(self) -> list[Issue]:
        return [issue for issue in self.issues if issue.severity == BLOCKING]

    @property
    def warnings(self) -> list[Issue]:
        return [issue for issue in self.issues if issue.severity == WARNING]

    @property
    def prepared(self) -> bool:
        return self.voucher is not None


ARGENTINA_TZ = 'America/Argentina/Buenos_Aires'


def argentina_today(at=None):
    """Fecha vigente en Argentina (no depende de TIME_ZONE ni del reloj local)."""
    from zoneinfo import ZoneInfo

    return timezone.localtime(at or timezone.now(), ZoneInfo(ARGENTINA_TZ)).date()


def sale_fingerprint(sale: Sale, items) -> str:
    data = {
        'id': str(sale.pk),
        'status': sale.status,
        'customer': str(sale.customer_id) if sale.customer_id else None,
        'subtotal': str(sale.subtotal),
        'discount': str(sale.discount),
        'total': str(sale.total),
        'items': [
            [str(item.pk), str(item.product_id) if item.product_id else None,
             str(item.quantity), str(item.unit_price), str(item.line_total)]
            for item in items
        ],
    }
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _money(value) -> str:
    return f'{Decimal(value):.2f}'


def _provider_text(text: str) -> str:
    # El proveedor usa «#&#» para «%» y «#@#» para salto de línea.
    return ' '.join(str(text or '').split()).replace('%', '#&#')


def _resolve_point_of_sale(business, point_of_sale_id, issues: list[Issue]) -> FiscalPointOfSale | None:
    active = FiscalPointOfSale.objects.filter(business=business, is_active=True)
    if point_of_sale_id is not None:
        pos = active.filter(pk=point_of_sale_id).first()
        if pos is None:
            issues.append(Issue('point_of_sale_not_found', 'El punto de venta no existe o no está activo en este negocio.'))
        return pos
    candidates = list(active[:2])
    if not candidates:
        issues.append(Issue('point_of_sale_missing', 'El negocio no tiene un punto de venta fiscal activo.'))
        return None
    if len(candidates) > 1:
        issues.append(Issue('point_of_sale_required', 'Hay más de un punto de venta activo: indicá cuál usar.'))
        return None
    return candidates[0]


def _issuer(business, fiscal: FiscalSettings, issues: list[Issue]) -> dict | None:
    from apps.business.models import BusinessBillingProfile

    profile = BusinessBillingProfile.objects.filter(business=business).first()
    if profile is None:
        issues.append(Issue('issuer_profile_missing', 'Falta el perfil de facturación del negocio.'))
        return None
    cuit = only_digits(profile.tax_id)
    if profile.tax_id_type != 'cuit' or not is_valid_cuit(profile.tax_id):
        issues.append(Issue('issuer_cuit_invalid', 'El CUIT del emisor falta o no es válido.'))
    elif fiscal.issuer_cuit != cuit:
        issues.append(Issue(
            'issuer_cuit_mismatch',
            'El CUIT del perfil de facturación no coincide con el de la configuración fiscal.',
        ))
    if not profile.legal_name.strip():
        issues.append(Issue('issuer_legal_name_missing', 'Falta la razón social del emisor.'))
    if not profile.vat_condition:
        issues.append(Issue('issuer_condition_missing', 'Falta la condición de IVA del emisor.'))
    if not fiscal.activity.strip() or not fiscal.accounting_group.strip():
        issues.append(Issue('issuer_activity_missing', 'Faltan el rubro y el grupo contable del emisor.'))
    return {
        'cuit': cuit,
        'legal_name': profile.legal_name,
        'vat_condition': profile.vat_condition,
        'class_a_authorization': fiscal.class_a_authorization,
        'activity': fiscal.activity,
        'accounting_group': fiscal.accounting_group,
    }


def _receiver(sale: Sale, fiscal: FiscalSettings, letter_hint_total: Decimal, issues: list[Issue]) -> dict:
    """Datos del receptor. `condition` es el código del proveedor (CF, RI…)."""
    customer = sale.customer
    if customer is None:
        threshold = fiscal.consumer_identification_threshold
        if threshold is None:
            issues.append(Issue(
                'consumer_threshold_missing',
                'Sin tope de identificación configurado no se factura a consumidor final sin documento.',
            ))
        elif letter_hint_total >= threshold:
            issues.append(Issue(
                'consumer_identification_required',
                'El importe supera el tope: el consumidor final debe identificarse.',
                detail={'threshold': _money(threshold)},
            ))
        if fiscal.issuer_province_code is None:
            issues.append(Issue('issuer_province_missing', 'Falta la provincia del emisor.'))
        return {
            'anonymous': True,
            'condition': 'CF',
            'document_type': 'OTRO',
            'document_number': '',
            'name': 'Consumidor Final',
            'address': '-',
            'province_code': fiscal.issuer_province_code,
        }

    condition = RECEIVER_CONDITION.get(customer.tax_condition)
    if condition is None:
        issues.append(Issue(
            'receiver_condition_missing',
            'El cliente no tiene una condición de IVA soportada.',
            detail={'tax_condition': customer.tax_condition or None},
        ))
    document_type = RECEIVER_DOCUMENT.get(customer.doc_type)
    document_number = only_digits(customer.doc_number)
    if document_type is None or not document_number:
        issues.append(Issue('receiver_document_missing', 'El cliente no tiene un documento soportado.'))
    elif document_type == 'CUIT' and not is_valid_cuit(customer.doc_number):
        issues.append(Issue('receiver_cuit_invalid', 'El CUIT del cliente no es válido.'))
    elif len(document_number) > 11:
        issues.append(Issue('receiver_document_invalid', 'El documento del cliente tiene más de 11 dígitos.'))
    if not customer.address_line.strip():
        issues.append(Issue('receiver_address_missing', 'Falta el domicilio del cliente.'))
    code = province_code(customer.province)
    if code is None:
        issues.append(Issue(
            'receiver_province_unknown',
            'La provincia del cliente no coincide con la tabla del proveedor.',
        ))
    return {
        'anonymous': False,
        'customer_id': str(customer.pk),
        'condition': condition,
        'document_type': document_type,
        'document_number': document_number,
        'name': customer.name,
        'address': customer.address_line.strip(),
        'province_code': code,
    }


def _items(sale: Sale, items, *, letter: str | None, fiscal: FiscalSettings, issues: list[Issue]) -> list[dict]:
    if not items:
        issues.append(Issue('sale_without_items', 'La venta no tiene ítems.'))
    if len(items) > MAX_ITEMS_PER_VOUCHER:
        issues.append(Issue(
            'too_many_items',
            f'El comprobante admite hasta {MAX_ITEMS_PER_VOUCHER} ítems.',
            detail={'items': len(items)},
        ))
    product_ids = [item.product_id for item in items if item.product_id]
    fiscal_data = {
        data.product_id: data
        for data in ProductFiscalData.objects.filter(product_id__in=product_ids, business=sale.business)
    }
    discriminate = letter in ('A', 'B')
    rows = []
    for item in items:
        data = fiscal_data.get(item.product_id) if item.product_id else None
        row = {
            'sale_item_id': str(item.pk),
            'product_id': str(item.product_id) if item.product_id else None,
            'description': _provider_text(item.product_name_snapshot),
            'quantity': str(item.quantity),
            'unit_price_sale': str(item.unit_price),
            'line_total': str(item.line_total),
            'vat_rate': data.vat_rate if data else None,
            'unit_code': data.unit_code if data else None,
            'sku': (item.product.sku if item.product_id and item.product else '') or '',
        }
        rows.append(row)
        if item.product_id is None:
            issues.append(Issue('item_without_product', 'Un ítem no tiene producto asociado.', detail={'sale_item_id': row['sale_item_id']}))
            continue
        if item.quantity <= 0 or item.line_total <= 0:
            issues.append(Issue('item_amount_not_positive', 'Cantidad e importe deben ser positivos.', detail={'sale_item_id': row['sale_item_id']}))
        if len(row['description']) < 4:
            issues.append(Issue('item_description_short', 'La descripción del ítem debe tener al menos 4 caracteres.', detail={'sale_item_id': row['sale_item_id']}))
        if data is None or data.unit_code is None:
            issues.append(Issue('product_unit_missing', 'Falta la unidad de medida del producto.', detail={'product_id': row['product_id']}))
        if discriminate and (data is None or not data.vat_rate):
            issues.append(Issue('product_vat_rate_missing', 'Falta la alícuota de IVA del producto.', detail={'product_id': row['product_id']}))
    return rows


def _check_sale(sale: Sale, items, issues: list[Issue]) -> None:
    if sale.status != Sale.Status.COMPLETED:
        issues.append(Issue('sale_not_completed', 'Solo se facturan ventas completadas.'))
    if sum((item.line_total for item in items), Decimal('0')) != sale.subtotal:
        issues.append(Issue('sale_subtotal_mismatch', 'Los ítems no suman el subtotal de la venta.'))
    if sale.subtotal - sale.discount != sale.total:
        issues.append(Issue('sale_total_mismatch', 'Subtotal menos descuento no coincide con el total de la venta.'))
    if sale.discount < 0:
        issues.append(Issue('sale_surcharge_unsupported', 'Las ventas con recargo (descuento negativo) no están soportadas.'))
    if sale.total <= 0:
        issues.append(Issue('sale_total_not_positive', 'El total de la venta debe ser positivo.'))


def _product_code(row: dict) -> str:
    sku = (row.get('sku') or '').strip()
    if sku and len(sku) <= 20:
        return sku
    return 'P' + uuid.UUID(row['product_id']).hex[:19]


def _build_payload(*, letter, issuer, receiver, rows, discount_net, totals, pos, payment_condition, today,
                   period_rule='') -> dict:
    voucher_type = f'FACTURA {letter}'
    date = today.strftime('%d/%m/%Y')
    # `vencimiento` del pedido = vencimiento de pago (P13), provisorio: la
    # fecha del comprobante. No es el vencimiento del CAE, que solo llega en
    # la respuesta fiscal (ElectronicVoucher.cae_due_date).
    cliente = {
        'documento_tipo': receiver['document_type'],
        'documento_nro': receiver['document_number'],
        'razon_social': receiver['name'],
        'domicilio': receiver['address'],
        'provincia': str(receiver['province_code']),
        'envia_por_mail': 'N',
        'condicion_pago': str(payment_condition),
        'condicion_iva': receiver['condition'],
        'reclama_deuda': 'N',
    }
    if not receiver['anonymous']:
        cliente['codigo'] = 'C' + uuid.UUID(receiver['customer_id']).hex[:19]
    detalle = []
    for row in rows:
        detalle.append({
            'cantidad': row['quantity'],
            'afecta_stock': 'N',
            'producto': {
                'descripcion': row['description'],
                'unidad_bulto': 1,
                'lista_precios': PRICE_LIST_LABEL,
                'codigo': _product_code(row),
                'precio_unitario_sin_iva': row['unit_price_net'],
                # Factura C: valor pendiente de confirmar (c_item_vat_rate).
                'alicuota': row['vat_rate'] if letter in ('A', 'B') else '0',
                'unidad_medida': str(row['unit_code']),
                'actualiza_precio': 'N',
            },
        })
    comprobante = {
        'fecha': date,
        'vencimiento': date,
        'tipo': voucher_type,
        'operacion': 'V',
        'punto_venta': str(pos.number),
        'moneda': 'PES',
        'cotizacion': '1',
        'rubro': issuer['activity'],
        'rubro_grupo_contable': issuer['accounting_group'],
        'detalle': detalle,
        'total': _money(totals.total),
    }
    if discount_net:
        comprobante['bonificacion'] = _money(discount_net)
    if period_rule == DEV_ISSUE_DATE_PERIOD_RULE:
        # Obligatorio salvo CUIT+PDV configurado solo para productos (referencia de
        # la API). Solo prueba DEV: período = día de emisión.
        comprobante['periodo_facturado_desde'] = date
        comprobante['periodo_facturado_hasta'] = date
    return {'cliente': cliente, 'comprobante': comprobante}


# Período facturado (obligatorio salvo PDV «Productos»). La única regla
# implementada es de PRUEBA DEV (período = fecha de emisión); no es regla para
# servicios reales. Fuera de ella el período queda sin definir y bloquea.
DEV_ISSUE_DATE_PERIOD_RULE = 'dev_test_issue_date_period'
PERIOD_UNDEFINED = 'undefined'


def billing_period_rule(pos, fiscal) -> str:
    """'' si el PDV es solo «Productos»; la regla de prueba DEV si está
    habilitada; si no, `undefined` (bloquea la preparación)."""
    from django.conf import settings as dj

    if pos.billing_scope == FiscalPointOfSale.BillingScope.PRODUCTS:
        return ''
    if (dj.DEBUG and getattr(dj, 'FISCAL_DEV_BILLING_PERIOD_ISSUE_DATE', False)
            and fiscal.environment == FiscalSettings.Environment.DEV):
        return DEV_ISSUE_DATE_PERIOD_RULE
    return PERIOD_UNDEFINED


def due_date_rule(fiscal: FiscalSettings, payment_condition) -> str:
    """Regla del vencimiento de pago. Fuera de la prueba DEV es siempre la
    provisoria (bloquea el envío). La prueba DEV de contado (vencimiento = fecha
    de emisión) es configuración de prueba: exige DEBUG, el setting explícito y
    ambiente DEV; no se extiende a producción."""
    from django.conf import settings as dj

    if (
        dj.DEBUG and getattr(dj, 'FISCAL_DEV_CASH_SAME_DAY_DUE_DATE', False)
        and fiscal.environment == FiscalSettings.Environment.DEV
        and PAYMENT_CONDITION_DAYS.get(payment_condition) == 0
    ):
        return DEV_CASH_SAME_DAY_RULE
    return PROVISIONAL_DUE_DATE_RULE


def prepare_invoice(sale: Sale, *, payment_condition, user=None, point_of_sale_id=None,
                    persist: bool = True, replace_reason: str = '') -> PreparationResult:
    """Valida, calcula y guarda un borrador. Con bloqueos no guarda nada.
    Con persist=False no escribe nada y devuelve `preview` (§13.2.4).
    Un borrador anterior de la misma venta no se sobrescribe: queda
    `discarded`, con motivo y vínculo (`superseded_by`) al nuevo."""
    result = PreparationResult()
    issues = result.issues
    # Siempre desde la base: los importes son los guardados en la venta.
    sale = Sale.objects.select_related('customer', 'business').get(pk=sale.pk)
    business = sale.business

    fiscal = FiscalSettings.objects.filter(business=business).first()
    if fiscal is None:
        issues.append(Issue('fiscal_settings_missing', 'El negocio no tiene configuración fiscal.'))
        return result
    if not fiscal.enabled:
        issues.append(Issue('fiscal_disabled', 'La facturación electrónica no está habilitada en este negocio.'))
        return result

    try:
        payment_condition = int(payment_condition)
    except (TypeError, ValueError):
        payment_condition = None
    if payment_condition not in PAYMENT_CONDITION_CODES:
        issues.append(Issue('payment_condition_required', 'Elegí una condición de pago válida.'))

    items = list(sale.items.select_related('product').order_by('created_at', 'id'))
    _check_sale(sale, items, issues)
    pos = _resolve_point_of_sale(business, point_of_sale_id, issues)
    issuer = _issuer(business, fiscal, issues)
    receiver = _receiver(sale, fiscal, sale.total, issues)

    letter = None
    if issuer and receiver['condition']:
        letter, class_issues = voucher_class(
            issuer_vat_condition=issuer['vat_condition'],
            class_a_authorization=fiscal.class_a_authorization,
            receiver_condition=receiver['condition'],
        )
        issues.extend(class_issues)
        if letter == 'A' and receiver['document_type'] != 'CUIT':
            issues.append(Issue('class_a_requires_cuit', 'La factura A requiere el CUIT del receptor.'))

    discriminate = letter in ('A', 'B')
    if discriminate:
        if fiscal.prices_include_vat is None:
            issues.append(Issue(
                'prices_include_vat_pending',
                'Falta confirmar si los precios cargados incluyen IVA.',
            ))
        elif fiscal.prices_include_vat is False:
            issues.append(Issue(
                'prices_exclude_vat_unsupported',
                'Con precios sin IVA la venta no representa el total facturado: no está soportado.',
            ))

    rows = _items(sale, items, letter=letter, fiscal=fiscal, issues=issues)

    if result.blocking or letter is None:
        if letter is None and not result.blocking:
            issues.append(Issue('voucher_class_undetermined', 'No se pudo determinar el tipo de comprobante.'))
        return result

    rates = {row['vat_rate'] for row in rows} if discriminate else {'0'}
    if sale.discount > 0 and len(rates) > 1:
        issues.append(Issue(
            'discount_multiple_rates_unsupported',
            'Un descuento global sobre ítems con distintas alícuotas todavía no está soportado.',
        ))
        return result

    lines = []
    for row in rows:
        rate = row['vat_rate'] if discriminate else '0'
        price = net_unit_price(Decimal(row['line_total']), Decimal(row['quantity']), rate, discriminate_vat=discriminate)
        row['unit_price_net'] = f'{price:.3f}'
        lines.append(Line(quantity=Decimal(row['quantity']), unit_price=price, vat_rate=rate))

    discount_net = Decimal('0')
    if sale.discount > 0:
        (rate,) = rates
        factor = VAT_RATE_FACTORS[rate] if discriminate else Decimal('0')
        discount_net = round_even(sale.discount / (Decimal('1') + factor))

    totals = provider_totals(lines, discriminate_vat=discriminate, global_discount=discount_net)
    difference = totals.total - sale.total
    if totals.total <= 0:
        issues.append(Issue('voucher_total_not_positive', 'El total del comprobante debe ser positivo.'))
    if abs(difference) > MAX_SALE_TOTAL_DIFFERENCE:
        issues.append(Issue(
            'total_difference_exceeded',
            'El total recalculado difiere del de la venta en más de $0,01.',
            detail={'calculated': _money(totals.total), 'sale_total': _money(sale.total)},
        ))
    elif difference:
        issues.append(Issue(
            'total_rounding_difference',
            'El total recalculado difiere del de la venta por redondeo.',
            severity=WARNING,
            detail={'calculated': _money(totals.total), 'sale_total': _money(sale.total)},
        ))
    result.calculation = {**totals.as_dict(), 'discount_net': _money(discount_net), 'difference': _money(difference)}
    if result.blocking:
        return result

    period_rule = billing_period_rule(pos, fiscal)
    if period_rule == PERIOD_UNDEFINED:
        issues.append(Issue(
            'billing_period_undefined',
            'El punto de venta no está configurado solo para productos: falta definir el período facturado.',
            detail={'billing_scope': pos.billing_scope},
        ))
        return result
    today = argentina_today()
    payload = _build_payload(
        letter=letter, issuer=issuer, receiver=receiver, rows=rows, discount_net=discount_net,
        totals=totals, pos=pos, payment_condition=payment_condition, today=today, period_rule=period_rule,
    )
    result.voucher_type = payload['comprobante']['tipo']
    rule = due_date_rule(fiscal, payment_condition)
    if not persist:
        result.preview = {
            'issuer': issuer, 'receiver': receiver, 'point_of_sale': pos.number, 'items': rows,
            'billing_scope': pos.billing_scope, 'billing_period_rule': period_rule,
            'payment_condition': payment_condition, 'calculation': result.calculation,
            'payment_due_date_rule': rule, 'payload': payload, 'voucher_type': result.voucher_type,
            'total': _money(totals.total),
        }
        return result

    with transaction.atomic():
        locked = Sale.objects.select_for_update().get(pk=sale.pk)
        locked_items = list(locked.items.order_by('created_at', 'id'))
        fingerprint = sale_fingerprint(locked, locked_items)
        if fingerprint != sale_fingerprint(sale, items):
            issues.append(Issue('sale_changed', 'La venta cambió mientras se preparaba el comprobante.'))
            return result
        existing = ElectronicVoucher.objects.select_for_update().filter(
            sale=locked, kind=ElectronicVoucher.Kind.INVOICE, status__in=ElectronicVoucher.ACTIVE_INVOICE,
        )
        if any(voucher.status != ElectronicVoucher.Status.DRAFT for voucher in existing):
            issues.append(Issue('invoice_already_in_progress', 'La venta ya tiene una factura enviada, emitida o sin resolver.'))
            return result
        replaced = list(existing.filter(status=ElectronicVoucher.Status.DRAFT).values_list('pk', flat=True))
        # Un borrador con una emisión DEV pedida o con la autorización ya usada
        # no se reemplaza: la solicitud podría estar por salir al proveedor.
        busy = DevEmissionRequest.objects.filter(
            voucher_id__in=replaced,
            status__in=(DevEmissionRequest.Status.PENDING, DevEmissionRequest.Status.PROCESSING),
        ).exists() or DevEmissionAuthorization.objects.filter(
            voucher_id__in=replaced, consumed_at__isnull=False,
        ).exists()
        if busy:
            issues.append(Issue('emission_request_in_progress',
                                'El borrador tiene una emisión pedida en curso: esperá su resultado.'))
            return result
        now = timezone.now()
        # Primero se descartan (el índice único admite una sola factura activa por venta).
        ElectronicVoucher.objects.filter(pk__in=replaced).update(
            status=ElectronicVoucher.Status.DISCARDED, updated_at=now, discarded_at=now,
            discard_reason=(replace_reason or 'Reemplazado por una nueva preparación.')[:255],
        )
        snapshot = {
            'version': SNAPSHOT_VERSION,
            'prepared_at': timezone.now().isoformat(),
            'sale': {
                'id': str(locked.pk), 'number': locked.number, 'status': locked.status,
                'subtotal': _money(locked.subtotal), 'discount': _money(locked.discount),
                'total': _money(locked.total),
            },
            'issuer': issuer,
            'receiver': receiver,
            'point_of_sale': pos.number,
            'billing_scope': pos.billing_scope,
            'billing_period_rule': period_rule,
            'items': rows,
            'payment_condition': payment_condition,
            'issue_date': today.isoformat(),
            'payment_due_date': today.isoformat(),
            # Bloquea el envío (emission_gate) hasta resolver la condición de pago.
            'payment_due_date_rule': rule,
            'calculation': result.calculation,
            'warnings': [issue.as_dict() for issue in result.warnings],
            'payload': payload,
        }
        snapshot['operations'] = sorted(draft_operations(snapshot))
        result.voucher = ElectronicVoucher.objects.create(
            business=business,
            sale=locked,
            point_of_sale=pos,
            kind=ElectronicVoucher.Kind.INVOICE,
            voucher_type=result.voucher_type,
            status=ElectronicVoucher.Status.DRAFT,
            external_reference=f'MR-{uuid.uuid4().hex}',
            payment_condition=payment_condition,
            net_total=totals.net_total,
            vat_total=totals.vat_total,
            total=totals.total,
            sale_total=locked.total,
            total_difference=difference,
            snapshot=snapshot,
            sale_fingerprint=fingerprint,
            prepared_by=user if getattr(user, 'is_authenticated', False) else None,
        )
        if replaced:
            ElectronicVoucher.objects.filter(pk__in=replaced).update(superseded_by=result.voucher)
    return result
