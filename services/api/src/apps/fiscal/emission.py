"""F2: envío persistente, conciliación y revisión manual. Diseño §5 y §13.

**La emisión real sigue deshabilitada.** `dispatch` exige `send_blockers` vacío
y la puerta incluye siempre `emission_not_implemented`. La única excepción es
una `DevEmissionAuthorization` válida: ambiente DEV, DEBUG y
`FISCAL_DEV_EMISSION_ENABLED`, de un solo uso y ligada al hash del pedido
revisado. Se consume en la misma transacción que pasa el comprobante a
`sending`. Producción no está en `ENABLED_ENVIRONMENTS`.

Idempotencia local (el proveedor no valida la unicidad de la referencia):
- el comprobante es la solicitud persistente, con una referencia estable;
- el paso a `sending` se confirma **antes** de llamar; los índices únicos
  parciales impiden dos pendientes por punto de venta o dos facturas por venta;
- un resultado desconocido queda `uncertain` y **nunca** se reenvía. Una
  consulta sin resultados no prueba que no se procesó (no hay garantía
  documentada) y una autorización humana no cambia eso: el caso pasa a revisión
  manual (`review`). Corregir es un comprobante nuevo después de resolverlo.
Todo el estado vive en PostgreSQL: ni Redis ni una cola guardan trabajo.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Callable

from django.conf import settings as dj_settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import demo_guard
from .client import TransportError, TransportTimeout, TusFacturasClient, _strip_secrets
from .emission_gate import send_blockers
from .models import (
    DevEmissionAuthorization,
    ElectronicVoucher,
    ElectronicVoucherAttempt,
    FiscalPointOfSale,
    FiscalSettings,
)
from .preparation import argentina_today
from .presend import DISCARD_CODES, presend_issues

V = ElectronicVoucher
A = ElectronicVoucherAttempt
ENV = FiscalSettings.Environment

# Ambientes en los que se puede enviar. Producción no.
ENABLED_ENVIRONMENTS = frozenset({ENV.DEV})

ENQUEUE_TIMEOUT_SECONDS = 30
STALE_SENDING_AFTER = timedelta(minutes=5)
AUTHORIZATION_TTL = timedelta(hours=2)
TOTAL_TOLERANCE = Decimal('0.01')

# sender(request_con_credenciales, timeout) -> (http_status, body). Puede lanzar
# TransportTimeout/TransportError. Se inyecta siempre: no hay uno por defecto.
Sender = Callable[[dict, float], tuple[int, str]]


class EmissionError(Exception):
    code = 'emission_error'

    def __init__(self, message: str, *, codes: tuple[str, ...] = ()):
        super().__init__(message)
        self.codes = codes


class EmissionBlocked(EmissionError):
    code = 'emission_blocked'


class PointOfSaleBusy(EmissionError):
    code = 'point_of_sale_busy'


class EnvironmentMismatch(EmissionError):
    code = 'environment_mismatch'


@dataclass(frozen=True)
class DispatchResult:
    voucher_id: str
    status: str
    attempt_id: str | None


def _now(now: datetime | None) -> datetime:
    return now or timezone.now()


def enqueue_request(voucher: ElectronicVoucher) -> dict:
    """Pedido de `nuevo_encola` sin credenciales: copia del borrador con
    `numero = 0` y la referencia estable del comprobante."""
    payload = json.loads(json.dumps((voucher.snapshot or {}).get('payload') or {}))
    comprobante = payload.setdefault('comprobante', {})
    comprobante['numero'] = 0
    comprobante['external_reference'] = voucher.external_reference
    return payload


def request_sha256(request: dict) -> str:
    return hashlib.sha256(json.dumps(request, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def dev_emission_switch_on() -> bool:
    return bool(dj_settings.DEBUG and getattr(dj_settings, 'FISCAL_DEV_EMISSION_ENABLED', False))


# ---------------------------------------------------------------- autorización

def create_dev_authorization(voucher_id, *, business, user, plan_api_dev_confirmed: bool,
                             arca_not_linked_confirmed: bool, responsable_inscripto_confirmed: bool,
                             billing_scope_confirmed: bool, note: str = '',
                             now: datetime | None = None) -> DevEmissionAuthorization:
    """Registra la autorización de UNA solicitud DEV para el pedido tal como
    está hoy. Las confirmaciones del panel son declaraciones del operador."""
    if not getattr(user, 'is_authenticated', False):
        raise EmissionBlocked('La autorización requiere un usuario.', codes=('user_required',))
    if not (plan_api_dev_confirmed and arca_not_linked_confirmed
            and responsable_inscripto_confirmed and billing_scope_confirmed):
        raise EmissionBlocked('Faltan las confirmaciones del panel.', codes=('panel_not_attested',))
    with transaction.atomic():
        voucher = V.objects.select_for_update().get(pk=voucher_id, business=business)
        fiscal = FiscalSettings.objects.get(business_id=voucher.business_id)
        codes = [i.code for i in presend_issues(voucher)]
        # La autorización solo puede levantar `emission_not_implemented`.
        codes += [i.code for i in send_blockers(voucher) if i.code != 'emission_not_implemented']
        if fiscal.environment != ENV.DEV:
            codes.append('environment_not_dev')
        if not dj_settings.DEBUG:
            codes.append('debug_required')
        if codes:
            raise EmissionBlocked('El borrador no puede autorizarse.', codes=tuple(dict.fromkeys(codes)))
        request = enqueue_request(voucher)
        return DevEmissionAuthorization.objects.create(
            business_id=voucher.business_id, voucher=voucher, request_sha256=request_sha256(request),
            external_reference=voucher.external_reference, total=voucher.total,
            voucher_type=voucher.voucher_type, point_of_sale_number=int(request['comprobante']['punto_venta']),
            plan_api_dev_confirmed=True, arca_not_linked_confirmed=True,
            responsable_inscripto_confirmed=True, billing_scope_confirmed=True,
            billing_scope=(voucher.snapshot or {}).get('billing_scope', ''), note=note[:500],
            authorized_by=user, expires_at=_now(now) + AUTHORIZATION_TTL,
        )


def _authorization_issues(auth: DevEmissionAuthorization | None, voucher, fiscal, request, at) -> list[str]:
    if auth is None:
        return ['authorization_missing']
    codes = []
    if auth.voucher_id != voucher.pk or auth.business_id != voucher.business_id:
        codes.append('authorization_other_voucher')
    if auth.consumed_at is not None:
        codes.append('authorization_consumed')
    if auth.expires_at <= at:
        codes.append('authorization_expired')
    if auth.request_sha256 != request_sha256(request):
        codes.append('authorization_request_changed')
    if fiscal.environment != ENV.DEV or auth.environment != ENV.DEV:
        codes.append('authorization_not_dev')
    if not dev_emission_switch_on():
        codes.append('dev_emission_switch_off')
    return codes


# ---------------------------------------------------------------------- envío

def dispatch(voucher_id, *, business, sender: Sender, authorization_id=None, user=None,
             now: datetime | None = None, timeout: float = ENQUEUE_TIMEOUT_SECONDS) -> DispatchResult:
    if sender is None:
        raise EmissionBlocked('Se requiere un sender explícito.', codes=('no_sender',))
    at = _now(now)

    # Fase 1: validar, consumir la autorización y pasar a `sending`, confirmado
    # antes de cualquier red.
    discard, discard_codes = False, []
    try:
        with transaction.atomic():
            # Orden de bloqueo: venta, comprobante, punto de venta. Es el mismo
            # orden que la preparación y el guard de la venta (venta y después
            # comprobantes); el inverso podía terminar en deadlock.
            from apps.sales.models import Sale
            sale_id = V.objects.filter(pk=voucher_id, business=business).values_list('sale_id', flat=True).first()
            if sale_id is None:
                raise V.DoesNotExist('El comprobante no existe en este negocio.')
            Sale.objects.select_for_update().get(pk=sale_id)
            voucher = V.objects.select_for_update().get(pk=voucher_id, business=business)
            if voucher.point_of_sale_id is None:
                raise EmissionBlocked('El comprobante no tiene punto de venta.', codes=('no_point_of_sale',))
            pos = FiscalPointOfSale.objects.select_for_update().get(
                pk=voucher.point_of_sale_id, business_id=voucher.business_id,
            )
            fiscal = FiscalSettings.objects.get(business_id=voucher.business_id)
            request = enqueue_request(voucher)
            codes: list[str] = []
            if voucher.status != V.Status.DRAFT:
                codes.append('voucher_not_sendable')
            if not fiscal.enabled:
                codes.append('fiscal_disabled')
            if fiscal.environment not in ENABLED_ENVIRONMENTS:
                codes.append('environment_not_enabled')
            if not pos.has_credentials:
                codes.append('credentials_missing')
            presend = [i.code for i in presend_issues(voucher, today=argentina_today(at))]
            codes += presend
            auth = None
            if authorization_id is not None:
                auth = DevEmissionAuthorization.objects.select_for_update().filter(pk=authorization_id).first()
            gate = [i.code for i in send_blockers(voucher)]
            # Solo una autorización DEV válida levanta `emission_not_implemented`
            # (la puerta real lo incluye siempre). Cualquier otro bloqueo se
            # mantiene, y una autorización recibida se valida siempre.
            needs_auth = 'emission_not_implemented' in gate or authorization_id is not None
            auth_codes = _authorization_issues(auth, voucher, fiscal, request, at) if needs_auth else []
            if auth_codes:
                codes += gate + auth_codes
            else:
                codes += [c for c in gate if c != 'emission_not_implemented']
            if 'point_of_sale_busy' in codes:
                raise PointOfSaleBusy('El punto de venta tiene otro comprobante sin resolver.',
                                      codes=tuple(dict.fromkeys(codes)))
            if codes:
                discard = voucher.status == V.Status.DRAFT and any(c in DISCARD_CODES for c in presend)
                discard_codes = [c for c in presend if c in DISCARD_CODES]
                raise EmissionBlocked('El comprobante no puede enviarse.', codes=tuple(dict.fromkeys(codes)))
            credentials = pos.get_credentials()
            # Credenciales de la demo local: solo contra el proveedor falso.
            # Falla antes de consumir la autorización o marcar `sending`.
            demo_codes = demo_guard.issues(credentials)
            if demo_codes:
                raise EmissionBlocked('La demo local requiere su proveedor falso.', codes=tuple(demo_codes))
            if auth is not None:
                auth.consumed_at = at
                auth.save(update_fields=['consumed_at'])
            voucher.status = V.Status.SENDING
            voucher.dispatch_environment = fiscal.environment
            voucher.dispatch_count += 1
            voucher.last_dispatch_at = at
            voucher.save(update_fields=[
                'status', 'dispatch_environment', 'dispatch_count', 'last_dispatch_at', 'updated_at',
            ])
    except IntegrityError as exc:
        raise PointOfSaleBusy('El punto de venta tiene otro comprobante sin resolver.',
                              codes=('point_of_sale_busy',)) from exc
    except EmissionBlocked:
        if discard:
            # §13.2: si la venta o los datos cambiaron, el borrador no se edita: se descarta.
            now = timezone.now()
            V.objects.filter(pk=voucher_id, business=business, status=V.Status.DRAFT).update(
                status=V.Status.DISCARDED, updated_at=now, discarded_at=now,
                discard_reason=('Comprobación previa: ' + ', '.join(discard_codes))[:255],
            )
        raise
    dispatch_number = voucher.dispatch_count

    # Fase 2: una sola llamada, sin reintentos.
    t0 = time.monotonic()
    http_status, parsed, detail = None, None, ''
    try:
        http_status, text = sender({**credentials, **request}, timeout)
    except TransportTimeout:
        new_status, detail = V.Status.UNCERTAIN, 'timeout'
    except TransportError as exc:
        new_status, detail = V.Status.UNCERTAIN, f'transport_error:{type(exc).__name__}'
    else:
        new_status, parsed, detail = _interpret_enqueue(http_status, text, voucher.external_reference)
    duration_ms = int((time.monotonic() - t0) * 1000)
    outcome = {
        V.Status.QUEUED: A.Outcome.OK,
        V.Status.REJECTED: A.Outcome.PROVIDER_ERROR,
    }.get(new_status, A.Outcome.UNVERIFIED)

    # Fase 3: registrar el intento y el estado, solo si nadie lo cambió.
    with transaction.atomic():
        locked = V.objects.select_for_update().get(pk=voucher.pk)
        attempt = A.objects.create(
            business_id=locked.business_id, point_of_sale_id=locked.point_of_sale_id, voucher=locked,
            operation=A.Operation.ENQUEUE, environment=locked.dispatch_environment, outcome=outcome,
            http_status=http_status, request_redacted=request,
            response_body=_strip_secrets(parsed, credentials) if parsed is not None else None,
            error_detail=detail[:500], duration_ms=duration_ms,
            created_by=user if getattr(user, 'is_authenticated', False) else None,
        )
        if locked.status == V.Status.SENDING and locked.dispatch_count == dispatch_number:
            locked.status = new_status
            update = ['status', 'updated_at']
            if new_status == V.Status.REVIEW:
                locked.review_reason = detail[:64]
                update.append('review_reason')
            locked.save(update_fields=update)
    return DispatchResult(str(locked.pk), locked.status, str(attempt.pk))


def _interpret_enqueue(http_status: int, text: str, reference: str):
    if http_status != 200:
        return V.Status.UNCERTAIN, None, f'http_{http_status}'
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return V.Status.UNCERTAIN, None, 'unreadable_response'
    if not isinstance(parsed, dict):
        return V.Status.UNCERTAIN, None, 'unreadable_response'
    flag = str(parsed.get('error', '')).strip().upper()
    if flag == 'S':
        if parsed.get('mantenimiento'):
            return V.Status.UNCERTAIN, parsed, 'maintenance'
        return V.Status.REJECTED, parsed, 'provider_rejected'
    if flag == 'N':
        echoed = str(parsed.get('external_reference') or '').strip()
        if echoed != reference:
            # Sin eco exacto de la referencia la aceptación es ambigua.
            return V.Status.REVIEW, parsed, 'reference_mismatch' if echoed else 'reference_not_echoed'
        return V.Status.QUEUED, parsed, ''
    return V.Status.UNCERTAIN, parsed, 'unexpected_response'


def expire_stale_sending(*, now: datetime | None = None) -> int:
    """`sending` más viejo que el tiempo máximo (proceso caído) → `uncertain`."""
    limit = _now(now) - STALE_SENDING_AFTER
    return V.objects.filter(status=V.Status.SENDING, last_dispatch_at__lt=limit).update(
        status=V.Status.UNCERTAIN, updated_at=timezone.now(),
    )


# ---------------------------------------------------------------- conciliación

RECONCILABLE = (V.Status.UNCERTAIN, V.Status.QUEUED, V.Status.REVIEW)


def reconcile(voucher_id, *, business, transport, user=None, now: datetime | None = None) -> DispatchResult:
    """Una consulta `EXT_REF` con las credenciales del mismo negocio y ambiente.
    Solo una coincidencia única y exacta cambia a `issued`/`queued`; una
    ausencia de resultados nunca libera nada: `uncertain` pasa a `review`."""
    at = _now(now)
    voucher = V.objects.get(pk=voucher_id, business=business)
    if voucher.status not in RECONCILABLE:
        raise EmissionError('Este comprobante no se concilia.', codes=('not_reconcilable',))
    fiscal = FiscalSettings.objects.get(business_id=voucher.business_id)
    if not voucher.dispatch_environment or fiscal.environment != voucher.dispatch_environment:
        raise EnvironmentMismatch('El ambiente actual no es el del envío.', codes=('environment_mismatch',))
    pos = FiscalPointOfSale.objects.get(pk=voucher.point_of_sale_id, business_id=voucher.business_id)
    credentials = pos.get_credentials()
    demo_codes = demo_guard.issues(credentials)
    if demo_codes:
        raise EmissionBlocked('La demo local requiere su proveedor falso.', codes=tuple(demo_codes))

    query = TusFacturasClient(transport).query_by_external_reference(credentials, voucher.external_reference)
    new_status, detail, fields = _evaluate(voucher, query)

    with transaction.atomic():
        locked = V.objects.select_for_update().get(pk=voucher.pk)
        attempt = A.objects.create(
            business_id=locked.business_id, point_of_sale_id=locked.point_of_sale_id, voucher=locked,
            operation=A.Operation.RECONCILE, environment=locked.dispatch_environment, outcome=query.outcome,
            http_status=query.http_status, request_redacted=query.request_redacted,
            response_body={'comprobantes': list(query.vouchers), 'errores': list(query.errors)},
            error_detail=(detail or query.error_detail)[:500], duration_ms=query.duration_ms,
            created_by=user if getattr(user, 'is_authenticated', False) else None,
        )
        if now is not None:
            A.objects.filter(pk=attempt.pk).update(created_at=at)
        if new_status and locked.status in RECONCILABLE and new_status != locked.status:
            fields = dict(fields)
            # El motivo queda en el comprobante al pasar a revisión (y en el
            # intento siempre); al salir de revisión se limpia.
            if new_status == V.Status.REVIEW:
                fields['review_reason'] = detail[:64]
            elif locked.status == V.Status.REVIEW:
                fields['review_reason'] = ''
            locked.status = new_status
            for name, value in fields.items():
                setattr(locked, name, value)
            locked.save(update_fields=['status', 'updated_at', *fields])
    return DispatchResult(str(locked.pk), locked.status, str(attempt.pk))


def _evaluate(voucher: ElectronicVoucher, query):
    """(nuevo estado o None, detalle, campos). Todo lo ambiguo → `review`."""
    if query.outcome == A.Outcome.NOT_FOUND:
        if voucher.status == V.Status.UNCERTAIN:
            return V.Status.REVIEW, 'not_found_without_guarantee', {}
        return None, 'not_found', {}
    if query.outcome != A.Outcome.OK:
        return None, '', {}
    if len(query.vouchers) != 1:
        return V.Status.REVIEW, 'multiple_matches', {}
    item = query.vouchers[0]
    comp = item.get('comprobante') if isinstance(item.get('comprobante'), dict) else None
    client = item.get('cliente') if isinstance(item.get('cliente'), dict) else None
    if comp is None or client is None:
        return V.Status.REVIEW, 'ambiguous_response', {}
    payload = (voucher.snapshot or {}).get('payload') or {}
    sent_comp, sent_client = payload.get('comprobante') or {}, payload.get('cliente') or {}
    checks = {
        'reference': str(comp.get('external_reference', '')).strip() == voucher.external_reference,
        'voucher_type': str(comp.get('tipo', '')).strip().upper() == voucher.voucher_type.upper(),
        'point_of_sale': _int(comp.get('punto_venta')) is not None
        and _int(comp.get('punto_venta')) == _int(sent_comp.get('punto_venta')),
        'total': _dec(comp.get('total')) is not None and abs(_dec(comp.get('total')) - voucher.total) <= TOTAL_TOLERANCE,
        'receiver_document_type': _norm(client.get('documento_tipo')) == _norm(sent_client.get('documento_tipo'))
        and bool(_norm(client.get('documento_tipo'))),
        'receiver_document_number': _digits(client.get('documento_nro')) == _digits(sent_client.get('documento_nro'))
        and bool(_digits(client.get('documento_nro'))),
    }
    failed = sorted(name for name, ok in checks.items() if not ok)
    if failed:
        return V.Status.REVIEW, 'mismatch:' + ','.join(failed), {}
    status = str(comp.get('status', '')).strip().upper()
    cae = str(comp.get('cae') or '').strip()
    if status == 'EMITIDO':
        if voucher.dispatch_environment == ENV.DEV:
            if cae:
                # API DEV devuelve CAE vacío: uno presente sugiere credenciales no DEV.
                return V.Status.REVIEW, 'dev_response_with_cae', {}
            return V.Status.ISSUED, '', {
                'number': _int(comp.get('numero')), 'cae': '',
                'fiscal_validity': V.FiscalValidity.SIMULATED,
            }
        if not cae:
            return V.Status.REVIEW, 'issued_without_cae', {}
        return V.Status.ISSUED, '', {
            'number': _int(comp.get('numero')), 'cae': cae, 'cae_due_date': _date(comp.get('vencimiento_cae')),
            'fiscal_validity': V.FiscalValidity.VALID,
        }
    if 'ERROR' in status:
        return V.Status.REVIEW, 'provider_queue_error', {}
    if 'COLA' in status:
        return V.Status.QUEUED, '', {}
    return V.Status.REVIEW, 'unknown_status', {}


def _norm(value) -> str:
    return str(value or '').strip().upper()


def _digits(value) -> str:
    return ''.join(ch for ch in str(value or '') if ch.isdigit())


def _int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _dec(value):
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        return None


def _date(value):
    try:
        return datetime.strptime(str(value).strip(), '%d/%m/%Y').date()
    except (TypeError, ValueError):
        return None
