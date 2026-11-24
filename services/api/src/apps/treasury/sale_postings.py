"""T2: ingresos de Tesorería por línea de pago de una venta.

Política (plan de puesta en marcha, T2; ESTADO_ACTUAL_CHASCOMUS.md §18):

- Una venta **con líneas de pago** (`cash.Payment`: POS, sincronización
  offline y Gestión cuando manda `payments`) registra **una transacción IN por
  línea**, por el importe de esa línea, en la cuenta de su medio. Cada
  transacción conserva `reference_type='sale'` y `reference_id=<venta>` y,
  además, `sale_payment=<línea>` (único: una línea nunca se registra dos
  veces). Dos medios hacia la misma cuenta dan dos transacciones, una por
  línea; la suma es el total cobrado.
- **No es dinero ingresado** el medio `account` (cuenta corriente): no se
  registra. El **vuelto** nunca llega al servidor como pago: la suma de las
  líneas debe ser igual al total de la venta (`SaleCreateSerializer`).
- **Todo o nada.** Si algún medio no tiene cuenta válida (mapeo de
  `TreasurySettings` activo y del negocio, o una única cuenta activa del tipo
  esperado), no se registra ninguna línea. La venta se crea igual, como hoy, y
  `sale_treasury_status` la informa como `incomplete`: no se presenta como
  conciliada.
- Un negocio **sin ninguna cuenta activa** no usa Tesorería: no se registra
  nada y el estado es `not_used`, igual que antes.
- **Circuito persistente por venta** (`Sale.treasury_circuit`, T2b):
  - `per_payment` (ventas nuevas del POS y de Gestión, `SaleCreateSerializer`):
    el ingreso se registra **al cobrar**, una transacción por línea de pago,
    ya sea en la venta o después en Caja (cobro individual o masivo al
    cerrar). Una venta sin cobrar no genera ingreso y conserva su saldo
    pendiente.
  - `legacy_total` (ventas históricas y módulo de pedidos): la transacción
    única por el total al crear la venta (señal `treasury.signals`). Sus
    cobros posteriores **nunca** generan otro ingreso.
  La distinción es un campo, no la ausencia de movimientos (que también
  puede ser configuración incompleta).
- **Anular no es devolver.** La anulación de una venta revierte el stock y no
  toca pagos ni transacciones (política vigente): devolver el dinero se
  registra aparte, en Tesorería.
"""
from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

from django.db import transaction

from apps.cash.models import Payment
from apps.sales.models import Sale

from django.utils import timezone

from .models import Account, SaleTreasuryIssue, Transaction, TreasurySettings

logger = logging.getLogger(__name__)

# Medio de la línea → campo de TreasurySettings.
METHOD_SETTING = {
  Payment.Method.CASH: 'default_cash_account',
  Payment.Method.DEBIT: 'default_card_account',
  Payment.Method.CREDIT: 'default_card_account',
  Payment.Method.TRANSFER: 'default_bank_account',
  Payment.Method.WALLET: 'default_mercadopago_account',
  Payment.Method.OTHER: 'default_other_account',
}
# Sin mapeo, se usa la cuenta activa del tipo esperado solo si es la única.
METHOD_TYPE = {
  Payment.Method.CASH: Account.Type.CASH,
  Payment.Method.DEBIT: Account.Type.CARD_FLOAT,
  Payment.Method.CREDIT: Account.Type.CARD_FLOAT,
  Payment.Method.TRANSFER: Account.Type.BANK,
  Payment.Method.WALLET: Account.Type.MERCADOPAGO,
}
NOT_MONEY_IN = {Payment.Method.ACCOUNT}


def business_uses_treasury(business) -> bool:
  return Account.objects.filter(business=business, is_active=True).exists()


def resolve_account(business, method: str, settings: TreasurySettings | None) -> Account | None:
  """Cuenta de destino de un medio, o None si no hay una válida e inequívoca."""
  field = METHOD_SETTING.get(method)
  if field and settings is not None:
    account = getattr(settings, field)
    if account is not None:
      # Un mapeo a una cuenta inactiva o de otro negocio no vale (y no cae al
      # tipo: el negocio eligió esa cuenta).
      if account.is_active and account.business_id == business.pk:
        return account
      return None
  account_type = METHOD_TYPE.get(method)
  if account_type is None:
    return None
  candidates = list(Account.objects.filter(business=business, type=account_type, is_active=True)[:2])
  return candidates[0] if len(candidates) == 1 else None


def _money_lines(sale: Sale) -> list[Payment]:
  return [
    line for line in Payment.objects.filter(sale=sale).order_by('created_at', 'pk')
    if line.method not in NOT_MONEY_IN and line.amount > 0
  ]


def _legacy_total_exists(sale: Sale) -> bool:
  return Transaction.objects.filter(
    business=sale.business, reference_type='sale', reference_id=str(sale.pk), sale_payment__isnull=True,
  ).exists()


def post_sale_payments(sale: Sale, *, lines=None, created_by=None, recovered: bool = False) -> int:
  """Registra en Tesorería las líneas de pago de la venta que falten. Devuelve cuántas registró.

  Solo para ventas del circuito `per_payment` (ingreso al cobrar). Una venta
  del circuito anterior (`legacy_total`, ingreso al vender) nunca recibe otro
  ingreso por un cobro posterior.

  `lines=None` procesa todas las líneas aún no registradas (venta nueva,
  recuperación); `lines=[pago]` procesa solo ese cobro (cobro posterior en
  Caja), para que un pago anterior pendiente no bloquee uno nuevo. Todo o nada
  sobre las líneas procesadas. Idempotente: bajo el lock de la venta saltea
  las líneas ya registradas (la restricción única de `sale_payment` lo
  garantiza en la base). Si un medio no tiene cuenta válida, no registra nada
  y deja (o reabre) la marca `SaleTreasuryIssue`, en la misma transacción.
  """
  with transaction.atomic():
    sale = Sale.objects.select_for_update().select_related('business').get(pk=sale.pk)
    business = sale.business
    if sale.treasury_circuit != Sale.TreasuryCircuit.PER_PAYMENT:
      return 0
    candidates = _money_lines(sale)
    if lines is not None:
      wanted = {line.pk for line in lines}
      candidates = [line for line in candidates if line.pk in wanted]
    if not candidates or _legacy_total_exists(sale):
      return 0
    posted = set(
      Transaction.objects.filter(sale_payment__in=candidates).values_list('sale_payment_id', flat=True)
    )
    pending = [line for line in candidates if line.pk not in posted]
    if not pending or not business_uses_treasury(business):
      return 0
    settings = TreasurySettings.objects.filter(business=business).select_related(*METHOD_SETTING.values()).first()
    accounts = {line.pk: resolve_account(business, line.method, settings) for line in pending}
    missing = sorted({line.method for line in pending if accounts[line.pk] is None})
    if missing:
      logger.warning(
        'Tesorería: venta %s (negocio %s) sin registrar: falta una cuenta válida para %s.',
        sale.pk, business.pk, ', '.join(missing),
      )
      detail = f'Sin cuenta válida para: {", ".join(missing)}.'
      issue, created = SaleTreasuryIssue.objects.select_for_update().get_or_create(
        business=business, sale=sale, defaults={'detail': detail},
      )
      if not created:
        fields = []
        if issue.resolved_at is not None:
          # Un cobro posterior quedó sin registrar en una venta ya resuelta:
          # la marca vuelve a pendiente; su historial se conserva.
          issue.resolved_at = None
          issue.resolved_by = None
          issue.attempts = [*issue.attempts, {
            'at': timezone.now().isoformat(), 'by_id': None, 'by': '', 'result': 'reopened',
            'written': 0, 'detail': detail,
          }]
          fields += ['resolved_at', 'resolved_by', 'attempts']
        if issue.detail != detail:
          issue.detail = detail
          fields.append('detail')
        if fields:
          issue.save(update_fields=fields)
      return 0
    for line in pending:
      Transaction.objects.create(
        business=business,
        account=accounts[line.pk],
        direction=Transaction.Direction.IN,
        amount=line.amount,
        # Fecha real del cobro (la línea), no la de la venta.
        occurred_at=line.created_at or sale.created_at,
        description=f'Venta #{sale.number} · {line.get_method_display()}' + (' (registrada al recuperar)' if recovered else ''),
        reference_type='sale',
        reference_id=str(sale.pk),
        sale_payment=line,
        created_by=created_by if created_by is not None else (line.created_by or sale.created_by),
      )
    return len(pending)


class IssueNotFound(Exception):
  pass


def recover_sale_posting(*, business, sale_id, user) -> tuple[SaleTreasuryIssue, int, dict[str, Any]]:
  """Vuelve a registrar la distribución de una venta marcada, con sus líneas originales.

  No modifica la venta, los pagos, el stock ni la caja. Todo o nada: si
  todavía falta una cuenta, no escribe movimientos y deja el intento en
  `attempts`. Serializado por el lock de la marca: un segundo intento
  simultáneo espera y encuentra la venta ya registrada (0 movimientos).
  Una falla a mitad de la escritura revierte todo, incluido el intento.
  """
  with transaction.atomic():
    issue = (
      SaleTreasuryIssue.objects.select_for_update()
      .select_related('sale__business')
      .filter(business=business, sale_id=sale_id)
      .first()
    )
    if issue is None:
      raise IssueNotFound()
    if issue.resolved_at is not None:
      return issue, 0, sale_treasury_status(issue.sale)
    written = post_sale_payments(issue.sale, created_by=user, recovered=True)
    status = sale_treasury_status(issue.sale)
    now = timezone.now()
    issue.attempts = [*issue.attempts, {
      'at': now.isoformat(),
      'by_id': getattr(user, 'pk', None),
      'by': getattr(user, 'email', '') or getattr(user, 'username', ''),
      'result': status['status'],
      'written': written,
      'detail': status['detail'],
    }]
    fields = ['attempts']
    if status['status'] in ('posted', 'posted_cancelled_sale'):
      issue.resolved_at = now
      issue.resolved_by = user if getattr(user, 'is_authenticated', False) else None
      fields += ['resolved_at', 'resolved_by']
    elif status['detail']:
      issue.detail = status['detail']
      fields.append('detail')
    issue.save(update_fields=fields)
    return issue, written, status


def sale_treasury_status(sale: Sale) -> dict[str, Any]:
  """Estado del registro financiero de una venta (solo lectura).

  Circuito anterior (`legacy_total`, ingreso al vender):
  - `legacy_total`: tiene la transacción única por el total.
  - `legacy_no_income`: no la tiene (por ejemplo, el negocio no tenía cuentas
    entonces). Sus cobros posteriores tampoco se registran.

  Circuito nuevo (`per_payment`, ingreso al cobrar):
  - `awaiting_collection`: sin cobros todavía; nada que registrar.
  - `posted`: todas las líneas con dinero tienen su transacción
    (`pending_collection` dice si queda saldo por cobrar).
  - `posted_cancelled_sale`: ídem, en una venta anulada (el cobro sigue registrado).
  - `incomplete`: falta registrar alguna línea; `detail` dice qué medio no
    tiene cuenta y `pending_to_register` cuánto.
  - `not_used`: el negocio no tiene cuentas activas.
  - `nothing_to_post`: sin dinero ingresado (por ejemplo, todo a cuenta corriente).
  """
  business = sale.business
  all_lines = list(Payment.objects.filter(sale=sale))
  not_money = sum((l.amount for l in all_lines if l.method in NOT_MONEY_IN), Decimal('0'))
  paid = sum((l.amount for l in all_lines), Decimal('0'))
  pending_collection = max((sale.total or Decimal('0')) - paid, Decimal('0'))
  result: dict[str, Any] = {
    'circuit': sale.treasury_circuit,
    'not_money_in': f'{not_money:.2f}',
    'pending_collection': f'{pending_collection:.2f}',
    'pending_to_register': '0.00',
    'detail': '',
  }
  if sale.treasury_circuit != Sale.TreasuryCircuit.PER_PAYMENT:
    return {**result, 'status': 'legacy_total' if _legacy_total_exists(sale) else 'legacy_no_income'}
  lines = [l for l in all_lines if l.method not in NOT_MONEY_IN and l.amount > 0]
  if not lines:
    if all_lines:
      return {**result, 'status': 'nothing_to_post'}
    return {**result, 'status': 'awaiting_collection' if pending_collection > 0 else 'nothing_to_post'}
  posted = set(Transaction.objects.filter(sale_payment__in=lines).values_list('sale_payment_id', flat=True))
  unposted = [l for l in lines if l.pk not in posted]
  if not unposted:
    status = 'posted_cancelled_sale' if sale.status == Sale.Status.CANCELLED else 'posted'
    return {**result, 'status': status}
  if not posted and not business_uses_treasury(business):
    return {**result, 'status': 'not_used'}
  settings = TreasurySettings.objects.filter(business=business).first()
  missing = sorted({l.method for l in unposted if resolve_account(business, l.method, settings) is None})
  detail = f'Sin cuenta válida para: {", ".join(missing)}.' if missing else 'Líneas sin registrar.'
  pending_amount = sum((l.amount for l in unposted), Decimal('0'))
  return {**result, 'status': 'incomplete', 'detail': detail, 'pending_to_register': f'{pending_amount:.2f}'}
