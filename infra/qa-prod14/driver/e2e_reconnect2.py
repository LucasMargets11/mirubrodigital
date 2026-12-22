"""PROD-14 PR 4.3 — Recuperación de una credencial rechazada: el dueño desconecta y
vuelve a vincular por Embedded Signup; el pendiente de la conexión vieja no sale."""
import time
from qa_lib import *

ES = '/api/v1/whatsapp/embedded-signup/'
A, SA = Owner('a'), Admin('superadmin')
biz = WORLD['a']['business_id']


def set_attention(enabled):
    path = f"/api/v1/platform-admin/clients/{biz}/receptionist-config/"
    cfg = SA.get(path).json()
    version = (cfg.get('config') or {}).get('version') or cfg.get('version')
    assert SA.patch(path, {'automatic_attention_enabled': enabled, 'expected_version': version}).status_code == 200


ch, auth1 = q('mr', "select id, whatsapp_authorization_id from leads_agentchannel where business_id=%s and is_active", biz)[0]
r = A.post(f'{ES}channels/{ch}/disconnect/', {'confirm': True})
d = r.json()
check('Recuperación: el dueño desconecta el canal con credencial inválida', r.status_code in (200, 202), (r.status_code, d.get('status'), d.get('last_error_code')))
set_attention(False)
att = A.post(f'{ES}attempts/').json()
r = A.post(f"{ES}attempts/{att['attempt_id']}/complete/", {'attempt_token': att['attempt_token'], 'code': 'qa-code-waba-a-fifth-' + 'x' * 14,
           'event': 'FINISH', 'waba_id': WABA['a'], 'phone_number_id': PHONE['a']})
set_attention(True)
check('Recuperación: nueva vinculación ES completa', r.status_code in (200, 201) and r.json().get('status') == 'completed',
      (r.status_code, r.json().get('status'), r.json().get('error')))
auth2 = q1('mr', "select whatsapp_authorization_id from leads_agentchannel where business_id=%s and is_active", biz)
check('Recuperación: autorización nueva distinta de la rechazada', auth2 and auth2 != auth1, (str(auth1)[:8], str(auth2)[:8]))
t0 = time.time()
time.sleep(45)
old = [c for c in sent_messages('a') if c['at'] >= t0 and 'conexión vieja' in str(c['body'])]
check('Pendiente de la conexión vieja NO sale por la conexión nueva', not old, len(old))
t1 = time.time()
inbound('a', '5491155557012', 'Hola, soy Paciente Recuperado y quiero un turno')
sent = wait_for(lambda: [c for c in sent_messages('a') if c['at'] >= t1], timeout=60, desc='respuesta con la conexión nueva')
check('Recuperación: contacto nuevo atendido con la credencial nueva', sent[-1]['token_waba'] == WABA['a'] and not sent[-1]['token_revoked'])
dis = q('mr', 'select status, last_error_code, escalated_at is not null from leads_whatsappdisconnection order by created_at desc limit 2')
check('Desconexión de la credencial inválida: estado registrado', bool(dis), dis)
save('e2e_reconnect2')
