"""Qué impide enviar un borrador (F1: evaluación solamente, sin envío).

F1 no tiene emisión: `emission_not_implemented` está siempre presente y no
hay configuración que lo quite. El resto de los bloqueos describe lo que F2
deberá exigir, para que una operación completamente validada no dependa de
preguntas sobre operaciones que no incluye.
"""
from __future__ import annotations

from decimal import Decimal

from .constants import (
    OP_ANONYMOUS_CONSUMER,
    OP_CREDIT_NOTE,
    OP_DEFERRED_PAYMENT,
    OP_DISCOUNT,
    OP_INVOICE_A_TO_MONOTRIBUTO,
    OP_INVOICE_C,
    OP_SURCHARGE,
    OP_UNIT_PRICE_3_DECIMALS,
    PAYMENT_CONDITION_DAYS,
    PROVIDER_ANSWERED,
    PROVIDER_QUESTIONS,
    QUESTION_GENERAL,
    QUESTION_OPERATION,
)
from .rules import Issue

PROVISIONAL_DUE_DATE_RULE = 'provisional_issue_date'
# Solo prueba DEV de contado: vencimiento = fecha de emisión. No vale en
# producción (presend lo bloquea fuera de DEV).
DEV_CASH_SAME_DAY_RULE = 'dev_test_cash_same_day'


def pending_questions(answered: frozenset[str] | None = None) -> list[tuple[str, str, str, str | None, str]]:
    done = PROVIDER_ANSWERED if answered is None else answered
    return [q for q in PROVIDER_QUESTIONS if q[1] not in done]


def draft_operations(snapshot: dict, *, kind: str = 'invoice') -> set[str]:
    """Operaciones que incluye un borrador, a partir de su copia."""
    ops: set[str] = set()
    payload = snapshot.get('payload') or {}
    comprobante = payload.get('comprobante') or {}
    letter = (comprobante.get('tipo') or '').rsplit(' ', 1)[-1]
    receiver = snapshot.get('receiver') or {}
    sale = snapshot.get('sale') or {}

    if kind == 'credit_note':
        ops.add(OP_CREDIT_NOTE)
    if letter == 'C':
        ops.add(OP_INVOICE_C)
    if letter == 'A' and receiver.get('condition') == 'M':
        ops.add(OP_INVOICE_A_TO_MONOTRIBUTO)
    if receiver.get('anonymous'):
        ops.add(OP_ANONYMOUS_CONSUMER)
    discount = Decimal(sale.get('discount') or '0')
    if discount > 0:
        ops.add(OP_DISCOUNT)
    elif discount < 0:
        ops.add(OP_SURCHARGE)
    for item in snapshot.get('items') or []:
        price = item.get('unit_price_net')
        if price is not None and Decimal(price) != Decimal(price).quantize(Decimal('0.01')):
            ops.add(OP_UNIT_PRICE_3_DECIMALS)
            break
    days = PAYMENT_CONDITION_DAYS.get(snapshot.get('payment_condition'))
    if days is None or days > 0:
        ops.add(OP_DEFERRED_PAYMENT)
    return ops


def send_blockers(voucher, *, answered: frozenset[str] | None = None) -> list[Issue]:
    """Bloqueos de envío de un borrador. Nunca vacía en F1."""
    issues = [Issue('emission_not_implemented', 'F1 no emite comprobantes.')]
    if voucher.status != voucher.Status.DRAFT:
        issues.append(Issue('voucher_not_draft', 'Solo un borrador puede enviarse.'))
    snapshot = voucher.snapshot or {}
    if snapshot.get('payment_due_date_rule', PROVISIONAL_DUE_DATE_RULE) == PROVISIONAL_DUE_DATE_RULE:
        issues.append(Issue(
            'payment_due_date_provisional',
            'El vencimiento de pago es provisorio: falta resolver la condición de pago.',
        ))
    ops = draft_operations(snapshot, kind=voucher.kind)
    for qid, code, category, scope, message in pending_questions(answered):
        if category == QUESTION_GENERAL or (category == QUESTION_OPERATION and scope in ops):
            issues.append(Issue(
                'provider_answer_pending',
                f'{qid}: {message}',
                detail={'question': qid, 'code': code, 'category': category, 'operation': scope},
            ))
    return issues
