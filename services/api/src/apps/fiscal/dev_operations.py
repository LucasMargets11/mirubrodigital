"""Incremento 3: operar la emisión **simulada** de API DEV desde Mi Rubro.

Reutiliza sin cambiar su contrato: `prepare_invoice`, `presend_issues`,
`send_blockers`, `emission.dispatch` (tres fases, bloqueo de venta y punto de
venta, índices únicos), `DevEmissionAuthorization` (hash del pedido y un solo
uso), `emission.reconcile` (coincidencia estricta) y el receptor de webhooks.

Lo nuevo:
- `request_dev_emission`: el request web solo **registra** una
  `DevEmissionRequest`. La ejecuta `process_dev_queue`, en otro proceso.
- `process_dev_queue`: recupera procesos caídos sin repetir envíos, ejecuta
  solicitudes pendientes de a una y concilia lo que corresponde.
- Conciliación automática acotada (`RECONCILE_BACKOFF`), sin dos procesos a la
  vez sobre el mismo comprobante; al agotarse sin resolver, `review`.
- Historial y paquete de revisión saneados: nunca credenciales ni cuerpos
  crudos del proveedor.

Nada habilita producción: `dispatch` solo envía en `ENABLED_ENVIRONMENTS`
(DEV), el sender DEV exige DEBUG y el interruptor, y la autorización es DEV.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.conf import settings as dj_settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from . import demo_guard, emission
from .emission_gate import send_blockers
from .models import (
    DevEmissionAuthorization,
    DevEmissionRequest,
    DevReconcileRequest,
    ElectronicVoucher,
    ElectronicVoucherAttempt,
    FiscalSettings,
)
from .presend import presend_issues

logger = logging.getLogger(__name__)

V = ElectronicVoucher
A = ElectronicVoucherAttempt
R = DevEmissionRequest
ENV = FiscalSettings.Environment

REQUIRED_PERMISSIONS = ('issue_invoices', 'emit_dev_invoices')

# Espera antes de cada conciliación automática; su largo es el máximo de
# consultas automáticas. Después solo se concilia a pedido de una persona.
# Límites de configuración DEV (`config/settings.py`, FISCAL_DEV_RECONCILE_*).
RECONCILE_BACKOFF = tuple(timedelta(minutes=m) for m in dj_settings.FISCAL_DEV_RECONCILE_BACKOFF_MINUTES)
RECONCILE_CLAIM_TTL = timedelta(seconds=dj_settings.FISCAL_DEV_RECONCILE_CLAIM_TTL_SECONDS)
MANUAL_RECONCILE_MIN_INTERVAL = timedelta(seconds=dj_settings.FISCAL_DEV_RECONCILE_MANUAL_MIN_INTERVAL_SECONDS)
# Una solicitud `processing` más vieja que esto tuvo el proceso caído. Mayor
# que `STALE_SENDING_AFTER`, para que antes el comprobante pase a `uncertain`.
STALE_PROCESSING_AFTER = emission.STALE_SENDING_AFTER + timedelta(minutes=1)
# Veces que una solicitud puede volver a `pending` (solo si es seguro que no
# hubo llamada).
MAX_CLAIMS = 3
ACTIVE_REQUEST_STATUSES = (R.Status.PENDING, R.Status.PROCESSING)
AUTO_RECONCILE_STATUSES = (V.Status.QUEUED, V.Status.UNCERTAIN)

IDEMPOTENCY_KEY_RE = re.compile(r'^[A-Za-z0-9_\-]{8,128}$')

ENQUEUE_SUMMARY_KEYS = ('error', 'rta', 'comprobante_nro', 'comprobante_tipo', 'observaciones')


class OperationError(emission.EmissionError):
    """Error de operación con código para la API."""


class Conflict(OperationError):
    code = 'conflict'


class TooSoon(OperationError):
    code = 'too_soon'


def _now(now: datetime | None) -> datetime:
    return now or timezone.now()


# ------------------------------------------------------------------- revisión

def review_package(voucher: ElectronicVoucher) -> dict:
    """Lo que la persona revisa antes de autorizar. El pedido nunca contiene
    credenciales (se agregan solo dentro de `dispatch`)."""
    fiscal = FiscalSettings.objects.filter(business_id=voucher.business_id).first()
    snapshot = voucher.snapshot or {}
    request = emission.enqueue_request(voucher)
    is_draft = voucher.status == V.Status.DRAFT
    presend = [i.as_dict() for i in presend_issues(voucher)] if is_draft else []
    gate = [i.as_dict() for i in send_blockers(voucher)] if is_draft else []
    environment = fiscal.environment if fiscal else ''
    return {
        'voucher': voucher_summary(voucher),
        'environment': environment,
        'simulated': environment == ENV.DEV,
        'fiscal_validity_notice': 'Simulado (API DEV): sin validez fiscal' if environment == ENV.DEV else '',
        'request': request,
        'request_sha256': emission.request_sha256(request),
        'calculation': snapshot.get('calculation'),
        'rules': {
            'payment_due_date': snapshot.get('payment_due_date_rule', ''),
            'billing_scope': snapshot.get('billing_scope', ''),
            'billing_period': snapshot.get('billing_period_rule', ''),
        },
        'presend_issues': presend,
        # `emission_not_implemented` siempre está: solo la levanta una
        # autorización DEV válida.
        'send_blockers': gate,
        'dev_emission_available': dev_emission_available(voucher.business_id),
        'required_confirmations': [
            'plan_api_dev_confirmed', 'arca_not_linked_confirmed',
            'responsable_inscripto_confirmed', 'billing_scope_confirmed',
        ],
    }


def dev_emission_available(business_id) -> bool:
    fiscal = FiscalSettings.objects.filter(business_id=business_id).first()
    return bool(fiscal and fiscal.environment == ENV.DEV and emission.dev_emission_switch_on())


# ---------------------------------------------------------------- autorización

def authorize(voucher_id, *, business, user, request_sha256: str, confirmations: dict, note: str = '',
              now: datetime | None = None) -> DevEmissionAuthorization:
    """Autoriza el pedido que la persona revisó: si el hash ya no es el actual,
    no se autoriza (hay que volver a revisar)."""
    voucher = V.objects.get(pk=voucher_id, business=business)
    if not dev_emission_available(business.pk):
        raise emission.EmissionBlocked('La emisión DEV no está disponible.', codes=('dev_emission_unavailable',))
    if emission.request_sha256(emission.enqueue_request(voucher)) != request_sha256:
        raise Conflict('El pedido cambió desde la revisión.', codes=('request_changed',))
    if DevEmissionAuthorization.objects.filter(voucher=voucher).exists():
        raise Conflict('Este borrador ya tiene una autorización. Prepará otro.', codes=('authorization_exists',))
    try:
        return emission.create_dev_authorization(
            voucher.pk, business=business, user=user,
            plan_api_dev_confirmed=bool(confirmations.get('plan_api_dev_confirmed')),
            arca_not_linked_confirmed=bool(confirmations.get('arca_not_linked_confirmed')),
            responsable_inscripto_confirmed=bool(confirmations.get('responsable_inscripto_confirmed')),
            billing_scope_confirmed=bool(confirmations.get('billing_scope_confirmed')),
            note=note, now=now,
        )
    except IntegrityError as exc:
        raise Conflict('Este borrador ya tiene una autorización.', codes=('authorization_exists',)) from exc


# ------------------------------------------------------------------ solicitud

@dataclass(frozen=True)
class RequestOutcome:
    request: DevEmissionRequest
    created: bool


def request_dev_emission(voucher_id, *, business, user, membership, authorization_id, idempotency_key: str,
                         now: datetime | None = None) -> RequestOutcome:
    """Registra la solicitud; no llama al proveedor. Repetir la misma clave
    devuelve la misma solicitud (doble clic, reintento HTTP)."""
    at = _now(now)
    if not IDEMPOTENCY_KEY_RE.match(idempotency_key or ''):
        raise OperationError('Falta una Idempotency-Key válida.', codes=('idempotency_key_invalid',))
    existing = R.objects.filter(business=business, idempotency_key=idempotency_key).first()
    if existing is not None:
        if str(existing.voucher_id) != str(voucher_id) or str(existing.authorization_id) != str(authorization_id):
            raise Conflict('Esa Idempotency-Key ya se usó para otra solicitud.', codes=('idempotency_key_reused',))
        return RequestOutcome(existing, False)
    try:
        with transaction.atomic():
            voucher = V.objects.select_for_update().get(pk=voucher_id, business=business)
            auth = DevEmissionAuthorization.objects.filter(
                pk=authorization_id, business=business, voucher=voucher,
            ).first()
            fiscal = FiscalSettings.objects.get(business=business)
            request = emission.enqueue_request(voucher)
            codes = []
            if voucher.status != V.Status.DRAFT:
                codes.append('voucher_not_sendable')
            codes += emission._authorization_issues(auth, voucher, fiscal, request, at)
            # Con el comprobante bloqueado: un doble clic simultáneo con la
            # misma clave encuentra aquí la solicitud del primero.
            same_key = R.objects.filter(business=business, idempotency_key=idempotency_key).first()
            if same_key is not None:
                if str(same_key.voucher_id) != str(voucher.pk) or str(same_key.authorization_id) != str(authorization_id):
                    raise Conflict('Esa Idempotency-Key ya se usó para otra solicitud.', codes=('idempotency_key_reused',))
                return RequestOutcome(same_key, False)
            if codes:
                raise emission.EmissionBlocked('La solicitud no puede registrarse.', codes=tuple(dict.fromkeys(codes)))
            if R.objects.filter(voucher=voucher).exclude(status=R.Status.BLOCKED).exists():
                raise Conflict('Ya hay una solicitud de emisión para este comprobante.',
                               codes=('emission_already_requested',))
            created = R.objects.create(
                business=business, voucher=voucher, authorization=auth, membership=membership,
                requested_by=user, idempotency_key=idempotency_key, request_sha256=auth.request_sha256,
            )
    except IntegrityError:
        # Carrera con la misma clave (doble clic simultáneo) o con otra
        # solicitud del mismo comprobante.
        existing = R.objects.filter(business=business, idempotency_key=idempotency_key).first()
        if existing is not None and str(existing.voucher_id) == str(voucher_id):
            return RequestOutcome(existing, False)
        raise Conflict('Ya hay una solicitud de emisión para este comprobante.',
                       codes=('emission_already_requested',))
    return RequestOutcome(created, True)


# ---------------------------------------------------------------- proceso aparte

@dataclass
class QueueReport:
    expired_sending: int = 0
    requeued: int = 0
    interrupted: int = 0
    processed: int = 0
    reconciled: int = 0


def process_dev_queue(*, now: datetime | None = None, worker: str = '', max_requests: int = 10,
                      max_reconciles: int = 20, sender_factory=None, transport=None,
                      timeout: float | None = None) -> QueueReport:
    """Una pasada. Seguro de correr en varios procesos a la vez.

    `sender_factory`/`transport` se inyectan solo en pruebas; por defecto, el
    sender DEV real (que exige DEBUG, interruptor y ambiente DEV) y HTTPS.
    """
    from .dev_emission import dev_enqueue_sender
    from .http_transport import https_post_json

    report = QueueReport()
    at = _now(now)
    report.expired_sending, report.requeued, report.interrupted = recover_stale(now=at)
    factory = sender_factory or dev_enqueue_sender
    for _ in range(max_requests):
        # Cada toma usa la hora real del momento: una pasada puede durar
        # minutos (varios envíos de hasta 30 s) y `at` es su inicio.
        req = _claim_next_request(_later(at), worker)
        if req is None:
            break
        _execute(req, factory, at=at, timeout=timeout)
        report.processed += 1
    # Con el interruptor apagado no sale ninguna consulta al proveedor.
    if emission.dev_emission_switch_on():
        report.reconciled = reconcile_due(now=at, transport=transport or https_post_json, limit=max_reconciles)
    return report


def recover_stale(*, now: datetime | None = None) -> tuple[int, int, int]:
    """Proceso caído. El comprobante en `sending` vencido pasa a `uncertain` y
    se programa su conciliación. La solicitud vuelve a `pending` solo si es
    seguro que no hubo llamada; si no, queda `interrupted` y **no se repite**."""
    at = _now(now)
    limit = at - emission.STALE_SENDING_AFTER
    stale_ids = list(V.objects.filter(status=V.Status.SENDING, last_dispatch_at__lt=limit)
                     .values_list('pk', flat=True))
    expired = emission.expire_stale_sending(now=at)
    if stale_ids:
        V.objects.filter(pk__in=stale_ids, status=V.Status.UNCERTAIN, next_reconcile_at__isnull=True).update(
            next_reconcile_at=at + RECONCILE_BACKOFF[0], updated_at=timezone.now(),
        )
    requeued = interrupted = 0
    stale = R.objects.filter(status=R.Status.PROCESSING, claimed_at__lt=at - STALE_PROCESSING_AFTER)
    for req_id in list(stale.values_list('pk', flat=True)):
        with transaction.atomic():
            req = R.objects.select_for_update(skip_locked=True).filter(
                pk=req_id, status=R.Status.PROCESSING).first()
            if req is None:
                continue
            voucher = V.objects.select_for_update().get(pk=req.voucher_id)
            auth = DevEmissionAuthorization.objects.get(pk=req.authorization_id)
            # La autorización se consume y `dispatch_count` sube en la misma
            # transacción que confirma `sending`, antes de la red: si ninguno
            # cambió, es seguro que no hubo llamada.
            never_sent = auth.consumed_at is None and voucher.dispatch_count == 0
            if never_sent and voucher.status == V.Status.DRAFT and req.claim_count < MAX_CLAIMS:
                req.status, req.claimed_at, req.claimed_by = R.Status.PENDING, None, ''
                requeued += 1
            elif never_sent:
                req.status, req.finished_at, req.result_codes = R.Status.BLOCKED, at, ['worker_failed_before_send']
            else:
                req.status, req.finished_at = R.Status.INTERRUPTED, at
                req.result_status, req.result_codes = voucher.status, ['process_interrupted']
                interrupted += 1
            req.save(update_fields=['status', 'claimed_at', 'claimed_by', 'finished_at', 'result_status',
                                    'result_codes', 'updated_at'])
    return expired, requeued, interrupted


def _claim_next_request(at: datetime, worker: str) -> DevEmissionRequest | None:
    with transaction.atomic():
        req = (R.objects.select_for_update(skip_locked=True)
               .filter(status=R.Status.PENDING).order_by('created_at').first())
        if req is None:
            return None
        req.status, req.claimed_at, req.claimed_by = R.Status.PROCESSING, at, worker[:64]
        req.claim_count += 1
        req.save(update_fields=['status', 'claimed_at', 'claimed_by', 'claim_count', 'updated_at'])
    return req


REQUIRED_ENTITLEMENT = 'gestion.invoices'


def business_entitled(business) -> bool:
    """Plan y estado de la suscripción, con la misma regla que las vistas
    (`HasEntitlement`: bloqueo por suscripción y entitlement del plan)."""
    from types import SimpleNamespace

    from apps.accounts.permissions import HasEntitlement

    request = SimpleNamespace(business=business)
    view = SimpleNamespace(required_entitlement=REQUIRED_ENTITLEMENT)
    return bool(HasEntitlement().has_permission(request, view))


def requester_allowed(req: DevEmissionRequest) -> bool:
    """Se evalúa al ejecutar: permisos efectivos de quien pidió (rol, cambios
    del rol en el negocio, permisos individuales y estado de la membresía) y
    que el negocio siga con el plan y la suscripción habilitados."""
    if req.membership_id is None:
        return False
    from apps.accounts.service_permissions import membership_effective_permissions

    perms = membership_effective_permissions(req.membership, user=req.requested_by, business=req.business)
    if not all(perms.get(code, False) for code in REQUIRED_PERMISSIONS):
        return False
    return business_entitled(req.business)


def _finish(req: DevEmissionRequest, status: str, *, at, result_status='', codes=(), attempt_id=None):
    R.objects.filter(pk=req.pk, status=R.Status.PROCESSING).update(
        status=status, finished_at=at, result_status=result_status, result_codes=list(codes),
        attempt_id=attempt_id, updated_at=timezone.now(),
    )


def _execute(req: DevEmissionRequest, sender_factory, *, at: datetime, timeout: float | None):
    business = req.business
    if not requester_allowed(req):
        _finish(req, R.Status.BLOCKED, at=at, codes=['requester_not_allowed'])
        return
    try:
        sender = sender_factory(business)
        result = emission.dispatch(
            req.voucher_id, business=business, sender=sender, authorization_id=req.authorization_id,
            user=req.requested_by, timeout=timeout or getattr(dj_settings, 'FISCAL_ENQUEUE_TIMEOUT_SECONDS',
                                                               emission.ENQUEUE_TIMEOUT_SECONDS),
        )
    except emission.EmissionError as exc:
        # Bloqueado antes de la red: `dispatch` no consumió la autorización.
        _finish(req, R.Status.BLOCKED, at=at, codes=list(exc.codes) or [exc.code])
        return
    except Exception:  # noqa: BLE001
        # Desconocido: la solicitud queda `processing` y la recuperación decide
        # con el estado persistido (nunca se repite si pudo haber salido).
        logger.exception('fiscal dev request %s failed during execution', req.pk)
        return
    # El envío pudo tardar (hasta el timeout): el fin y la primera conciliación
    # se cuentan desde que terminó, no desde el inicio de la pasada.
    done = max(at, timezone.now())
    if result.status in AUTO_RECONCILE_STATUSES:
        V.objects.filter(pk=req.voucher_id, next_reconcile_at__isnull=True).update(
            next_reconcile_at=done + RECONCILE_BACKOFF[0], updated_at=timezone.now(),
        )
    _finish(req, R.Status.COMPLETED, at=done, result_status=result.status, attempt_id=result.attempt_id)


# ---------------------------------------------------------------- conciliación

def request_manual_reconcile(voucher_id, *, business, user, now: datetime | None = None) -> ElectronicVoucher:
    """Pide una conciliación (la hace el proceso aparte). Vale también agotada
    la automática o en revisión; nunca reenvía. Queda registrado quién la pidió
    (`DevReconcileRequest`), y el intento que genere se vincula con el pedido."""
    at = _now(now)
    with transaction.atomic():
        voucher = V.objects.select_for_update().get(pk=voucher_id, business=business)
        if voucher.status not in emission.RECONCILABLE:
            raise OperationError('Este comprobante no se concilia.', codes=('not_reconcilable',))
        if voucher.dispatch_environment != ENV.DEV:
            raise OperationError('Solo se concilian envíos DEV desde aquí.', codes=('environment_not_dev',))
        recent = voucher.last_reconcile_at and voucher.last_reconcile_at > at - MANUAL_RECONCILE_MIN_INTERVAL
        pending = DevReconcileRequest.objects.filter(voucher=voucher, status=DevReconcileRequest.Status.PENDING)
        if recent or voucher.reconcile_requested_at is not None or pending.exists():
            raise TooSoon('Ya hay una conciliación reciente o pendiente.', codes=('reconcile_too_soon',))
        voucher.reconcile_requested_at = at
        voucher.save(update_fields=['reconcile_requested_at', 'updated_at'])
        DevReconcileRequest.objects.create(
            business_id=voucher.business_id, voucher=voucher, requested_by=user, requested_at=at,
            voucher_status_before=voucher.status,
        )
    return voucher


def _finish_reconcile_request(req: DevReconcileRequest | None, *, voucher_status: str, at, attempt_id=None,
                              codes=()) -> None:
    """Cierra el pedido manual. Se llama dentro de la transacción que libera
    el comprobante (con su fila bloqueada): o se confirman las dos escrituras o
    ninguna. Solo cierra un pedido todavía pendiente."""
    if req is None:
        return
    DevReconcileRequest.objects.filter(pk=req.pk, status=DevReconcileRequest.Status.PENDING).update(
        status=DevReconcileRequest.Status.COMPLETED if attempt_id else DevReconcileRequest.Status.NOT_RUN,
        attempt_id=attempt_id, finished_at=at, result_codes=list(codes), voucher_status_after=voucher_status,
        updated_at=timezone.now(),
    )


def note_webhook(voucher_id, *, now: datetime | None = None) -> bool:
    """Un webhook `emitido`/`error` adelanta la próxima conciliación
    automática. No cambia el estado ni suma consultas si ya se agotaron."""
    at = _now(now)
    return bool(V.objects.filter(
        pk=voucher_id, status__in=AUTO_RECONCILE_STATUSES, dispatch_environment=ENV.DEV,
        auto_reconcile_count__lt=len(RECONCILE_BACKOFF),
    ).filter(Q(next_reconcile_at__isnull=True) | Q(next_reconcile_at__gt=at)).update(next_reconcile_at=at))


def _later(at: datetime) -> datetime:
    """La hora real si ya pasó `at` (pasadas largas); `at` si es posterior
    (reloj inyectado en pruebas)."""
    return max(at, timezone.now())


def _claim_reconcile(voucher_id, at: datetime) -> datetime | None:
    """Toma el comprobante para conciliar. Un UPDATE condicional: entre
    procesos, solo uno gana. Devuelve el vencimiento escrito (para liberar
    solo la toma propia) o None."""
    until = at + RECONCILE_CLAIM_TTL
    taken = V.objects.filter(pk=voucher_id).filter(
        Q(reconcile_claimed_until__isnull=True) | Q(reconcile_claimed_until__lt=at),
    ).update(reconcile_claimed_until=until)
    return until if taken else None


def reconcile_due(*, now: datetime | None = None, transport, limit: int = 20) -> int:
    at = _now(now)
    due = (V.objects.filter(dispatch_environment=ENV.DEV)
           .filter(Q(status__in=AUTO_RECONCILE_STATUSES, next_reconcile_at__lte=at)
                   | Q(status__in=emission.RECONCILABLE, reconcile_requested_at__isnull=False))
           .order_by('next_reconcile_at').values_list('pk', flat=True)[:limit])
    done = 0
    for voucher_id in list(due):
        claim_at = _later(at)
        until = _claim_reconcile(voucher_id, claim_at)
        if until is None:
            continue
        try:
            if _reconcile_one(voucher_id, at=claim_at, transport=transport):
                done += 1
        finally:
            # Solo se libera la toma propia: si venció y la tomó otro proceso, sigue suya.
            V.objects.filter(pk=voucher_id, reconcile_claimed_until=until).update(reconcile_claimed_until=None)
    return done


def _reconcile_one(voucher_id, *, at: datetime, transport) -> bool:
    """True si se registró una conciliación (manual o automática)."""
    voucher = V.objects.select_related('business').get(pk=voucher_id)
    manual = voucher.reconcile_requested_at is not None
    auto = (not manual and voucher.status in AUTO_RECONCILE_STATUSES
            and voucher.next_reconcile_at is not None and voucher.next_reconcile_at <= at)
    if not (manual or auto):
        return False
    # Conciliación manual: el pedido registrado (quién y cuándo). El intento
    # lleva como autor a quien la pidió, aunque la ejecute este proceso.
    manual_req = (DevReconcileRequest.objects.select_related('requested_by')
                  .filter(voucher_id=voucher.pk, status=DevReconcileRequest.Status.PENDING).first()
                  if manual else None)
    attempt_id, codes = None, ()
    try:
        result = emission.reconcile(voucher.pk, business=voucher.business, transport=transport,
                                    user=manual_req.requested_by if manual_req else None)
        attempt_id = result.attempt_id
    except emission.EmissionError as exc:
        if demo_guard.CODE in exc.codes:
            # Demo sin su proveedor falso: error explícito y sin tocar el
            # estado (no consume el cupo de consultas ni pasa a revisión).
            logger.error('fiscal reconcile %s refused: %s', voucher.pk, demo_guard.CODE)
            return False
        codes = tuple(exc.codes) or (exc.code,)
        logger.warning('fiscal reconcile %s not run: %s', voucher.pk, ','.join(codes))
    except Exception:  # noqa: BLE001
        codes = ('reconcile_failed',)
        logger.exception('fiscal reconcile %s failed', voucher.pk)
    # La consulta pudo tardar: la próxima espera se cuenta desde que terminó.
    at = _later(at)
    with transaction.atomic():
        locked = V.objects.select_for_update().get(pk=voucher.pk)
        fields = ['last_reconcile_at', 'updated_at']
        locked.last_reconcile_at = at
        if manual:
            locked.reconcile_requested_at = None
            fields.append('reconcile_requested_at')
        else:
            locked.auto_reconcile_count += 1
            fields.append('auto_reconcile_count')
        if locked.status not in AUTO_RECONCILE_STATUSES:
            locked.next_reconcile_at = None
        elif not manual and locked.auto_reconcile_count >= len(RECONCILE_BACKOFF):
            # Agotada sin resolver: revisión manual. No libera el punto de
            # venta ni habilita un reenvío.
            locked.status = V.Status.REVIEW
            locked.review_reason = 'reconcile_exhausted'
            locked.next_reconcile_at = None
            fields.append('status')
            fields.append('review_reason')
        elif not manual:
            locked.next_reconcile_at = at + RECONCILE_BACKOFF[locked.auto_reconcile_count]
        fields.append('next_reconcile_at')
        locked.save(update_fields=list(dict.fromkeys(fields)))
        # Misma transacción que la liberación del comprobante: una caída antes
        # del commit revierte las dos y el pedido sigue pendiente (se retoma).
        _finish_reconcile_request(manual_req, voucher_status=locked.status, at=at, attempt_id=attempt_id,
                                  codes=codes)
    return True


# ---------------------------------------------------------------- historial

def voucher_summary(voucher: ElectronicVoucher) -> dict:
    return {
        'id': str(voucher.pk),
        'sale': str(voucher.sale_id),
        'kind': voucher.kind,
        'voucher_type': voucher.voucher_type,
        'status': voucher.status,
        'status_label': voucher.get_status_display(),
        'point_of_sale_number': voucher.point_of_sale.number if voucher.point_of_sale_id else None,
        'external_reference': voucher.external_reference,
        'number': voucher.number,
        'cae': voucher.cae,
        'cae_due_date': voucher.cae_due_date.isoformat() if voucher.cae_due_date else None,
        'fiscal_validity': voucher.fiscal_validity,
        'fiscal_validity_label': voucher.get_fiscal_validity_display() if voucher.fiscal_validity else '',
        'payment_condition': voucher.payment_condition,
        'net_total': str(voucher.net_total),
        'vat_total': str(voucher.vat_total),
        'total': str(voucher.total),
        'sale_total': str(voucher.sale_total),
        'dispatch_environment': voucher.dispatch_environment,
        'dispatch_count': voucher.dispatch_count,
        'last_dispatch_at': _iso(voucher.last_dispatch_at),
        'review_reason': voucher.review_reason,
        'discard_reason': voucher.discard_reason,
        'discarded_at': _iso(voucher.discarded_at),
        'superseded_by': str(voucher.superseded_by_id) if voucher.superseded_by_id else None,
        'created_at': _iso(voucher.created_at),
        'updated_at': _iso(voucher.updated_at),
    }


def voucher_history(voucher: ElectronicVoucher) -> dict:
    auth = DevEmissionAuthorization.objects.filter(voucher=voucher).select_related('authorized_by').first()
    requests = list(voucher.dev_emission_requests.select_related('requested_by').order_by('created_at'))
    active = next((r for r in requests if r.status in ACTIVE_REQUEST_STATUSES), None)
    return {
        'voucher': voucher_summary(voucher),
        'fiscal_validity_notice': 'Simulado (API DEV): sin validez fiscal',
        'dev_emission_available': dev_emission_available(voucher.business_id),
        'supersedes': [str(pk) for pk in voucher.supersedes.values_list('pk', flat=True)],
        'reconciliation': reconciliation_summary(voucher),
        'authorization': authorization_summary(auth) if auth else None,
        # La solicitud que todavía no terminó (pending/processing), si hay.
        # La pantalla la retoma tras recargar en vez de ofrecer otra emisión.
        'active_emission_request': str(active.pk) if active else None,
        'emission_requests': [emission_request_summary(r) for r in requests],
        'attempts': [attempt_summary(a) for a in
                     voucher.attempts.select_related('created_by', 'reconcile_request').order_by('created_at')],
        # Conciliaciones manuales: quién las pidió y qué intento generaron.
        'reconcile_requests': [
            reconcile_request_summary(r)
            for r in voucher.reconcile_requests.select_related('requested_by').order_by('requested_at')
        ],
        'webhook_events': [
            {
                'event': e.event, 'resource': e.resource, 'attempt_number': e.attempt_number,
                'deliveries': e.deliveries, 'received_at': _iso(e.received_at),
                'last_received_at': _iso(e.last_received_at),
            }
            for e in voucher.webhook_events.order_by('received_at')
        ],
    }


def reconcile_request_summary(req: DevReconcileRequest) -> dict:
    return {
        'id': str(req.pk),
        'status': req.status,
        'status_label': req.get_status_display(),
        'requested_by': _user_label(req.requested_by),
        'requested_at': _iso(req.requested_at),
        'voucher_status_before': req.voucher_status_before,
        'voucher_status_after': req.voucher_status_after,
        'attempt': str(req.attempt_id) if req.attempt_id else None,
        'finished_at': _iso(req.finished_at),
        'result_codes': list(req.result_codes or []),
    }


def reconciliation_summary(voucher: ElectronicVoucher) -> dict:
    """Estado de la conciliación y sus límites (configuración DEV)."""
    reconcilable = voucher.status in emission.RECONCILABLE and voucher.dispatch_environment == ENV.DEV
    manual_at = None
    if reconcilable and voucher.reconcile_requested_at is None:
        manual_at = (voucher.last_reconcile_at + MANUAL_RECONCILE_MIN_INTERVAL) if voucher.last_reconcile_at else None
    return {
        'reconcilable': reconcilable,
        'auto_count': voucher.auto_reconcile_count,
        'auto_max': len(RECONCILE_BACKOFF),
        'next_at': _iso(voucher.next_reconcile_at),
        'manual_requested_at': _iso(voucher.reconcile_requested_at),
        'last_at': _iso(voucher.last_reconcile_at),
        'manual_min_interval_seconds': int(MANUAL_RECONCILE_MIN_INTERVAL.total_seconds()),
        # Desde cuándo el servidor aceptaría una conciliación manual (None:
        # ya, o no aplica). El 429 del servidor sigue siendo la regla.
        'manual_available_at': _iso(manual_at),
    }


def authorization_summary(auth: DevEmissionAuthorization) -> dict:
    return {
        'id': str(auth.pk),
        'environment': auth.environment,
        'request_sha256': auth.request_sha256,
        'total': str(auth.total),
        'voucher_type': auth.voucher_type,
        'point_of_sale_number': auth.point_of_sale_number,
        'billing_scope': auth.billing_scope,
        'confirmations': {
            'plan_api_dev_confirmed': auth.plan_api_dev_confirmed,
            'arca_not_linked_confirmed': auth.arca_not_linked_confirmed,
            'responsable_inscripto_confirmed': auth.responsable_inscripto_confirmed,
            'billing_scope_confirmed': auth.billing_scope_confirmed,
        },
        'note': auth.note,
        'authorized_by': _user_label(auth.authorized_by),
        'authorized_at': _iso(auth.authorized_at),
        'expires_at': _iso(auth.expires_at),
        'consumed_at': _iso(auth.consumed_at),
    }


def emission_request_summary(req: DevEmissionRequest) -> dict:
    return {
        'id': str(req.pk),
        'voucher': str(req.voucher_id),
        'authorization': str(req.authorization_id),
        'status': req.status,
        'status_label': req.get_status_display(),
        'requested_by': _user_label(req.requested_by),
        'created_at': _iso(req.created_at),
        'claimed_at': _iso(req.claimed_at),
        'finished_at': _iso(req.finished_at),
        'result_status': req.result_status,
        'result_codes': list(req.result_codes or []),
        'attempt': str(req.attempt_id) if req.attempt_id else None,
    }


def attempt_summary(attempt: ElectronicVoucherAttempt) -> dict:
    """Solo campos elegidos: nunca el pedido ni el cuerpo crudo."""
    body = attempt.response_body if isinstance(attempt.response_body, dict) else {}
    data = {
        'id': str(attempt.pk),
        'operation': attempt.operation,
        'environment': attempt.environment,
        'outcome': attempt.outcome,
        'http_status': attempt.http_status,
        'duration_ms': attempt.duration_ms,
        'error_detail': attempt.error_detail,
        'created_at': _iso(attempt.created_at),
        # Autor: quien pidió la operación (en conciliaciones manuales, quien la
        # solicitó aunque la ejecute el proceso aparte). Vacío si fue automática.
        'requested_by': _user_label(attempt.created_by) if attempt.created_by_id else '',
        'reconcile_request': _reconcile_request_id(attempt),
    }
    if attempt.operation == A.Operation.ENQUEUE:
        summary = {k: _short(body.get(k)) for k in ENQUEUE_SUMMARY_KEYS if k in body}
        summary['errors'] = [_short(e) for e in (body.get('errores') or [])][:20]
        summary['reference_echoed'] = bool(body.get('external_reference'))
        data['provider'] = summary
    elif attempt.operation == A.Operation.RECONCILE:
        items = []
        for item in body.get('comprobantes') or []:
            comp = item.get('comprobante') if isinstance(item, dict) and isinstance(item.get('comprobante'), dict) else {}
            items.append({
                'status': _short(comp.get('status')), 'voucher_type': _short(comp.get('tipo')),
                'point_of_sale': _short(comp.get('punto_venta')), 'number': _short(comp.get('numero')),
                'total': _short(comp.get('total')), 'cae_present': bool(str(comp.get('cae') or '').strip()),
            })
        data['provider'] = {'matches': items, 'errors': [_short(e) for e in (body.get('errores') or [])][:20]}
    return data


def _short(value, limit: int = 300) -> str:
    return '' if value is None else str(value)[:limit]


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _reconcile_request_id(attempt) -> str | None:
    try:
        return str(attempt.reconcile_request.pk)
    except DevReconcileRequest.DoesNotExist:
        return None


def _user_label(user) -> str:
    if user is None:
        return ''
    full = (getattr(user, 'get_full_name', lambda: '')() or '').strip()
    return full or getattr(user, 'email', '') or str(user.pk)
