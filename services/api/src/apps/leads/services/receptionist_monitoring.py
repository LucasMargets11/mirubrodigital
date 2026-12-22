"""PROD-13F — Estado funcional del recepcionista para el monitor del host.

Solo lectura y sin fuentes nuevas: cada hallazgo sale de una regla que ya
usa Platform Admin, evaluada para todos los comercios con Recepcionista:

- conexiones WhatsApp → `admin_whatsapp_connections` (PROD-08E1/12D: la
  misma `attention {required, reasons}` de «Requiere intervención»);
- cuota y fuente IA → `summary_at` (PROD-02E3A, lo que ve el panel);
- atención automática → `ReceptionistConfig.automatic_attention_enabled` y
  su última auditoría `RECEPTIONIST_CONFIG_UPDATED` (PROD-09C1/09D1);
- fallas del proveedor IA → `AgentAIExecution` (PROD-02E4A).

Sin escrituras, locks, descifrado ni llamadas a Meta/OpenAI. Cada hallazgo
lleva solo códigos, conteos y el id numérico del comercio (el panel lo
abre): nunca nombres, teléfonos, ids de Meta, tokens ni mensajes.

Gravedad:
  critical    incidente técnico: el comercio (o todos) deja de ser atendido
  warning     advertencia operativa: degradado o a punto de fallar
  commercial  estado comercial/administrativo intencional (no es incidente)
"""
from __future__ import annotations

import datetime as dt
import re
from collections import Counter
from dataclasses import dataclass

from django.db.models import Count
from django.utils import timezone

from apps.accounts.models import AccessAuditLog
from apps.business.models import Business
from apps.leads.models import AgentAIExecution, AgentChannel, ReceptionistConfig

CRITICAL, WARNING, COMMERCIAL = 'critical', 'warning', 'commercial'
SEVERITIES = (CRITICAL, WARNING, COMMERCIAL)

# Motivos de `channel_attention` (whatsapp_authorizations) → gravedad.
# Lo que impide entregar la credencial o una negativa vigente de Meta es
# crítico; lo que todavía funciona pero vence, o fue una acción de admin, no.
CHANNEL_REASON_SEVERITY = {
    'whatsapp_authorization_missing': CRITICAL,
    'whatsapp_authorization_owner_mismatch': CRITICAL,
    'whatsapp_authorization_revoked': CRITICAL,
    'whatsapp_authorization_invalid': CRITICAL,
    'whatsapp_authorization_expired': CRITICAL,
    'whatsapp_waba_missing': CRITICAL,
    'meta_verification_rejected': CRITICAL,
    'agent_requests_refused': CRITICAL,
    'authorization_expiring_soon': WARNING,
    'agent_instance_disabled': WARNING,
}

# Estados de `summary_at` con la atención habilitada. Comerciales: el negocio
# no tiene (o agotó) lo contratado. Técnicos: configuración de plataforma.
USAGE_COMMERCIAL = {'exhausted', 'suspended', 'not_contracted', 'policy_not_configured'}
USAGE_TECHNICAL = {'unavailable': CRITICAL, 'ambiguous': WARNING}

# Fallas del proveedor IA en la ventana (todas las instancias: la clave de
# OpenAI es una sola). `insufficient_quota` llega como `rate_limited` en la
# telemetría; el monitor del host lo distingue en el log del bot.
AI_WINDOW = dt.timedelta(minutes=30)
AI_FAILURE_RULES = (
    # (códigos, mínimo en la ventana, gravedad, clave)
    (('authentication',), 1, CRITICAL, 'ai.authentication'),
    (('rate_limited',), 3, WARNING, 'ai.rate_limited'),
    (('provider_unavailable', 'timeout', 'network'), 5, WARNING, 'ai.provider_errors'),
)

_CODE_RE = re.compile(r'^[a-z0-9_]{1,64}$')


@dataclass(frozen=True)
class Finding:
    severity: str
    key: str
    message: str

    def tsv(self) -> str:
        return f'{self.severity}\t{self.key}\t{self.message}'

    def as_dict(self) -> dict:
        return {'severity': self.severity, 'key': self.key, 'message': self.message}


def _code(value) -> str:
    """Solo códigos de la allowlist de formato; cualquier otra cosa, `other`."""
    return value if isinstance(value, str) and _CODE_RE.fullmatch(value) else 'other'


def reception_business_ids() -> list[int]:
    """Comercios a supervisar: Recepcionista no cancelada o canal WhatsApp activo.

    El canal activo cuenta aunque la suscripción se haya cancelado: sigue
    recibiendo mensajes y su credencial sigue importando.
    """
    from apps.billing.models import SubscriptionV2

    subscribed = (
        SubscriptionV2.objects.filter(service_type='reception', business__parent__isnull=True)
        .exclude(status=SubscriptionV2.Status.CANCELED).values_list('business_id', flat=True)
    )
    with_channel = AgentChannel.objects.filter(is_active=True).values_list('business_id', flat=True)
    return sorted(set(subscribed) | set(with_channel))


def _last_attention_change(business_id: int) -> str | None:
    row = (
        AccessAuditLog.objects.filter(
            action='RECEPTIONIST_CONFIG_UPDATED', business_id=business_id,
            details__has_key='automatic_attention',
        ).order_by('-created_at', '-id').values_list('details', flat=True).first()
    )
    return (row or {}).get('automatic_attention')


def _channel_findings(business: Business) -> tuple[list[Finding], int]:
    from apps.leads.services.whatsapp_authorizations import admin_whatsapp_connections

    connections = admin_whatsapp_connections(business)
    active = [channel for channel in connections['channels'] if channel['is_active']]
    reasons = Counter(
        _code(reason) for channel in active for reason in channel['attention']['reasons']
    )
    findings = [
        Finding(
            CHANNEL_REASON_SEVERITY.get(reason, WARNING),
            f'channel.{reason}.b{business.pk}',
            f'comercio {business.pk}: {count} canal(es) WhatsApp con {reason} (Platform Admin › conexiones)',
        )
        for reason, count in sorted(reasons.items())
    ]
    return findings, len(active)


def _attention_findings(business: Business, active_channels: int, now: dt.datetime) -> list[Finding]:
    from apps.billing.services.ai_usage_summary import summary_at

    b = business.pk
    config = ReceptionistConfig.objects.filter(business=business).only(
        'status', 'automatic_attention_enabled',
    ).first()
    if config is None or not config.automatic_attention_enabled:
        if not active_channels:
            return []  # sin canal: todavía no está en servicio (onboarding)
        change = _last_attention_change(b)
        if change == 'paused_by_draft':
            # Efecto colateral de una edición (config → borrador), no una pausa decidida
            return [Finding(
                WARNING, f'attention.paused_by_draft.b{b}',
                f'comercio {b}: atención automática pausada al pasar la configuración a borrador',
            )]
        reason = _code(change) if change else 'not_enabled'
        return [Finding(
            COMMERCIAL, f'attention.disabled.b{b}',
            f'comercio {b}: atención automática deshabilitada ({reason})',
        )]

    findings = []
    if not active_channels:
        findings.append(Finding(
            WARNING, f'attention.no_active_channel.b{b}',
            f'comercio {b}: atención automática habilitada sin canal WhatsApp activo',
        ))
    status = _code(summary_at(business, now).get('status'))
    if status in USAGE_COMMERCIAL:
        findings.append(Finding(
            COMMERCIAL, f'usage.{status}.b{b}',
            f'comercio {b}: atención habilitada pero sin consumo IA disponible ({status})',
        ))
    elif status in USAGE_TECHNICAL:
        findings.append(Finding(
            USAGE_TECHNICAL[status], f'usage.{status}.b{b}',
            f'comercio {b}: consumo IA no evaluable ({status}); las interacciones se rechazan',
        ))
    return findings


def _ai_failure_findings(now: dt.datetime) -> list[Finding]:
    counts = dict(
        AgentAIExecution.objects.filter(
            executed_at__gte=now - AI_WINDOW, status=AgentAIExecution.Status.FAILED,
        ).values_list('error_code').annotate(n=Count('id')).values_list('error_code', 'n')
    )
    minutes = int(AI_WINDOW.total_seconds() // 60)
    findings = []
    for codes, minimum, severity, key in AI_FAILURE_RULES:
        total = sum(counts.get(code, 0) for code in codes)
        if total >= minimum:
            findings.append(Finding(
                severity, key, f'proveedor IA: {total} falla(s) {"/".join(codes)} en {minutes} min (todas las instancias)',
            ))
    return findings


def evaluate_receptionist_health(now: dt.datetime | None = None) -> list[Finding]:
    """Hallazgos actuales, ordenados por gravedad y clave. Solo lectura."""
    now = now or timezone.now()
    findings: list[Finding] = []
    for business in Business.objects.filter(pk__in=reception_business_ids()).order_by('pk'):
        channel_findings, active_channels = _channel_findings(business)
        findings += channel_findings
        findings += _attention_findings(business, active_channels, now)
    # `unavailable` es de plataforma (p. ej. AI_USAGE_METERING_ENABLED=false):
    # un solo hallazgo global en vez de uno por comercio
    unavailable = [f for f in findings if f.key.startswith('usage.unavailable.b')]
    if unavailable:
        findings = [f for f in findings if f not in unavailable]
        ids = ','.join(f.key.rsplit('.b', 1)[1] for f in unavailable)
        findings.append(Finding(
            CRITICAL, 'usage.unavailable',
            f'consumo IA no evaluable en {len(unavailable)} comercio(s) con atención habilitada ({ids}); '
            'las interacciones se rechazan',
        ))
    findings += _ai_failure_findings(now)
    # PROD-14 PR 4.1: señales operativas de WhatsApp (aislamiento, credenciales
    # para revisión, webhooks, altas, desconexiones, tareas). Detrás de
    # WHATSAPP_OPS_ALERTS_ENABLED (apagada por defecto).
    from django.conf import settings

    if getattr(settings, 'WHATSAPP_OPS_ALERTS_ENABLED', False):
        from apps.leads.services.whatsapp_operations import whatsapp_operational_findings

        findings += whatsapp_operational_findings(now)
    order = {severity: i for i, severity in enumerate(SEVERITIES)}
    return sorted(findings, key=lambda f: (order[f.severity], f.key))
