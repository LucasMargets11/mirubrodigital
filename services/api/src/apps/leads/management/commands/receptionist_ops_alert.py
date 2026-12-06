"""PROD-13F — Envía una alerta operativa del recepcionista por el email de operaciones.

  monitor.sh ... | python manage.py receptionist_ops_alert

Entrada (stdin), una línea por evento: `estado<TAB>gravedad<TAB>clave<TAB>mensaje`
  estado    new | ongoing | escalated | recovered
  gravedad  critical | warning | commercial

Reutiliza el email interno de Platform Admin (`OPERATIONS_EMAIL`, plantilla
`admin_generic`, `EmailDelivery` auditado). Si la base de Mi Rubro no está
disponible (justo uno de los incidentes a avisar) envía con el mismo
proveedor sin registrar la entrega. Sale 0 solo si el proveedor aceptó el
envío; si no, 1 y el monitor conserva la alerta para reintentar.

Defensa en profundidad: el monitor arma los mensajes con plantillas fijas,
pero acá se rechaza toda línea que parezca un dato personal o un secreto
(dígitos largos como un teléfono, '@', '+', cadenas tipo token o URLs).
"""
from __future__ import annotations

import logging
import re
import sys

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

logger = logging.getLogger(__name__)

STATES = ('new', 'escalated', 'ongoing', 'recovered')
SEVERITIES = ('critical', 'warning', 'commercial')
MAX_EVENTS = 50
KEY_RE = re.compile(r'^[a-z0-9][a-z0-9_.:-]{0,95}$')
MESSAGE_RE = re.compile(r'^[\w .,:;()/%<>=¿?¡!›«»+-]{1,240}$')
# Lo que nunca debe salir en una alerta
FORBIDDEN = (
    re.compile(r'\d{8,}'),                 # teléfonos, ids de Meta
    re.compile(r'[@+]'),                   # emails, E.164
    re.compile(r'[A-Za-z0-9_-]{32,}'),     # tokens, secretos, hashes
    re.compile(r'(?i)https?:|bearer|secret|token=|password'),
)

TITLES = {
    'new': 'Nuevo', 'escalated': 'Agravado', 'ongoing': 'Sigue activo', 'recovered': 'Recuperado',
}
SEVERITY_LABELS = {
    'critical': 'INCIDENTE CRÍTICO', 'warning': 'Advertencia operativa', 'commercial': 'Estado comercial esperado',
}


def parse_events(text: str) -> list[dict]:
    events, rejected = [], 0
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split('\t')
        if len(parts) != 4:
            rejected += 1
            continue
        state, severity, key, message = (p.strip() for p in parts)
        if (
            state not in STATES or severity not in SEVERITIES or not KEY_RE.fullmatch(key)
            or not MESSAGE_RE.fullmatch(message) or any(p.search(message) or p.search(key) for p in FORBIDDEN)
        ):
            rejected += 1
            continue
        events.append({'state': state, 'severity': severity, 'key': key, 'message': message})
    if rejected:
        events.append({
            'state': 'new', 'severity': 'warning', 'key': 'monitor.alert_lines_rejected',
            'message': f'{rejected} línea(s) de alerta descartadas por formato o posible dato sensible',
        })
    return events[:MAX_EVENTS]


def build_email(events: list[dict], host_label: str) -> tuple[str, dict]:
    active = [e for e in events if e['state'] != 'recovered']
    critical = sum(1 for e in active if e['severity'] == 'critical')
    recovered = sum(1 for e in events if e['state'] == 'recovered')
    if critical:
        head = f'CRÍTICO: {critical} incidente(s)'
    elif active and all(e['severity'] == 'commercial' for e in active):
        head = f'Estado comercial: {len(active)} cambio(s)'
    elif active:
        head = f'Advertencia: {len(active)} evento(s)'
    else:
        head = f'Recuperado: {recovered} evento(s)'
    if active and recovered:
        head += f', {recovered} recuperado(s)'
    subject = f'[Recepcionista {host_label}] {head}'
    details = {}
    for i, event in enumerate(events, 1):
        label = SEVERITY_LABELS[event['severity']]
        details[f'{i}. {TITLES[event["state"]]} · {label}'] = f'{event["message"]} [{event["key"]}]'
    context = {
        'title': subject,
        'message': (
            'Monitor del recepcionista (PROD-13F). Solo códigos y conteos: el detalle de cada comercio '
            'está en Platform Admin (conexiones, checklist, consumo y métricas). Runbook: '
            'docs/deploy/PROD13F_MONITOREO_ALERTAS_RECEPCIONISTA.md'
        ),
        'details': details,
    }
    return subject, context


def send(subject: str, context: dict) -> bool:
    """Email interno de operaciones; sin base de datos, el mismo proveedor sin registro."""
    from apps.notifications import admin_helpers
    from apps.notifications.models import EmailDelivery
    from apps.notifications.services import get_email_provider, queue_transactional_email, render_email_template

    to_email = admin_helpers._resolve_recipient('operations')
    if to_email is None:
        return False
    try:
        delivery = queue_transactional_email(
            to_email=to_email, subject=subject, template_key='admin_generic', context=context,
            metadata={'admin_category': 'operations', 'kind': 'receptionist_ops_alert'}, send_async=False,
        )
        delivery.refresh_from_db(fields=['status'])
        return delivery.status == EmailDelivery.Status.SENT
    except Exception as exc:  # noqa: BLE001 - p. ej. la base caída: se intenta sin registro
        logger.warning('receptionist_ops_alert: sin registro de entrega (%s); envío directo', type(exc).__name__)
    if not getattr(settings, 'EMAIL_TRANSACTIONAL_ENABLED', True):
        return False
    html_body, text_body = render_email_template('admin_generic', context)
    result = get_email_provider().send_email(
        to_email=to_email, from_email=settings.DEFAULT_FROM_EMAIL, subject=subject,
        html_body=html_body, text_body=text_body, metadata={'kind': 'receptionist_ops_alert'},
    )
    return bool(result.success)


class Command(BaseCommand):
    help = 'Envía una alerta operativa del recepcionista al email de operaciones (PROD-13F).'
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument('--host-label', default='prod', help='Etiqueta corta del servidor ([a-z0-9-]).')
        parser.add_argument('--dry-run', action='store_true', help='Muestra asunto y eventos válidos; no envía.')

    def handle(self, *args, **options):
        label = options['host_label']
        if not re.fullmatch(r'[a-z0-9-]{1,24}', label):
            raise CommandError('--host-label inválido', returncode=2)
        events = parse_events(sys.stdin.read())
        if not events:
            raise CommandError('sin eventos válidos', returncode=2)
        subject, context = build_email(events, label)
        if options['dry_run']:
            self.stdout.write(subject)
            for key, value in context['details'].items():
                self.stdout.write(f'{key}: {value}')
            return
        if not send(subject, context):
            raise CommandError('receptionist_ops_alert: el envío no fue aceptado', returncode=1)
        self.stdout.write(f'enviado: {len(events)} evento(s)')
