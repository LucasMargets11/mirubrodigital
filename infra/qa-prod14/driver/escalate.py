from qa_lib import *
control('POST', '/unrevoke', {'token': TOKEN['c']})
control('POST', '/fail', {'path_contains': '/subscribed_apps', 'status': 503, 'times': 50})
A = Owner('a')
ch = q1('mr', "select id from leads_agentchannel where business_id=%s and is_active", WORLD['a']['business_id'])
r = A.post(f'/api/v1/whatsapp/embedded-signup/channels/{ch}/disconnect/', {'confirm': True})
d = r.json()
check('Desconexión con limpieza remota fallida: canal desconectado en Mi Rubro, limpieza pendiente (202)', r.status_code == 202,
      (r.status_code, d.get('status'), d.get('last_error_code'), d.get('next_retry_at')))
row = q('mr', 'select status, attempts, next_retry_at is not null, escalated_at is not null from leads_whatsappdisconnection order by created_at desc limit 1')
check('Desconexión: reintento automático programado', bool(row) and row[0][2], row)
save('monitoring_escalate')
