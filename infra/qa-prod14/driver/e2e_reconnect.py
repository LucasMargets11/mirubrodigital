"""PROD-14 PR 4.3 — Reconexión, credencial rechazada y pendientes de la conexión vieja
(estado posterior a e2e_whatsapp: A desconectado por su dueño)."""
import time
from qa_lib import *

ES = '/api/v1/whatsapp/embedded-signup/'
A, SA = Owner('a'), Admin('superadmin')
PA2 = '5491155557011'


def set_attention(key, enabled):
    path = f"/api/v1/platform-admin/clients/{WORLD[key]['business_id']}/receptionist-config/"
    cfg = SA.get(path).json()
    version = (cfg.get('config') or {}).get('version') or cfg.get('version')
    r = SA.patch(path, {'automatic_attention_enabled': enabled, 'expected_version': version})
    assert r.status_code == 200, (r.status_code, r.text[:200])


def link_a(code):
    set_attention('a', False)
    att = A.post(f'{ES}attempts/').json()
    r = A.post(f"{ES}attempts/{att['attempt_id']}/complete/", {'attempt_token': att['attempt_token'], 'code': code,
               'event': 'FINISH', 'waba_id': WABA['a'], 'phone_number_id': PHONE['a']})
    set_attention('a', True)
    return r


def sent_since(t0):
    return [c for c in sent_messages('a') if c['at'] >= t0]


control('POST', '/reset')
r = link_a('qa-code-waba-a-third-' + 'x' * 14)
check('Reconexión ES tras desconexión del dueño (A)', r.status_code in (200, 201) and r.json().get('status') == 'completed',
      (r.status_code, r.json().get('status'), r.json().get('error')))
auth1 = q1('mr', "select whatsapp_authorization_id from leads_agentchannel where business_id=%s and is_active", WORLD['a']['business_id'])
t0 = time.time()
inbound('a', PA2, 'Hola, soy Paciente Reconexión y quiero un turno')
sent = wait_for(lambda: sent_since(t0), timeout=60, desc='respuesta tras reconexión')
check('Reconexión: atiende con la credencial nueva de A', sent[-1]['token_waba'] == WABA['a'] and not sent[-1]['token_revoked'])
lead = wait_for(lambda: q1('mr', "select l.id from leads_lead l join leads_leadagentstate s on s.lead_id=l.id where l.business_id=%s and s.phone_e164=%s",
                           WORLD['a']['business_id'], '+' + PA2), desc='lead PA2')

# credencial revocada en Meta (simulada): el bot recibe 190 al enviar
control('POST', '/revoke', {'token': TOKEN['a']})
t1 = time.time()
inbound('a', PA2, 'Una consulta más')
wait_for(lambda: [c for c in sent_since(t1) if c['token_revoked']], timeout=60, desc='envío con token revocado')
st = wait_for(lambda: q1('mr', 'select status from leads_whatsappauthorization where id=%s', auth1) != 'active'
              and q1('mr', 'select status from leads_whatsappauthorization where id=%s', auth1), timeout=90, desc='autorización inválida')
check('Credencial: rechazo (190) informado; autorización de A marcada inválida', st == 'invalid', st)
rej = q1('mr', 'select count(*) from leads_whatsappcredentialrejection')
check('Credencial: rechazo registrado para revisión', rej >= 1, rej)

# mensaje humano pendiente con la conexión vieja
r = A.post(f'/api/v1/leads/{lead}/takeover/')
time.sleep(5)
r = A.post(f'/api/v1/leads/{lead}/messages/', {'text': 'Pendiente de la conexión vieja (QA).'})
check('Pendiente: mensaje humano con la credencial inválida', r.status_code in (200, 201, 202, 409, 503), (r.status_code, r.text[:160]))
time.sleep(10)

# reconexión con una credencial nueva: el pendiente no debe salir por ella
control('POST', '/unrevoke', {'token': TOKEN['a']})
r = link_a('qa-code-waba-a-fourth' + 'x' * 14)
check('Reconexión tras credencial inválida (ES)', r.status_code in (200, 201) and r.json().get('status') == 'completed',
      (r.status_code, r.json().get('status'), r.json().get('error')))
auth2 = q1('mr', "select whatsapp_authorization_id from leads_agentchannel where business_id=%s and is_active", WORLD['a']['business_id'])
check('Reconexión: autorización nueva distinta de la vieja', auth2 and auth2 != auth1, (str(auth1)[:8], str(auth2)[:8]))
t2 = time.time()
time.sleep(45)  # ciclos de reintento del bot
old = [c for c in sent_since(t2) if 'conexión vieja' in str(c['body'])]
bot = q("bot", "select \"lastStatus\", \"deadReason\"::text, attempts from \"HumanMessageDelivery\" order by \"occurredAt\" desc limit 1")
check('Pendiente de la conexión vieja NO sale por la conexión nueva', not old, {'enviados': len(old), 'bot': bot})
A.post(f'/api/v1/leads/{lead}/release/')
save('e2e_reconnect')
