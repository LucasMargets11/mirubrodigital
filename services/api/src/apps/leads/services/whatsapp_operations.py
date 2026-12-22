"""PROD-14 PR 4.1 — operación centralizada de WhatsApp (Platform Admin y monitoreo).

Lectura transversal (todos los comercios) de lo que ya existe; no crea estados
nuevos ni duplica reglas:

- canales → `admin_whatsapp_channel` (la misma fila y la misma regla de
  `local_status`, `meta_verification` y `attention` que la ficha del cliente);
- origen de la vinculación → `channel_is_es` del aislamiento (evidencia o alta
  vinculada), la misma clasificación que los triggers de 0022;
- altas, desconexiones, rechazos de credencial y solicitudes de eliminación →
  sus modelos de PR 1–3.2, sin campos secretos;
- aislamiento → `waba_isolation_violations` (consulta única de la regla vigente);
- auditoría → `AccessAuditLog` con una allowlist de claves escalares.

Sin escrituras, locks, descifrado ni llamadas a Meta. Nunca devuelve tokens,
códigos de autorización, PIN, digests, ids de sesión de Meta ni contenido de
conversaciones. El número visible se enmascara (últimos 4 dígitos); el
completo sigue en la ficha del cliente con sus permisos de siempre.

`whatsapp_operational_findings` produce las señales de monitoreo (mismo
`Finding` y gravedades que PROD-13F) que consumen el monitor del host
(`receptionist_monitor`) y las notificaciones del panel.
"""
from __future__ import annotations

import datetime as dt
import math
from collections import Counter, defaultdict

from django.db import connection
from django.db.models import Count, Q
from django.utils import timezone

from apps.accounts.models import AccessAuditLog
from apps.business.models import Business
from apps.leads.models import (
    AgentChannel, MetaDataDeletionRequest, ReceptionistConfig, WhatsAppCredentialRejection, WhatsAppDisconnection,
    WhatsAppEmbeddedSignup, waba_isolation_violations,
)

from .receptionist_monitoring import CRITICAL, WARNING, Finding
from .waba_isolation_check import AUDIT_ACTION as ISOLATION_VIOLATION_ACTION
from .waba_isolation_check import CHECK_COMPLETED_ACTION as ISOLATION_CHECK_ACTION
from .whatsapp_authorizations import admin_whatsapp_channel, credential_refusals_by_channel
from .whatsapp_disconnection import CREDENTIAL_MAX_PENDING, CREDENTIAL_NOT_OWNED, CREDENTIAL_UNAVAILABLE
from .whatsapp_disconnection import _steps as disconnection_steps

CONTRACT_VERSION = 1
DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 100
# Cota de filas que se evalúan en memoria (el estado de atención no es SQL).
# Cierre PR 4.1: toda respuesta que la alcance lo declara (`truncated` y
# `evaluation`), y el resumen agrega una advertencia para no mostrarse sano.
MAX_EVALUATED_CHANNELS = 2000

# ── Umbrales de las señales (documentados en PROD14_PR4_1_PREPARACION_OPERATIVA.md) ──
SIGNUP_STALLED_AFTER = dt.timedelta(minutes=30)
SIGNUP_FAILURES_WINDOW = dt.timedelta(hours=24)
SIGNUP_FAILURES_MIN = 3
# Tareas programadas: trabajo vencido que la tarea ya debería haber tomado.
DISCONNECTION_RETRY_GRACE = dt.timedelta(minutes=30)     # beat cada 5 min
REJECTION_CHECK_GRACE = dt.timedelta(minutes=20)         # beat cada 2 min
SIGNUP_PURGE_GRACE = dt.timedelta(hours=2)               # beat cada hora
CREDENTIAL_EXPIRY_GRACE = dt.timedelta(hours=1)          # dentro del barrido de 5 min
ISOLATION_CHECK_WARNING_AFTER = dt.timedelta(hours=26)   # beat diario 06:40
ISOLATION_CHECK_CRITICAL_AFTER = dt.timedelta(hours=74)
# Inicio verificable del monitoreo de latidos (migración del PR 4.1).
MONITORING_START_MIGRATION = '0038_admin_notification_whatsapp_operational'
DELETION_REVIEW_DUE = dt.timedelta(days=7)
WEBHOOK_UNCONFIRMED_WINDOW = dt.timedelta(hours=24)

OPEN_SIGNUP_STATUSES = tuple(s for s in WhatsAppEmbeddedSignup.Status.values if s not in WhatsAppEmbeddedSignup.TERMINAL)
REVIEW_REJECTION_STATUSES = ('inconclusive', 'recorded')
NO_CREDENTIAL_CODES = (CREDENTIAL_UNAVAILABLE, CREDENTIAL_NOT_OWNED)
INCIDENT_RESOLUTION_ACTION = 'WHATSAPP_INCIDENT_RESOLUTION_NOTED'


def _iso(value: dt.datetime | None) -> str | None:
    return value.isoformat() if value else None


def mask_phone(display: str | None) -> str | None:
    """'+54 9 11 5555-1234' → '•••• 1234'. Solo los últimos 4 dígitos."""
    digits = ''.join(ch for ch in (display or '') if ch.isdigit())
    return f'•••• {digits[-4:]}' if len(digits) >= 4 else None


def paginate(items: list, page, page_size) -> dict:
    try:
        size = max(1, min(int(page_size or DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE))
    except (TypeError, ValueError):
        size = DEFAULT_PAGE_SIZE
    total = len(items)
    total_pages = max(1, math.ceil(total / size))
    try:
        current = max(1, min(int(page or 1), total_pages))
    except (TypeError, ValueError):
        current = 1
    start = (current - 1) * size
    return {
        'results': items[start:start + size], 'total': total, 'page': current,
        'page_size': size, 'total_pages': total_pages,
    }


def evaluation_info(evaluated: int, total: int) -> dict:
    """Cuánto se evaluó de verdad. `complete=False` ⇒ conteos, filtros en
    memoria y estados derivados son PARCIALES (no se infiere salud)."""
    return {'complete': evaluated >= total, 'evaluated': evaluated, 'total': total, 'limit': MAX_EVALUATED_CHANNELS}


def _bounded(qs) -> tuple[list, dict]:
    """Hasta `MAX_EVALUATED_CHANNELS` filas + la evaluación real (cuenta
    exacta solo cuando se alcanza la cota)."""
    items = list(qs[:MAX_EVALUATED_CHANNELS + 1])
    if len(items) <= MAX_EVALUATED_CHANNELS:
        return items, evaluation_info(len(items), len(items))
    items = items[:MAX_EVALUATED_CHANNELS]
    return items, evaluation_info(len(items), qs.count())


def _business_names(ids) -> dict[int, str]:
    ids = {i for i in ids if i is not None}
    return dict(Business.objects.filter(pk__in=ids).values_list('pk', 'name')) if ids else {}


def _business_ref(business_id, names) -> dict | None:
    if business_id is None:
        return None
    return {'id': business_id, 'name': names.get(business_id) or f'Comercio {business_id}'}


def _business_filter(search: str | None) -> Q | None:
    """Búsqueda por id numérico o nombre del comercio (nunca por teléfono)."""
    term = (search or '').strip()
    if not term:
        return None
    if term.isdigit():
        return Q(business_id=int(term))
    return Q(business__name__icontains=term[:80])


# ── Canales ──────────────────────────────────────────────────────────────────

def _es_channel_ids(channel_ids) -> set[str]:
    """Canales de Embedded Signup según la regla vigente del aislamiento
    (`channel_is_es`: evidencia `source=embedded_signup` o alta vinculada)."""
    from apps.leads.waba_isolation_sql import channel_is_es

    ids = [str(c) for c in channel_ids]
    if not ids:
        return set()
    with connection.cursor() as cursor:
        cursor.execute(
            f'SELECT c.id FROM leads_agentchannel c WHERE c.id = ANY(%s::uuid[]) '
            f'AND {channel_is_es("c.id", "c.meta_verification")}',
            [ids],
        )
        return {str(row[0]) for row in cursor.fetchall()}


def _onboarding_modes(channel_ids) -> dict[str, str]:
    rows = (
        WhatsAppEmbeddedSignup.objects.filter(channel_id__in=channel_ids, status__in=WhatsAppEmbeddedSignup.LINKED)
        .order_by('channel_id', '-created_at').values_list('channel_id', 'onboarding_mode')
    )
    modes: dict[str, str] = {}
    for channel_id, mode in rows:
        modes.setdefault(str(channel_id), mode or '')
    return modes


def _attention_by_business(business_ids) -> dict[int, bool]:
    return dict(
        ReceptionistConfig.objects.filter(business_id__in=business_ids)
        .values_list('business_id', 'automatic_attention_enabled')
    )


def _open_incidents_by_channel(channel_ids) -> dict[str, dict]:
    out: dict[str, dict] = defaultdict(lambda: {'credential_rejections': 0, 'disconnection': None})
    for channel_id, n in (
        WhatsAppCredentialRejection.objects.filter(
            channel_id__in=channel_ids, status__in=('pending', *REVIEW_REJECTION_STATUSES),
        ).values_list('channel_id').annotate(n=Count('id')).values_list('channel_id', 'n')
    ):
        out[str(channel_id)]['credential_rejections'] = n
    for channel_id, status, escalated in WhatsAppDisconnection.objects.filter(channel_id__in=channel_ids).exclude(
        status=WhatsAppDisconnection.Status.COMPLETED,
    ).values_list('channel_id', 'status', 'escalated_at'):
        out[str(channel_id)]['disconnection'] = 'escalated' if escalated else status
    return out


def global_channel_row(channel: AgentChannel, now, *, refusal, origin: str, mode: str,
                       attention_enabled: bool | None, incidents: dict, names: dict) -> dict:
    """Fila transversal de un canal. Toda la semántica de estado viene de
    `admin_whatsapp_channel`; acá solo se reorganiza separando lo REGISTRADO
    LOCALMENTE de lo VERIFICADO CONTRA META y se enmascara el número."""
    base = admin_whatsapp_channel(channel, now, refusal)
    verification = base['meta_verification']
    phone = verification.get('phone') or {}
    authorization = base['authorization'] or {}
    status = verification['status']
    return {
        'id': base['id'],
        'business': _business_ref(channel.business_id, names),
        'is_active': base['is_active'],
        'created_at': base['created_at'],
        'deactivated_at': base['deactivated_at'],
        'waba_id': base['waba_id'],
        'phone_number_id': base['phone_number_id'],
        'display_phone_masked': mask_phone(phone.get('display_phone_number')),
        'link': {
            # Clasificación de la regla de aislamiento: `embedded_signup` | `assisted`.
            'origin': origin,
            # Solo para Embedded Signup: `cloud_api` | `coexistence` | None (sin determinar).
            'onboarding_mode': (mode or None) if origin == 'embedded_signup' else None,
        },
        'local': {
            # Lo que Mi Rubro tiene registrado; misma regla con la que entrega la credencial.
            'status': base['local_status'],
            'authorization': {
                'kind': authorization.get('kind'),
                'status': authorization.get('status'),
                'expired': authorization.get('expired'),
                'expires_at': authorization.get('expires_at'),
            } if authorization else None,
            'agent_instance_enabled': base['agent_instance']['is_enabled'],
            'credential_refusals': base['credential_refusals'],
        },
        'meta': {
            # Última observación registrada contra Meta (histórica, no conectividad actual).
            'status': status,
            'observed_at': verification.get('verified_at') or verification.get('checked_at'),
            'code': verification.get('code'),
            'operation': verification.get('operation'),
            'quality_rating': phone.get('quality_rating'),
            'code_verification_status': phone.get('code_verification_status'),
        },
        'webhook': {
            # Suscripción de la app a la WABA observada en esa verificación.
            'subscription_observed': verification.get('app_subscribed_observed') if status == 'valid' else None,
            'observed_at': verification.get('verified_at') if status == 'valid' else None,
        },
        'automatic_attention': {'enabled': attention_enabled},
        'attention': base['attention'],
        'open_incidents': incidents,
    }


CHANNEL_STATUS_FILTERS = ('active', 'inactive')
CHANNEL_ORIGIN_FILTERS = ('embedded_signup', 'assisted')
CHANNEL_ATTENTION_FILTERS = ('required', 'ok')


def list_channels(*, status=None, origin=None, attention=None, search=None, page=1, page_size=DEFAULT_PAGE_SIZE) -> dict:
    now = timezone.now()
    qs = AgentChannel.objects.select_related('agent_instance', 'whatsapp_authorization')
    if status == 'active':
        qs = qs.filter(is_active=True)
    elif status == 'inactive':
        qs = qs.filter(is_active=False)
    business_q = _business_filter(search)
    if business_q is not None:
        qs = qs.filter(business_q)
    channels, evaluation = _bounded(qs.order_by('-is_active', '-created_at', 'id'))
    ids = [c.pk for c in channels]
    es_ids = _es_channel_ids(ids)
    if origin in CHANNEL_ORIGIN_FILTERS:
        channels = [c for c in channels if (str(c.pk) in es_ids) == (origin == 'embedded_signup')]
    modes = _onboarding_modes(ids)
    business_ids = {c.business_id for c in channels}
    names = _business_names(business_ids)
    attention_enabled = _attention_by_business(business_ids)
    incidents = _open_incidents_by_channel(ids)
    refusals: dict[str, dict | None] = {}
    by_business: dict[int, list] = defaultdict(list)
    for channel in channels:
        by_business[channel.business_id].append(channel)
    for business_id, group in by_business.items():
        refusals.update(credential_refusals_by_channel(business_id, group, now))
    rows = []
    for channel in channels:
        key = str(channel.pk)
        rows.append(global_channel_row(
            channel, now, refusal=refusals.get(key), origin='embedded_signup' if key in es_ids else 'assisted',
            mode=modes.get(key, ''), attention_enabled=attention_enabled.get(channel.business_id),
            incidents=incidents.get(key, {'credential_rejections': 0, 'disconnection': None}), names=names,
        ))
    if attention in CHANNEL_ATTENTION_FILTERS:
        rows = [r for r in rows if r['attention']['required'] == (attention == 'required')]
    return {
        'contract_version': CONTRACT_VERSION, 'evaluated_at': now.isoformat(),
        'truncated': not evaluation['complete'], 'evaluation': evaluation,
        'external_verification': {'performed': False, 'meta_connectivity': 'unknown'},
        **paginate(rows, page, page_size),
    }


# ── Altas de Embedded Signup ─────────────────────────────────────────────────

SIGNUP_FILTERS = ('open', 'stalled', 'failed', 'terminal', 'all')


def _signup_row(signup: WhatsAppEmbeddedSignup, now, names) -> dict:
    stalled = signup.status in OPEN_SIGNUP_STATUSES and (
        signup.updated_at <= now - SIGNUP_STALLED_AFTER or signup.expires_at <= now
    )
    return {
        'id': str(signup.pk),
        'business': _business_ref(signup.business_id, names),
        'status': signup.status,
        'stalled': stalled,
        'onboarding_mode': signup.onboarding_mode or None,
        'declared_event': signup.declared_event or None,
        'verified_waba_id': signup.verified_waba_id or None,
        'registration': signup.registration or None,
        'registration_attempts': signup.registration_attempts,
        'failed_step': signup.failed_step or None,
        'failure_code': signup.failure_code or None,
        'meta_error_code': signup.meta_error_code or None,
        'retryable': signup.retryable,
        'cancel_step': signup.cancel_step or None,
        'channel_id': str(signup.channel_id) if signup.channel_id else None,
        'created_at': _iso(signup.created_at),
        'updated_at': _iso(signup.updated_at),
        'expires_at': _iso(signup.expires_at),
        'completed_at': _iso(signup.completed_at),
    }


def list_signups(*, state='open', search=None, page=1, page_size=DEFAULT_PAGE_SIZE) -> dict:
    now = timezone.now()
    qs = WhatsAppEmbeddedSignup.objects.only(
        'id', 'business_id', 'status', 'onboarding_mode', 'declared_event', 'verified_waba_id', 'registration',
        'registration_attempts', 'failed_step', 'failure_code', 'meta_error_code', 'retryable', 'cancel_step',
        'channel_id', 'created_at', 'updated_at', 'expires_at', 'completed_at',
    )
    if state in ('open', 'stalled'):
        qs = qs.filter(status__in=OPEN_SIGNUP_STATUSES)
    elif state == 'failed':
        qs = qs.filter(status=WhatsAppEmbeddedSignup.Status.FAILED)
    elif state == 'terminal':
        qs = qs.filter(status__in=WhatsAppEmbeddedSignup.TERMINAL)
    if state == 'stalled':
        qs = qs.filter(Q(updated_at__lte=now - SIGNUP_STALLED_AFTER) | Q(expires_at__lte=now))
    business_q = _business_filter(search)
    if business_q is not None:
        qs = qs.filter(business_q)
    items, evaluation = _bounded(qs.order_by('-created_at'))
    names = _business_names(s.business_id for s in items)
    result = paginate(items, page, page_size)
    result['results'] = [_signup_row(s, now, names) for s in result['results']]
    return {
        'contract_version': CONTRACT_VERSION, 'evaluated_at': now.isoformat(),
        'truncated': not evaluation['complete'], 'evaluation': evaluation, **result,
    }


# ── Desconexiones ────────────────────────────────────────────────────────────

DISCONNECTION_FILTERS = ('open', 'escalated', 'no_credential', 'all')


def disconnection_row(item: WhatsAppDisconnection, now, names) -> dict:
    no_credential = item.last_error_code in NO_CREDENTIAL_CODES
    open_ = item.status != WhatsAppDisconnection.Status.COMPLETED
    return {
        'id': str(item.pk),
        'business': _business_ref(item.business_id, names),
        'channel_id': str(item.channel_id),
        'status': item.status,
        'webhook': item.webhook,
        'steps': disconnection_steps(item),
        'attempts': item.attempts,
        'last_error_code': item.last_error_code or None,
        'escalated_at': _iso(item.escalated_at),
        'next_retry_at': _iso(item.next_retry_at),
        'created_at': _iso(item.created_at),
        'completed_at': _iso(item.completed_at),
        'credential_discard_due': _iso(item.created_at + CREDENTIAL_MAX_PENDING) if open_ else None,
        'no_credential': no_credential,
        'operations': {
            # Previsualización: el servicio vuelve a validar todo al ejecutar.
            'retry': open_ and item.status == WhatsAppDisconnection.Status.ACTION_REQUIRED and not no_credential,
            'close': open_,
        },
    }


def list_disconnections(*, state='open', search=None, page=1, page_size=DEFAULT_PAGE_SIZE) -> dict:
    now = timezone.now()
    qs = WhatsAppDisconnection.objects.all()
    if state != 'all':
        qs = qs.exclude(status=WhatsAppDisconnection.Status.COMPLETED)
    if state == 'escalated':
        qs = qs.filter(escalated_at__isnull=False)
    elif state == 'no_credential':
        qs = qs.filter(last_error_code__in=NO_CREDENTIAL_CODES)
    business_q = _business_filter(search)
    if business_q is not None:
        qs = qs.filter(business_q)
    items, evaluation = _bounded(qs.order_by('-created_at'))
    names = _business_names(i.business_id for i in items)
    result = paginate(items, page, page_size)
    result['results'] = [disconnection_row(i, now, names) for i in result['results']]
    return {
        'contract_version': CONTRACT_VERSION, 'evaluated_at': now.isoformat(),
        'truncated': not evaluation['complete'], 'evaluation': evaluation, **result,
    }


# ── Incidentes de credencial ─────────────────────────────────────────────────

REJECTION_FILTERS = ('open', 'review', 'all')


def _resolution_notes(entity_type: str, ids, *, include_notes: bool = False) -> dict[str, dict]:
    """Última resolución registrada. La nota es texto libre del equipo: solo
    se devuelve a quien puede escribirla (superadmin); al resto, si existe."""
    rows = (
        AccessAuditLog.objects.filter(action=INCIDENT_RESOLUTION_ACTION, entity_type=entity_type, entity_id__in=ids)
        .select_related('actor').order_by('-created_at', '-id')
    )
    notes: dict[str, dict] = {}
    for row in rows:
        if row.entity_id not in notes:
            details = row.details or {}
            notes[row.entity_id] = {
                'outcome': details.get('outcome'),
                'note': details.get('note') if include_notes else None,
                'note_restricted': bool(details.get('note')) and not include_notes,
                'recorded_at': _iso(row.created_at), 'recorded_by': getattr(row.actor, 'email', None),
            }
    return notes


def list_credential_incidents(*, state='open', search=None, page=1, page_size=DEFAULT_PAGE_SIZE,
                              include_notes: bool = False) -> dict:
    now = timezone.now()
    qs = WhatsAppCredentialRejection.objects.all()
    if state == 'open':
        qs = qs.filter(status__in=('pending', *REVIEW_REJECTION_STATUSES))
    elif state == 'review':
        qs = qs.filter(status__in=REVIEW_REJECTION_STATUSES)
    business_q = _business_filter(search)
    if business_q is not None:
        qs = qs.filter(business_q)
    items, evaluation = _bounded(qs.order_by('-created_at'))
    names = _business_names(i.business_id for i in items)
    result = paginate(items, page, page_size)
    notes = _resolution_notes(
        'whatsapp_credential_rejection', [str(i.pk) for i in result['results']], include_notes=include_notes,
    )
    result['results'] = [{
        'id': str(i.pk),
        'business': _business_ref(i.business_id, names),
        'channel_id': str(i.channel_id),
        'category': i.category,
        'meta_code': i.meta_code,
        'meta_subcode': i.meta_subcode,
        'status': i.status,
        'reports_count': i.reports_count,
        'attempts': i.attempts,
        'last_error_code': i.last_error_code or None,
        'next_check_at': _iso(i.next_check_at),
        'created_at': _iso(i.created_at),
        'resolved_at': _iso(i.resolved_at),
        'needs_team_review': i.status in REVIEW_REJECTION_STATUSES,
        'resolution': notes.get(str(i.pk)),
    } for i in result['results']]
    return {
        'contract_version': CONTRACT_VERSION, 'evaluated_at': now.isoformat(),
        'truncated': not evaluation['complete'], 'evaluation': evaluation, **result,
    }


# ── Aislamiento ──────────────────────────────────────────────────────────────

def _isolation_checks(trigger: str | None = None):
    """Latidos del chequeo. `scheduled`: los de la tarea periódica (sistema,
    sin actor); `manual`: pedidos desde Platform Admin. Una corrida manual
    NUNCA cuenta como latido de la tarea programada."""
    qs = AccessAuditLog.objects.filter(action=ISOLATION_CHECK_ACTION)
    if trigger == 'scheduled':
        qs = qs.filter(actor__isnull=True, actor_type=AccessAuditLog.ActorType.SYSTEM, details__trigger='scheduled')
    elif trigger == 'manual':
        qs = qs.filter(details__trigger='manual')
    return qs


def monitoring_start():
    """Referencia verificable de inicio del monitoreo de latidos: cuándo se
    aplicó en ESTA base la migración del PR 4.1 (`django_migrations.applied`).
    Sin latido programado nunca registrado, la ausencia se mide desde acá y
    escala igual que un latido viejo. None ⇒ no verificable (se avisa)."""
    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT applied FROM django_migrations WHERE app = %s AND name = %s',
            ['accounts', MONITORING_START_MIGRATION],
        )
        row = cursor.fetchone()
    return row[0] if row else None


def _check_row(row) -> dict | None:
    if row is None:
        return None
    details = row.details or {}
    return {
        'ran_at': _iso(row.created_at), 'violations': details.get('violations'),
        'trigger': details.get('trigger'), 'requested_by': getattr(row.actor, 'email', None),
    }


def isolation_check_heartbeats() -> dict:
    """Último latido programado y último manual, por separado, y la referencia
    de inicio cuando nunca hubo uno programado."""
    scheduled = _isolation_checks('scheduled').select_related('actor').order_by('-created_at', '-id').first()
    manual = _isolation_checks('manual').select_related('actor').order_by('-created_at', '-id').first()
    start = monitoring_start() if scheduled is None else None
    return {
        'scheduled': _check_row(scheduled), 'manual': _check_row(manual),
        'monitoring_started_at': _iso(start), 'reference': 'last_scheduled' if scheduled else (
            'monitoring_start' if start else 'unverifiable'),
    }


def last_isolation_check() -> dict | None:
    row = (
        AccessAuditLog.objects.filter(action=ISOLATION_CHECK_ACTION).select_related('actor')
        .order_by('-created_at', '-id').first()
    )
    if row is None:
        return None
    details = row.details or {}
    return {
        'ran_at': _iso(row.created_at), 'violations': details.get('violations'),
        'trigger': details.get('trigger'), 'requested_by': getattr(row.actor, 'email', None),
    }


def isolation_status(*, include_notes: bool = False) -> dict:
    now = timezone.now()
    violations = waba_isolation_violations()
    names = _business_names(
        [v['business_id'] for v in violations] + [v['other_business_id'] for v in violations],
    )
    history = list(
        AccessAuditLog.objects.filter(action=ISOLATION_VIOLATION_ACTION).order_by('-created_at', '-id')
        .values('id', 'created_at', 'details')[:10]
    )
    notes = _resolution_notes('waba_isolation_violation', [str(h['id']) for h in history], include_notes=include_notes)
    return {
        'contract_version': CONTRACT_VERSION,
        'evaluated_at': now.isoformat(),
        'rule_version': _rule_version(),
        'violations': [{
            'reason': v['reason'], 'channel_id': v['channel_id'], 'other_channel_id': v['other_channel_id'],
            'signup_id': v['signup_id'], 'business': _business_ref(v['business_id'], names),
            'other_business': _business_ref(v['other_business_id'], names),
        } for v in violations],
        'last_check': last_isolation_check(),
        'heartbeats': isolation_check_heartbeats(),
        'recent_detections': [{
            'audit_id': h['id'], 'detected_at': _iso(h['created_at']),
            'violations': (h['details'] or {}).get('violations'),
            'resolution': notes.get(str(h['id'])),
        } for h in history],
    }


def _rule_version() -> int:
    from apps.leads.waba_isolation_sql import RULE_VERSION

    return RULE_VERSION


# ── Solicitudes de eliminación (solo seguimiento) ───────────────────────────

DELETION_FILTERS = ('open', 'all')


def mask_code(code: str) -> str:
    """Código público de seguimiento enmascarado (últimos 4): quien lo tiene
    completo puede consultar el estado público de la solicitud."""
    return f'••••{(code or "")[-4:]}'


def list_deletion_requests(*, state='open', page=1, page_size=DEFAULT_PAGE_SIZE, full_codes: bool = False) -> dict:
    """Solo lectura. PR 4.2: la eliminación se gestiona como `PrivacyRequest`
    (tipo B) vinculada; `deleted` solo lo marca la verificación de sus hijas."""
    now = timezone.now()
    qs = MetaDataDeletionRequest.objects.select_related('reviewed_by')
    if state == 'open':
        qs = qs.exclude(status__in=MetaDataDeletionRequest.FINAL)
    items, evaluation = _bounded(qs.order_by('created_at'))
    result = paginate(items, page, page_size)
    result['results'] = [{
        'id': str(i.pk),
        'confirmation_code': i.confirmation_code if full_codes else mask_code(i.confirmation_code),
        'confirmation_code_masked': not full_codes,
        'privacy_request_id': str(i.privacy_request.pk) if hasattr(i, 'privacy_request') else None,
        'status': i.status,
        'identification': i.identification,
        'requests_count': i.requests_count,
        'received_at': _iso(i.created_at),
        'days_open': (now - i.created_at).days if i.status not in MetaDataDeletionRequest.FINAL else None,
        'overdue': i.status not in MetaDataDeletionRequest.FINAL and i.created_at <= now - DELETION_REVIEW_DUE,
        'reviewed_at': _iso(i.reviewed_at),
        'reviewed_by': getattr(i.reviewed_by, 'email', None),
    } for i in result['results']]
    return {
        'contract_version': CONTRACT_VERSION, 'evaluated_at': now.isoformat(),
        'effective_deletion_available': _deletion_execution_enabled(),
        'truncated': not evaluation['complete'], 'evaluation': evaluation, **result,
    }


# ── Auditoría ────────────────────────────────────────────────────────────────

# Claves de `details` que se muestran: escalares, sin teléfonos, ids de Meta,
# tokens, listas de pares ni payloads. Todo lo demás se omite.
AUDIT_SAFE_DETAIL_KEYS = frozenset({
    'source', 'reason', 'status', 'webhook', 'code', 'outcome', 'attempts', 'local_effect', 'violations',
    'trigger', 'note', 'category', 'meta_code', 'failed_step', 'failure_code', 'automatic_attention',
    'onboarding_mode', 'operation', 'changed', 'scope', 'violation_audit_id', 'previous_status',
    # PR 4.2 (solicitudes de privacidad): tipos, conteos y códigos, sin teléfonos.
    'kind', 'received_via', 'requester_type', 'method', 'authority', 'total_records', 'impediments', 'agent',
    'children_completed',
})
AUDIT_NOTE_MAX = 280


# Texto libre del equipo: solo para superadmin (quien puede escribirlo).
AUDIT_FREE_TEXT_KEYS = frozenset({'note'})


def _safe_details(details, *, include_notes: bool = False) -> dict:
    out = {}
    for key, value in (details or {}).items():
        if key not in AUDIT_SAFE_DETAIL_KEYS:
            continue
        if key in AUDIT_FREE_TEXT_KEYS and not include_notes:
            if value:
                out['note_restricted'] = True
            continue
        if isinstance(value, bool) or isinstance(value, int) or value is None:
            out[key] = value
        elif isinstance(value, str):
            out[key] = value[:AUDIT_NOTE_MAX]
    return out


def list_audit(*, action=None, search=None, entity_type=None, entity_id=None, page=1, page_size=DEFAULT_PAGE_SIZE,
               include_notes: bool = False) -> dict:
    now = timezone.now()
    qs = AccessAuditLog.objects.filter(action__startswith='WHATSAPP_').select_related('actor')
    if action:
        qs = qs.filter(action=action[:40])
    if entity_type:
        qs = qs.filter(entity_type=entity_type[:64])
    if entity_id:
        qs = qs.filter(entity_id=entity_id[:64])
    business_q = _business_filter(search)
    if business_q is not None:
        qs = qs.filter(business_q)
    total = qs.count()
    try:
        size = max(1, min(int(page_size or DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE))
    except (TypeError, ValueError):
        size = DEFAULT_PAGE_SIZE
    total_pages = max(1, math.ceil(total / size))
    try:
        current = max(1, min(int(page or 1), total_pages))
    except (TypeError, ValueError):
        current = 1
    rows = list(qs.order_by('-created_at', '-id')[(current - 1) * size:current * size])
    names = _business_names(r.business_id for r in rows)
    return {
        'contract_version': CONTRACT_VERSION, 'evaluated_at': now.isoformat(),
        'results': [{
            'id': r.pk,
            'action': r.action,
            'actor': getattr(r.actor, 'email', None) if r.actor_id else None,
            'actor_type': r.actor_type,
            'business': _business_ref(r.business_id, names),
            'entity_type': r.entity_type,
            'entity_id': r.entity_id,
            'created_at': _iso(r.created_at),
            'details': _safe_details(r.details, include_notes=include_notes),
        } for r in rows],
        'total': total, 'page': current, 'page_size': size, 'total_pages': total_pages,
        'actions': audit_action_options(),
    }


def audit_action_options() -> list[str]:
    return sorted(
        AccessAuditLog.objects.filter(action__startswith='WHATSAPP_').values_list('action', flat=True).distinct()
    )


# ── Señales de monitoreo ─────────────────────────────────────────────────────

def _ids(values) -> str:
    """Ids numéricos de comercio para el mensaje (máx. 10, sin nombres)."""
    unique = sorted({int(v) for v in values if v is not None})
    text = ','.join(str(v) for v in unique[:10])
    return text + (',…' if len(unique) > 10 else '')


def whatsapp_operational_findings(now: dt.datetime | None = None, *, violations: list | None = None) -> list[Finding]:
    """Señales PROD-14 (solo lectura). Claves estables para deduplicar; mensajes
    con códigos, conteos e ids numéricos de comercio: nunca teléfonos, ids de
    Meta, tokens ni contenido (cumplen el filtro de `receptionist_ops_alert`).

    No repite lo que ya emite `receptionist_monitoring` (credencial revocada,
    inválida o vencida en un canal activo, negativa de Meta vigente): eso sale
    como `channel.<motivo>.b<id>`.
    """
    now = now or timezone.now()
    findings: list[Finding] = []

    # 1. Aislamiento entre comercios (crítico).
    violations = waba_isolation_violations() if violations is None else violations
    if violations:
        businesses = [v['business_id'] for v in violations] + [v['other_business_id'] for v in violations]
        findings.append(Finding(
            CRITICAL, 'whatsapp.isolation_violation',
            f'aislamiento WhatsApp: {len(violations)} violación(es) entre comercios ({_ids(businesses)}); '
            'runbook PR 4.1 › aislamiento',
        ))

    # 2. Chequeo PROGRAMADO de aislamiento ausente. Las corridas manuales no
    #    cuentan (no ocultan una tarea periódica caída). Sin ningún latido
    #    programado, la antigüedad se mide desde el inicio verificable del
    #    monitoreo y escala igual; sin referencia verificable, advertencia.
    last = _isolation_checks('scheduled').order_by('-created_at').values_list('created_at', flat=True).first()
    reference = last if last is not None else monitoring_start()
    if reference is None:
        findings.append(Finding(
            WARNING, 'task.check_whatsapp_waba_isolation.missing',
            'chequeo diario de aislamiento WhatsApp nunca registrado y sin referencia de inicio verificable',
        ))
    elif reference <= now - ISOLATION_CHECK_WARNING_AFTER:
        critical = reference <= now - ISOLATION_CHECK_CRITICAL_AFTER
        hours = int((now - reference).total_seconds() // 3600)
        age = (f'última corrida programada hace {hours} h' if last is not None
               else f'nunca registrado; monitoreo iniciado hace {hours} h')
        findings.append(Finding(
            CRITICAL if critical else WARNING, 'task.check_whatsapp_waba_isolation.missing',
            f'chequeo diario de aislamiento WhatsApp sin ejecutar ({age})',
        ))

    # 3. Credenciales rechazadas por Meta que quedaron para el equipo.
    review = list(
        WhatsAppCredentialRejection.objects.filter(status__in=REVIEW_REJECTION_STATUSES)
        .values_list('pk', 'business_id')
    )
    noted = set(
        AccessAuditLog.objects.filter(
            action=INCIDENT_RESOLUTION_ACTION, entity_type='whatsapp_credential_rejection',
            entity_id__in=[str(pk) for pk, _ in review],
        ).values_list('entity_id', flat=True)
    ) if review else set()
    pending_review = [(pk, b) for pk, b in review if str(pk) not in noted]
    for business_id, count in sorted(Counter(b for _, b in pending_review).items()):
        findings.append(Finding(
            WARNING, f'whatsapp.credential_review.b{business_id}',
            f'comercio {business_id}: {count} rechazo(s) de credencial de Meta sin confirmar, para revisión del equipo',
        ))

    # 4. Webhook: suscripción no confirmada o no observada en canales activos.
    unconfirmed = list(
        AccessAuditLog.objects.filter(
            action='WHATSAPP_WEBHOOK_SUBSCRIBE_UNCONFIRMED', created_at__gte=now - WEBHOOK_UNCONFIRMED_WINDOW,
        ).values_list('business_id', flat=True)
    )
    if unconfirmed:
        findings.append(Finding(
            WARNING, 'whatsapp.webhook_subscribe_unconfirmed',
            f'suscripción de webhook sin confirmar en 24 h: {len(unconfirmed)} intento(s) (comercios {_ids(unconfirmed)})',
        ))
    not_subscribed = [
        c.business_id for c in AgentChannel.objects.filter(is_active=True, meta_verification__isnull=False)
        .only('business_id', 'meta_verification')
        if isinstance(c.meta_verification, dict) and c.meta_verification.get('result', 'verified') == 'verified'
        and c.meta_verification.get('app_subscribed') is False
    ]
    if not_subscribed:
        findings.append(Finding(
            WARNING, 'whatsapp.webhook_not_subscribed',
            f'{len(not_subscribed)} canal(es) activos sin la app suscripta a la WABA en la última verificación '
            f'(comercios {_ids(not_subscribed)})',
        ))

    # 5. Altas que no progresan y fallas repetidas.
    stalled = list(
        WhatsAppEmbeddedSignup.objects.filter(status__in=OPEN_SIGNUP_STATUSES, updated_at__lte=now - SIGNUP_STALLED_AFTER)
        .values_list('business_id', flat=True)
    )
    if stalled:
        findings.append(Finding(
            WARNING, 'whatsapp.signup_stalled',
            f'{len(stalled)} alta(s) de Embedded Signup sin progreso hace más de '
            f'{int(SIGNUP_STALLED_AFTER.total_seconds() // 60)} min (comercios {_ids(stalled)})',
        ))
    failed = list(
        WhatsAppEmbeddedSignup.objects.filter(
            status=WhatsAppEmbeddedSignup.Status.FAILED, updated_at__gte=now - SIGNUP_FAILURES_WINDOW,
        ).values_list('business_id', flat=True)
    )
    if len(failed) >= SIGNUP_FAILURES_MIN:
        findings.append(Finding(
            WARNING, 'whatsapp.signup_failures',
            f'{len(failed)} alta(s) de Embedded Signup fallidas en 24 h (comercios {_ids(failed)})',
        ))

    # 6. Desconexiones escaladas (con y sin credencial propia).
    escalated = list(
        WhatsAppDisconnection.objects.exclude(status=WhatsAppDisconnection.Status.COMPLETED)
        .filter(escalated_at__isnull=False).values_list('business_id', 'last_error_code')
    )
    no_cred = [b for b, code in escalated if code in NO_CREDENTIAL_CODES]
    with_cred = [b for b, code in escalated if code not in NO_CREDENTIAL_CODES]
    if with_cred:
        findings.append(Finding(
            WARNING, 'whatsapp.disconnection_escalated',
            f'{len(with_cred)} desconexión(es) escalada(s) con limpieza remota pendiente (comercios {_ids(with_cred)})',
        ))
    if no_cred:
        findings.append(Finding(
            WARNING, 'whatsapp.disconnection_escalated_no_credential',
            f'{len(no_cred)} desconexión(es) escalada(s) sin credencial propia: cerrar como no confirmada '
            f'(comercios {_ids(no_cred)})',
        ))

    # 7. Tareas programadas que no toman su trabajo vencido.
    overdue_disconnections = WhatsAppDisconnection.objects.filter(
        Q(status=WhatsAppDisconnection.Status.ACTION_REQUIRED, next_retry_at__lte=now - DISCONNECTION_RETRY_GRACE)
        | Q(status=WhatsAppDisconnection.Status.IN_PROGRESS, lease_until__lte=now - DISCONNECTION_RETRY_GRACE),
    ).count()
    if overdue_disconnections:
        findings.append(Finding(
            WARNING, 'task.retry_whatsapp_disconnections.overdue',
            f'tarea de desconexiones WhatsApp atrasada: {overdue_disconnections} reintento(s) vencidos hace más de '
            f'{int(DISCONNECTION_RETRY_GRACE.total_seconds() // 60)} min',
        ))
    retained = WhatsAppDisconnection.objects.exclude(status=WhatsAppDisconnection.Status.COMPLETED).filter(
        created_at__lte=now - CREDENTIAL_MAX_PENDING - CREDENTIAL_EXPIRY_GRACE,
    ).count()
    if retained:
        findings.append(Finding(
            CRITICAL, 'task.expire_whatsapp_pending_credentials.overdue',
            f'{retained} credencial(es) de desconexiones conservadas más allá del tope técnico de '
            f'{CREDENTIAL_MAX_PENDING.days} días',
        ))
    overdue_rejections = WhatsAppCredentialRejection.objects.filter(
        status='pending', next_check_at__lte=now - REJECTION_CHECK_GRACE,
    ).count()
    if overdue_rejections:
        findings.append(Finding(
            WARNING, 'task.retry_whatsapp_credential_rejections.overdue',
            f'tarea de confirmación de rechazos de credencial atrasada: {overdue_rejections} vencida(s)',
        ))
    unpurged = WhatsAppEmbeddedSignup.objects.filter(
        status__in=OPEN_SIGNUP_STATUSES, expires_at__lte=now - SIGNUP_PURGE_GRACE,
    ).count()
    if unpurged:
        findings.append(Finding(
            WARNING, 'task.purge_whatsapp_signup_secrets.overdue',
            f'tarea de limpieza de altas vencidas atrasada: {unpurged} alta(s) abiertas pasado su vencimiento',
        ))

    # 8. Solicitudes de eliminación sin revisar (seguimiento; la eliminación es PR 4.2).
    deletion_due = MetaDataDeletionRequest.objects.exclude(status__in=MetaDataDeletionRequest.FINAL).filter(
        created_at__lte=now - DELETION_REVIEW_DUE,
    ).count()
    if deletion_due:
        findings.append(Finding(
            WARNING, 'whatsapp.deletion_review_overdue',
            f'{deletion_due} solicitud(es) de eliminación de datos de Meta sin revisión hace más de '
            f'{DELETION_REVIEW_DUE.days} días',
        ))

    # 9. PR 4.2: solicitudes de privacidad con ejecución parcial (eliminación
    #    a medias: nunca debe quedar olvidada).
    from apps.leads.models import PrivacyRequest

    partial = PrivacyRequest.objects.filter(status=PrivacyRequest.Status.PARTIALLY_COMPLETED).count()
    if partial:
        findings.append(Finding(
            WARNING, 'whatsapp.privacy_partial_execution',
            f'{partial} solicitud(es) de privacidad con eliminación parcial pendiente de reintento',
        ))

    order = {CRITICAL: 0, WARNING: 1}
    return sorted(findings, key=lambda f: (order.get(f.severity, 9), f.key))


# ── Resumen ──────────────────────────────────────────────────────────────────

def overview() -> dict:
    now = timezone.now()
    active = AgentChannel.objects.filter(is_active=True)
    active_total = active.count()
    active_ids = list(active.order_by('-created_at', 'id').values_list('pk', flat=True)[:MAX_EVALUATED_CHANNELS])
    evaluation = evaluation_info(len(active_ids), active_total)
    es_active = len(_es_channel_ids(active_ids))
    violations = waba_isolation_violations()
    findings = whatsapp_operational_findings(now, violations=violations)
    if not evaluation['complete']:
        # Evaluación parcial: nunca un resumen "sin hallazgos" engañoso.
        findings.append(Finding(
            WARNING, 'whatsapp.evaluation_partial',
            f'resumen parcial: se evaluaron {evaluation["evaluated"]} de {evaluation["total"]} canales activos '
            '(origen Embedded Signup/asistido sin determinar para el resto)',
        ))
    return {
        'contract_version': CONTRACT_VERSION,
        'evaluated_at': now.isoformat(),
        'kpis': {
            'active_channels': active_total,
            # Solo sobre los evaluados; con evaluación parcial, el resto no se clasifica.
            'active_embedded_signup': es_active,
            'active_assisted': len(active_ids) - es_active,
            'active_unclassified': active_total - len(active_ids),
            'businesses_with_channel': active.values('business_id').distinct().count(),
            'signups_open': WhatsAppEmbeddedSignup.objects.filter(status__in=OPEN_SIGNUP_STATUSES).count(),
            'signups_failed_24h': WhatsAppEmbeddedSignup.objects.filter(
                status=WhatsAppEmbeddedSignup.Status.FAILED, updated_at__gte=now - SIGNUP_FAILURES_WINDOW,
            ).count(),
            'disconnections_open': WhatsAppDisconnection.objects.exclude(
                status=WhatsAppDisconnection.Status.COMPLETED,
            ).count(),
            'disconnections_escalated': WhatsAppDisconnection.objects.exclude(
                status=WhatsAppDisconnection.Status.COMPLETED,
            ).filter(escalated_at__isnull=False).count(),
            'credential_incidents_open': WhatsAppCredentialRejection.objects.filter(
                status__in=('pending', *REVIEW_REJECTION_STATUSES),
            ).count(),
            'isolation_violations': len(violations),
            'deletion_requests_open': MetaDataDeletionRequest.objects.exclude(
                status__in=MetaDataDeletionRequest.FINAL,
            ).count(),
        },
        'findings': [f.as_dict() for f in findings],
        'last_isolation_check': last_isolation_check(),
        'isolation_heartbeats': isolation_check_heartbeats(),
        'evaluation': evaluation,
        'alerts_enabled': _alerts_enabled(),
        'external_verification': {
            'performed': False, 'meta_connectivity': 'unknown',
            'detail': 'Estado registrado en Mi Rubro; esta vista no consulta a Meta ni al agente.',
        },
    }


def _deletion_execution_enabled() -> bool:
    from django.conf import settings

    return bool(getattr(settings, 'WHATSAPP_PRIVACY_DELETION_EXECUTION_ENABLED', False))


def _alerts_enabled() -> bool:
    from django.conf import settings

    return bool(getattr(settings, 'WHATSAPP_OPS_ALERTS_ENABLED', False))
