import datetime as dt, json
from django.utils import timezone
from apps.leads.models import WhatsAppDisconnection
from apps.leads import tasks
from apps.leads.services import whatsapp_operations as ops
from apps.leads.services import whatsapp_ops_alerts as alerts
d = WhatsAppDisconnection.objects.order_by('-created_at').first()
now = timezone.now()
f = ops.whatsapp_operational_findings(now + dt.timedelta(minutes=40))
print('OK   ' if 'task.retry_whatsapp_disconnections.overdue' in {x.key for x in f} else 'FALLA',
      'Tarea vencida: reintento de desconexión atrasado >30 min con el beat detenido (tiempo simulado) —', sorted({x.key for x in f}))
for i in range(10):
    d.refresh_from_db()
    if d.escalated_at or d.status == 'completed':
        break
    WhatsAppDisconnection.objects.filter(pk=d.pk).update(next_retry_at=timezone.now() - dt.timedelta(seconds=1))  # controlado: vence el reintento
    tasks.retry_whatsapp_disconnections.apply().get()
d.refresh_from_db()
print('OK   ' if d.escalated_at else 'FALLA', 'Escalada: tras agotar los reintentos automáticos la desconexión queda escalada —', (d.status, d.attempts, d.last_error_code))
f = ops.whatsapp_operational_findings(timezone.now())
keys = sorted({x.key for x in f})
print('OK   ' if 'whatsapp.disconnection_escalated' in keys else 'FALLA', 'Detección: señal whatsapp.disconnection_escalated —', keys)
c = alerts.sync_admin_notifications(timezone.now())
print('OK   ' if any(k == 'whatsapp.disconnection_escalated' for k, _ in alerts.AdminNotification.objects.filter(status__in=alerts.OPEN).values_list('related_object_id', 'severity')) else 'FALLA',
      'Panel: notificación de desconexión escalada abierta —', c)
