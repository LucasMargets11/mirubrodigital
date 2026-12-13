"""Comprobaciones previas al envío (diseño §13.2).

Se ejecutan con la venta, el comprobante y el punto de venta bloqueados, en la
transacción que pasa el borrador a `sending`. Si alguna falla no se envía: el
llamador descarta el borrador (hay que preparar otro, con otra referencia). El
borrador nunca se edita. También sirven, sin bloqueo, para revisar un borrador
antes de autorizarlo.
"""
from __future__ import annotations

import json


from apps.sales.models import Sale

from .crypto import FiscalCredentialsError
from .emission_gate import DEV_CASH_SAME_DAY_RULE
from .models import ElectronicVoucher, FiscalPointOfSale, FiscalSettings
from .preparation import DEV_ISSUE_DATE_PERIOD_RULE, prepare_invoice, sale_fingerprint
from .rules import Issue

V = ElectronicVoucher

# Partes de la copia que deben coincidir con una preparación nueva (§13.2.4).
_COMPARED = ('issuer', 'receiver', 'point_of_sale', 'items', 'payment_condition', 'payment_due_date_rule',
             'billing_scope', 'billing_period_rule')
# El pedido se compara completo salvo fecha y vencimiento (§13.2.5 los trata aparte).
_PAYLOAD_DATE_FIELDS = ('fecha', 'vencimiento', 'periodo_facturado_desde', 'periodo_facturado_hasta')

# Códigos que obligan a descartar el borrador (la venta o los datos cambiaron).
DISCARD_CODES = frozenset({
    'draft_superseded', 'sale_not_completed', 'sale_changed', 'fiscal_data_changed', 'issue_date_changed',
    'preparation_now_blocked',
})


def _payload_without_dates(payload: dict) -> dict:
    comprobante = {k: v for k, v in (payload.get('comprobante') or {}).items() if k not in _PAYLOAD_DATE_FIELDS}
    return {**payload, 'comprobante': comprobante}


def presend_issues(voucher: ElectronicVoucher, *, today=None) -> list[Issue]:
    issues: list[Issue] = []
    from .preparation import argentina_today

    today = today or argentina_today()
    snapshot = voucher.snapshot or {}

    # 1. Borrador vigente.
    if voucher.status != V.Status.DRAFT:
        issues.append(Issue('voucher_not_draft', 'Solo un borrador puede enviarse.'))
    newer = V.objects.filter(sale_id=voucher.sale_id, kind=voucher.kind, created_at__gt=voucher.created_at)
    if newer.exists():
        issues.append(Issue('draft_superseded', 'Hay un borrador más reciente para esta venta.'))

    # 2. Venta vigente.
    sale = Sale.objects.filter(pk=voucher.sale_id, business_id=voucher.business_id).first()
    if sale is None:
        issues.append(Issue('sale_missing', 'La venta no existe en este negocio.'))
        return issues
    if sale.status != Sale.Status.COMPLETED:
        issues.append(Issue('sale_not_completed', 'La venta no está completada.'))
    others = V.objects.filter(sale=sale, kind=V.Kind.INVOICE, status__in=V.ACTIVE_INVOICE).exclude(pk=voucher.pk)
    if others.exists():
        issues.append(Issue('invoice_already_in_progress', 'La venta tiene otro comprobante activo.'))

    # 3. Importes sin cambios.
    items = list(sale.items.order_by('created_at', 'id'))
    if sale_fingerprint(sale, items) != voucher.sale_fingerprint:
        issues.append(Issue('sale_changed', 'La venta cambió desde que se preparó el borrador.'))

    # 4. Datos fiscales sin cambios: preparar de nuevo sin guardar y comparar.
    pos_id = voucher.point_of_sale_id
    fresh = prepare_invoice(sale, payment_condition=voucher.payment_condition, point_of_sale_id=pos_id, persist=False)
    if fresh.blocking or fresh.preview is None:
        issues.append(Issue('preparation_now_blocked', 'La preparación actual tiene bloqueos.',
                            detail={'codes': [i.code for i in fresh.blocking]}))
    else:
        # Misma forma que la copia guardada (que pasó por JSONField).
        preview = json.loads(json.dumps(fresh.preview, default=str))
        changed = [name for name in _COMPARED if preview.get(name) != snapshot.get(name)]
        if preview.get('calculation') != snapshot.get('calculation'):
            changed.append('calculation')
        if preview.get('voucher_type') != voucher.voucher_type:
            changed.append('voucher_type')
        if _payload_without_dates(preview['payload']) != _payload_without_dates(snapshot.get('payload') or {}):
            changed.append('payload')
        if changed:
            issues.append(Issue('fiscal_data_changed', 'Los datos fiscales cambiaron desde la preparación.',
                                detail={'fields': sorted(set(changed))}))

    # 5. Fecha del día del envío.
    if snapshot.get('issue_date') != today.isoformat():
        issues.append(Issue('issue_date_changed', 'El borrador no es de hoy: hay que preparar uno nuevo.'))

    # 6. Configuración operativa.
    fiscal = FiscalSettings.objects.filter(business_id=voucher.business_id).first()
    if fiscal is None or not fiscal.enabled:
        issues.append(Issue('fiscal_disabled', 'La integración no está habilitada.'))
    if snapshot.get('payment_due_date_rule') == DEV_CASH_SAME_DAY_RULE and (
        fiscal is None or fiscal.environment != FiscalSettings.Environment.DEV
    ):
        issues.append(Issue('dev_rule_outside_dev', 'La regla de vencimiento de prueba solo vale en DEV.'))
    if snapshot.get('billing_period_rule') == DEV_ISSUE_DATE_PERIOD_RULE and (
        fiscal is None or fiscal.environment != FiscalSettings.Environment.DEV
    ):
        issues.append(Issue('dev_rule_outside_dev', 'La regla de período facturado de prueba solo vale en DEV.'))
    pos = FiscalPointOfSale.objects.filter(pk=pos_id, business_id=voucher.business_id).first()
    if pos is None or not pos.is_active:
        issues.append(Issue('point_of_sale_inactive', 'El punto de venta no está activo.'))
    else:
        if pos.number != snapshot.get('point_of_sale'):
            issues.append(Issue('point_of_sale_changed', 'El número de punto de venta cambió.'))
        try:
            pos.get_credentials()
        except FiscalCredentialsError:
            issues.append(Issue('credentials_unavailable', 'No se pueden descifrar las credenciales.'))
        pending = V.objects.filter(point_of_sale=pos, status__in=V.PENDING_RESOLUTION).exclude(pk=voucher.pk)
        if pending.exists():
            issues.append(Issue('point_of_sale_busy', 'El punto de venta tiene otro comprobante sin resolver.'))
    return issues
