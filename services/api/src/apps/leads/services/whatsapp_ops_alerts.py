"""PROD-14 PR 4.1 — notificaciones del panel para las señales operativas de WhatsApp.

Reutiliza el Centro de notificaciones de Platform Admin (`AdminNotification`,
PR-ADMIN-10C): sin canales nuevos ni servicios externos. El email lo sigue
enviando el monitor del host (PROD-13F) con su propia deduplicación, a partir
de los mismos hallazgos (`receptionist_monitor`).

Deduplicación (por clave estable del hallazgo, `related_object_id`):
- una sola notificación abierta (no leída o leída) por clave: mientras la
  condición siga, no se crea otra ni se repite;
- si una advertencia pasa a crítica, se crea una crítica nueva y la advertencia
  se cierra (escalamiento);
- si la condición desaparece, la abierta se cierra sola (`auto_resolved`);
- si una ADVERTENCIA vuelve dentro de `REOPEN_COOLDOWN` después de un cierre
  (automático o manual), no se vuelve a notificar (evita el aleteo); pasado ese
  tiempo, sí;
- un hallazgo CRÍTICO (p. ej. una violación de aislamiento que reaparece tras
  resolverse) NUNCA queda suprimido por el cooldown: se notifica en la primera
  corrida en que vuelve a estar presente (cierre del PR 4.1);
- mientras sigue abierta, si el texto del hallazgo cambia (otros comercios u
  otro conteo) se actualiza el mensaje: no se oculta información nueva.

Bandera `WHATSAPP_OPS_ALERTS_ENABLED` (apagada por defecto): sin ella la tarea
no escribe nada. El texto es el mensaje del hallazgo: códigos, conteos e ids
numéricos de comercio; nunca teléfonos, tokens ni contenido de mensajes.
"""
from __future__ import annotations

import datetime as dt
import logging
import re

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from apps.accounts.admin_notification import AdminNotification
from apps.accounts.admin_notification_service import create_admin_notification
from apps.business.models import Business

from .receptionist_monitoring import CRITICAL, Finding
from .whatsapp_operations import whatsapp_operational_findings

logger = logging.getLogger('apps.leads.whatsapp_ops_alerts')

NOTIF_TYPE = 'whatsapp_operational'
RELATED_TYPE = 'whatsapp_ops_alert'
TARGET_ROLE = 'operations'  # superadmin ve todas; operations, las de su rol
REOPEN_COOLDOWN = dt.timedelta(hours=1)
_LOCK_KEY = 0x57414F50  # 'WAOP'
_BUSINESS_KEY_RE = re.compile(r'\.b(\d+)$')
OPEN = (AdminNotification.Status.UNREAD, AdminNotification.Status.READ)

TITLES = {
    CRITICAL: 'Incidente crítico de WhatsApp',
    'warning': 'Advertencia operativa de WhatsApp',
}


def alerts_enabled() -> bool:
    return bool(getattr(settings, 'WHATSAPP_OPS_ALERTS_ENABLED', False))


def _tab_for(key: str) -> str:
    if key.startswith('whatsapp.isolation') or key.startswith('task.check_whatsapp_waba_isolation'):
        return 'aislamiento'
    if key.startswith('whatsapp.credential'):
        return 'credenciales'
    if key.startswith('whatsapp.disconnection') or 'disconnections' in key or 'pending_credentials' in key:
        return 'desconexiones'
    if key.startswith('whatsapp.signup') or 'signup' in key:
        return 'altas'
    if key.startswith('whatsapp.deletion') or key.startswith('whatsapp.privacy'):
        return 'eliminacion'
    if key.startswith('task.'):
        return 'resumen'
    return 'conexiones'


def _business_for(key: str):
    match = _BUSINESS_KEY_RE.search(key)
    if not match:
        return None
    return Business.objects.filter(pk=int(match.group(1))).first()


def _create(finding: Finding, *, escalated_from: str | None = None):
    metadata = {'alert_key': finding.key, 'source': 'whatsapp_operational_findings'}
    if escalated_from:
        metadata['escalated_from'] = escalated_from
    return create_admin_notification(
        notif_type=NOTIF_TYPE, title=TITLES.get(finding.severity, TITLES['warning']),
        severity=finding.severity, message=finding.message, target_role=TARGET_ROLE,
        business=_business_for(finding.key), related_object_type=RELATED_TYPE,
        related_object_id=finding.key[:64], action_url=f'/admin/whatsapp?tab={_tab_for(finding.key)}',
        metadata=metadata,
    )


def _auto_resolve(notification: AdminNotification, now, reason: str) -> None:
    notification.status = AdminNotification.Status.RESOLVED
    notification.resolved_at = now
    notification.metadata = {**(notification.metadata or {}), 'auto_resolved': True, 'auto_resolved_reason': reason}
    notification.save(update_fields=['status', 'resolved_at', 'metadata'])


def sync_admin_notifications(now: dt.datetime | None = None, findings: list[Finding] | None = None) -> dict:
    """Lleva el Centro de notificaciones al estado de los hallazgos actuales.
    Idempotente y serializada (lock consultivo): dos corridas simultáneas no
    duplican."""
    if not alerts_enabled():
        return {'enabled': False}
    now = now or timezone.now()
    findings = whatsapp_operational_findings(now) if findings is None else findings
    current = {f.key[:64]: f for f in findings}
    counts = {'enabled': True, 'created': 0, 'escalated': 0, 'kept': 0, 'resolved': 0, 'suppressed': 0}
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [_LOCK_KEY])
        open_by_key: dict[str, list[AdminNotification]] = {}
        for notification in AdminNotification.objects.select_for_update().filter(
            notif_type=NOTIF_TYPE, related_object_type=RELATED_TYPE, status__in=OPEN,
        ):
            open_by_key.setdefault(notification.related_object_id, []).append(notification)

        for key, finding in current.items():
            existing = open_by_key.get(key, [])
            if existing:
                if finding.severity == CRITICAL and all(n.severity != CRITICAL for n in existing):
                    if _create(finding, escalated_from='warning') is not None:
                        for notification in existing:
                            _auto_resolve(notification, now, 'escalated')
                        counts['escalated'] += 1
                else:
                    counts['kept'] += 1
                    for notification in existing:
                        if notification.message != finding.message and notification.severity == finding.severity:
                            notification.message = finding.message
                            notification.save(update_fields=['message'])
                continue
            recently_closed = finding.severity != CRITICAL and (AdminNotification.objects.filter(
                notif_type=NOTIF_TYPE, related_object_type=RELATED_TYPE, related_object_id=key,
                severity=finding.severity,
            ).exclude(status__in=OPEN).filter(
                resolved_at__gte=now - REOPEN_COOLDOWN,
            ).exists() or AdminNotification.objects.filter(
                notif_type=NOTIF_TYPE, related_object_type=RELATED_TYPE, related_object_id=key,
                severity=finding.severity, status=AdminNotification.Status.ARCHIVED,
                archived_at__gte=now - REOPEN_COOLDOWN,
            ).exists())
            if recently_closed:
                counts['suppressed'] += 1
                continue
            if _create(finding) is not None:
                counts['created'] += 1

        for key, notifications in open_by_key.items():
            if key in current:
                continue
            for notification in notifications:
                _auto_resolve(notification, now, 'condition_cleared')
                counts['resolved'] += 1
    if counts['created'] or counts['escalated']:
        logger.warning('whatsapp_ops_alerts created=%s escalated=%s', counts['created'], counts['escalated'])
    return counts
