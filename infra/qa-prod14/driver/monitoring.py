"""PROD-14 PR 4.3 — Monitoreo y alertas (manage.py shell, entorno descartable).

Etapa por variable QA_MON_STAGE (`base`, `violacion`, `recuperacion`):
  base         hallazgos reales del estado actual + tiempo simulado con el
               parámetro `now` (alta interrumpida, latido faltante → escalada,
               tareas vencidas); deduplicación y escalada en el panel; email
               de operaciones al receptor de prueba (mailpit).
  violacion    con una violación de aislamiento insertada (controlada) por
               qa.sh: crítica inmediata y email.
  recuperacion tras retirarla: la notificación se resuelve (condition_cleared).
No altera datos para simular el paso del tiempo: usa `now`. El email va a
OPERATIONS_EMAIL=ops-qa@qa.test por mailpit (red sin salida).
"""
import datetime as dt
import io
import json
import os
import sys

import requests
from django.core.management import call_command
from django.utils import timezone

from apps.accounts.admin_notification import AdminNotification
from apps.leads.services import whatsapp_operations as ops
from apps.leads.services import whatsapp_ops_alerts as alerts
from apps.leads.services.receptionist_monitoring import evaluate_receptionist_health

STAGE = os.environ.get('QA_MON_STAGE', 'base')
OUT = '/runtime/evidence/monitoring.jsonl'
results = []


def check(name, ok, detail=''):
    results.append({'escenario': name, 'ok': bool(ok), 'detalle': str(detail)[:300]})
    print(('OK   ' if ok else 'FALLA') + f' {name}' + (f' — {detail}' if detail else ''), flush=True)


def open_notifs():
    return list(AdminNotification.objects.filter(notif_type=alerts.NOTIF_TYPE, status__in=alerts.OPEN)
                .values_list('related_object_id', 'severity'))


def keys(findings):
    return sorted({f.key for f in findings})


def email(findings, label):
    tsv = '\n'.join(f"new\t{f.severity}\t{f.key}\t{f.message}" for f in findings)
    old = sys.stdin
    sys.stdin = io.StringIO(tsv)
    try:
        out = io.StringIO()
        call_command('receptionist_ops_alert', host_label=label, stdout=out)
        return out.getvalue().strip()
    finally:
        sys.stdin = old


def mailpit():
    r = requests.get('http://mailpit:8025/api/v1/messages', timeout=10).json()
    return r.get('messages', [])


now = timezone.now()
if STAGE == 'base':
    check('Alertas: bandera encendida solo en el entorno descartable', alerts.alerts_enabled())
    f_now = ops.whatsapp_operational_findings(now)
    check('Detección (estado real tras E2E): credencial/desconexión/eliminación', len(f_now) > 0, keys(f_now))
    health = evaluate_receptionist_health(now)
    check('Detección (PROD-13F): canales con credencial inválida o revocada', any(f.key.startswith('channel.') for f in health),
          sorted({f.key for f in health})[:12])
    c1 = alerts.sync_admin_notifications(now)
    c2 = alerts.sync_admin_notifications(now + dt.timedelta(minutes=10))
    per_key = {}
    for k, s in open_notifs():
        per_key[k] = per_key.get(k, 0) + 1
    check('Deduplicación: una notificación abierta por clave tras dos corridas', all(v == 1 for v in per_key.values()) and c2['created'] == 0,
          {'1a': c1, '2a': c2})
    # tiempo simulado: alta interrumpida (>30 min) y latido programado faltante (>26 h y >74 h)
    t27 = now + dt.timedelta(hours=27)
    f27 = ops.whatsapp_operational_findings(t27)
    k27 = keys(f27)
    check('Tiempo simulado +27 h: latido del chequeo de aislamiento faltante (advertencia)',
          any(f.key == 'task.check_whatsapp_waba_isolation.missing' and f.severity == 'warning' for f in f27), k27)
    check('Tiempo simulado +27 h: alta interrumpida detectada', 'whatsapp.signup_stalled' in k27, k27)
    alerts.sync_admin_notifications(t27)
    t75 = now + dt.timedelta(hours=75)
    f75 = ops.whatsapp_operational_findings(t75)
    c3 = alerts.sync_admin_notifications(t75)
    sev = dict(open_notifs())
    check('Escalada: +75 h el latido faltante pasa a crítica y la advertencia se resuelve como escalated',
          sev.get('task.check_whatsapp_waba_isolation.missing') == 'critical' and c3['escalated'] >= 1
          and AdminNotification.objects.filter(related_object_id='task.check_whatsapp_waba_isolation.missing',
                                               severity='warning').exclude(status__in=alerts.OPEN).exists(), c3)
    overdue = [k for k in keys(f75) if k.startswith('task.') and k.endswith('.overdue')]
    print(f'INFO  tareas vencidas con +75 h: {overdue or "ninguna (no hay backlog pendiente en este estado)"}')
    before = len(mailpit())
    out = email(f75, 'qa')
    msgs = mailpit()
    check('Notificación: email de operaciones entregado al receptor de prueba', len(msgs) == before + 1, out)
    if msgs:
        m = requests.get(f"http://mailpit:8025/api/v1/message/{msgs[0]['ID']}", timeout=10).json()
        body = (m.get('Text') or '') + (m.get('HTML') or '')
        to = [x['Address'] for x in m.get('To', [])]
        check('Notificación: destinatario ficticio ops-qa@qa.test', to == ['ops-qa@qa.test'], to)
        import re
        leaks = [p for p in (r'\d{10,}', r'qa-token', r'wamid', r'graph\.facebook') if re.search(p, body)]
        check('Notificación: sin teléfonos, WABA, tokens ni URLs de Meta', not leaks, leaks or m.get('Subject'))
    tsv_bad = 'new\twarning\tqa.leak\tnúmero 5491155556001 token abc'
    sys.stdin = io.StringIO(tsv_bad)
    try:
        out = io.StringIO()
        call_command('receptionist_ops_alert', host_label='qa', dry_run=True, stdout=out)
        check('Notificación: el filtro descarta líneas con datos sensibles', 'alert_lines_rejected' in out.getvalue()
              or '5491155556001' not in out.getvalue(), out.getvalue()[:160])
    finally:
        sys.stdin = sys.__stdin__
    # vuelta al presente: se resuelve lo que solo existía en el futuro simulado
    c4 = alerts.sync_admin_notifications(now + dt.timedelta(minutes=20))
    check('Recuperación: al desaparecer la condición se resuelve (condition_cleared)', c4['resolved'] >= 1, c4)

elif STAGE == 'violacion':
    f = ops.whatsapp_operational_findings(now)
    check('Violación de aislamiento (controlada): crítica detectada', any(x.key == 'whatsapp.isolation_violation' and x.severity == 'critical' for x in f), keys(f))
    c = alerts.sync_admin_notifications(now)
    check('Violación: notificación crítica abierta en el panel', ('whatsapp.isolation_violation', 'critical') in open_notifs(), c)
    before = len(mailpit())
    email([x for x in f if x.severity == 'critical'], 'qa')
    check('Violación: email crítico al receptor de prueba', len(mailpit()) == before + 1)

elif STAGE == 'recuperacion':
    f = ops.whatsapp_operational_findings(now)
    c = alerts.sync_admin_notifications(now)
    resolved = AdminNotification.objects.filter(related_object_id='whatsapp.isolation_violation').exclude(status__in=alerts.OPEN).exists()
    check('Recuperación: sin violación, la crítica se resuelve', 'whatsapp.isolation_violation' not in keys(f) and resolved, c)

elif STAGE == 'credencial':
    health = evaluate_receptionist_health(now)
    f = ops.whatsapp_operational_findings(now)
    k = sorted({x.key for x in health} | {x.key for x in f})
    check('Credencial inválida: detectada (PROD-13F channel.* y/o revisión de rechazo)',
          any(x.startswith('channel.') or x.startswith('whatsapp.credential_review') for x in k), k)
    alerts.sync_admin_notifications(now)

elif STAGE == 'parcial':
    f = ops.whatsapp_operational_findings(now)
    k = [x.key for x in f if 'privacy' in x.key or 'deletion' in x.key]
    check('Privacidad parcial: detectada como hallazgo operativo', bool(k), keys(f))
    alerts.sync_admin_notifications(now)

with open(OUT, 'a') as fh:
    for r in results:
        fh.write(json.dumps({'etapa': STAGE, **r}, ensure_ascii=False) + '\n')
print(f'== monitoreo/{STAGE}: {sum(r["ok"] for r in results)}/{len(results)} OK')
