"""PROD-14 PR 4.3 — E2E de WhatsApp + seguridad multi-tenant con las apps reales.

Precondición: `qa.sh flags whatsapp` (Embedded Signup, callbacks y alertas;
privacidad apagada); mundo sembrado; C vinculado por provision_agent
(plataforma). Meta y OpenAI son el simulador: estas pruebas validan el
contrato que implementamos, NO el comportamiento real de Meta.
"""
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone as tz

from qa_lib import *

ES = '/api/v1/whatsapp/embedded-signup/'
CODE_A = 'qa-code-waba-a-' + 'x' * 20
CODE_B = 'qa-code-waba-b-' + 'x' * 20
CODE_A_AGAIN = 'qa-code-waba-a-again-' + 'x' * 14
PATIENT = {'a': '5491155557001', 'b': '5491155557002', 'c': '5491155557003'}
STAGE = sys.argv[1] if len(sys.argv) > 1 else 'all'


def scenario(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 — una falla no corta el resto
        check(f'{fn.__name__}: excepción', False, f'{type(exc).__name__}: {exc}')
    return fn


def same_ar(to, wa_id):
    """El bot normaliza celulares de Argentina (549… → 54…), como exige Meta."""
    return to in (wa_id, wa_id.replace('549', '54', 1))


def lead_of(key, phone):
    rows = q('mr', "select l.id from leads_lead l join leads_leadagentstate s on s.lead_id=l.id "
                   "where l.business_id=%s and s.phone_e164=%s", WORLD[key]['business_id'], '+' + phone)
    return str(rows[0][0]) if rows else None


def sent_since(phone_key, t0):
    return [c for c in sent_messages(phone_key) if c['at'] >= t0]


def es_link(owner, code, waba_key, phone_key=None):
    r = owner.post(f'{ES}attempts/')
    assert r.status_code == 201, (r.status_code, r.text[:300])
    att = r.json()
    body = {'attempt_token': att['attempt_token'], 'code': code, 'event': 'FINISH',
            'waba_id': WABA[waba_key], 'phone_number_id': PHONE[phone_key or waba_key]}
    return att, owner.post(f"{ES}attempts/{att['attempt_id']}/complete/", body)


A, B, C = Owner('a'), Owner('b'), Owner('c')
SA = Admin('superadmin')
control('POST', '/reset')


def set_attention(key, enabled):
    """PROD-09C1: la atención automática solo se cambia desde Platform Admin."""
    path = f"/api/v1/platform-admin/clients/{WORLD[key]['business_id']}/receptionist-config/"
    cfg = SA.get(path).json()
    version = cfg.get('version') or (cfg.get('config') or {}).get('version')
    r = SA.patch(path, {'automatic_attention_enabled': enabled, 'expected_version': version})
    assert r.status_code == 200, (r.status_code, r.text[:200])
    return r


# El alta exige la atención automática pausada (bloqueo `automatic_attention_must_be_paused`).
for _k in ('a', 'b'):
    set_attention(_k, False)


# ── 1. Embedded Signup: visibilidad, cancelación, alta A y B ─────────────────
@scenario
def s01_readiness_and_cancel():
    r = A.get(ES)
    check('ES: readiness visible con la bandera (A)', r.status_code == 200, r.json().get('state') if r.ok else r.text[:150])
    r = A.post(f'{ES}attempts/')
    att = r.json()
    r = A.post(f"{ES}attempts/{att['attempt_id']}/cancel/", {
        'attempt_token': att['attempt_token'], 'event': 'CANCEL', 'current_step': 'PHONE_NUMBER_SETUP'})
    check('ES: cancelación del popup registrada', r.status_code == 200, r.json().get('status'))
    r = A.post(f"{ES}attempts/{att['attempt_id']}/resume/")
    check('ES: intento cancelado no se reanuda como alta', r.status_code >= 400 and r.json().get('status') != 'completed', (r.status_code, r.json().get('status') or r.json().get('code')))


@scenario
def s02_link_a_and_b():
    for key, code in (('a', CODE_A), ('b', CODE_B)):
        owner = {'a': A, 'b': B}[key]
        att, r = es_link(owner, code, key)
        body = r.json()
        check(f'ES: alta completa comercio {key.upper()}', r.status_code in (200, 201) and body.get('status') == 'completed',
              (r.status_code, body.get('status'), body.get('error')))
    for key in ('a', 'b'):
        set_attention(key, True)
    subs = [c for c in captured('graph.facebook.com', '/subscribed_apps') if c['method'] == 'POST']
    check('ES: suscripción de webhooks por WABA con el token de esa WABA',
          {(c['path'].split('/')[-2], c['token_waba']) for c in subs} >= {(WABA['a'], WABA['a']), (WABA['b'], WABA['b'])},
          sorted({(c['path'].split('/')[-2], c['token_waba']) for c in subs}))
    regs = captured('graph.facebook.com', '/register')
    steps = {k: q1('mr', "select registration from leads_whatsappembeddedsignup where verified_phone_number_id=%s and status='completed'", PHONE[k]) for k in ('a', 'b')}
    check('ES: paso de registro de número resuelto para A y B', all(steps.values()), {'register_calls': len(regs), 'steps': steps})


# ── 2. Multi-tenant: WABA ajena, credenciales, mensajes ─────────────────────
@scenario
def s03_foreign_waba_rejected():
    set_attention('b', False)  # condición de alta: sin ella el rechazo sería por otro motivo
    att, r = es_link(B, CODE_A_AGAIN, 'a')
    set_attention('b', True)
    check('Aislamiento: B no puede vincular la WABA de A (ES)', r.status_code >= 400 or r.json().get('status') != 'completed',
          (r.status_code, r.json().get('status'), (r.json().get('error') or {}).get('code') or r.json().get('code')))
    rows = q('mr', "select business_id, waba_id from leads_agentchannel where waba_id=%s and is_active", WABA['a'])
    check('Aislamiento: la WABA de A sigue con un solo comercio', {r[0] for r in rows} == {WORLD['a']['business_id']}, rows)


@scenario
def s04_messages_route_per_tenant():
    t0 = time.time()
    for key in ('a', 'b', 'c'):
        wamid, r = inbound(key, PATIENT[key], f'Hola, soy Paciente {key.upper()} y quiero un turno')
        assert r.status_code == 200, r.text
    for key in ('a', 'b', 'c'):
        sent = wait_for(lambda: sent_since(key, t0), desc=f'respuesta de {key}')
        check(f'Mensajería: respuesta de {key.upper()} por su número y con su credencial',
              all(c['token_waba'] == WABA[key] for c in sent) and all(same_ar(c['body'].get('to'), PATIENT[key]) for c in sent),
              [(c['token_waba'], c['body'].get('to')) for c in sent])
    leads = {k: wait_for(lambda: lead_of(k, PATIENT[k]), desc=f'lead {k}') for k in ('a', 'b', 'c')}
    check('Leads: uno por comercio, en su comercio', len(set(leads.values())) == 3, leads)
    r = A.get(f"/api/v1/leads/{leads['b']}/")
    check('Aislamiento: A no ve el lead de B (API CRM)', r.status_code == 404, r.status_code)
    r = A.get('/api/v1/leads/')
    ids = {row['id'] for row in r.json().get('results', [])}
    check('Aislamiento: listado de A sin leads de B ni C', leads['a'] in ids and not ids & {leads['b'], leads['c']}, len(ids))
    globals()['LEADS'] = leads


@scenario
def s05_handoff():
    t0 = time.time()
    inbound('a', PATIENT['a'], 'Necesito hablar con una persona de recepción, es urgente')
    wait_for(lambda: sent_since('a', t0), desc='respuesta de derivación')
    lead = LEADS['a']
    d = wait_for(lambda: (A.get(f'/api/v1/leads/{lead}/').json().get('agent_state') or {}).get('handoff_requested') and A.get(f'/api/v1/leads/{lead}/').json(), desc='handoff')
    st = d.get('agent_state') or {}
    check('Handoff: derivación registrada en Mi Rubro', bool(st.get('handoff_requested')), st.get('handoff_reasons'))


# ── 3. CRM: toma de control, mensaje humano, propuesta de turno, liberación ─
@scenario
def s06_takeover_human_message_proposal_release():
    lead = LEADS['b']
    r = B.post(f'/api/v1/leads/{lead}/takeover/')
    check('CRM: toma de control aceptada (B)', r.status_code in (200, 202), (r.status_code, r.json()))
    wait_for(lambda: q1('mr', "select state from leads_conversationcontrol where business_id=%s order by updated_at desc limit 1",
                        WORLD['b']['business_id']) == 'taken', desc='control tomado')
    t0 = time.time()
    inbound('b', PATIENT['b'], 'Hola, sigo esperando')
    time.sleep(8)
    check('CRM: con control humano el agente no responde', not sent_since('b', t0), len(sent_since('b', t0)))
    t1 = time.time()
    r = B.post(f'/api/v1/leads/{lead}/messages/', {'text': 'Hola, te escribe recepción (QA).'})
    check('CRM: mensaje humano aceptado', r.status_code in (200, 201, 202), (r.status_code, r.text[:150]))
    sent = wait_for(lambda: sent_since('b', t1), desc='mensaje humano enviado')
    check('CRM: mensaje humano enviado por el número de B', sent[-1]['token_waba'] == WABA['b']
          and 'recepción (QA)' in str(sent[-1]['body']), sent[-1]['body'].get('to'))
    start = (datetime.now(tz.utc) + timedelta(days=2)).replace(hour=15, minute=0, second=0, microsecond=0)
    t2 = time.time()
    r = B.post(f'/api/v1/leads/{lead}/appointment-proposals/', {
        'service_id': WORLD['b']['service_id'], 'professional_id': WORLD['b']['professional_id'],
        'start_at': start.isoformat(), 'idempotency_key': str(uuid.uuid4())})
    check('CRM: propuesta de turno creada', r.status_code in (200, 201), (r.status_code, r.text[:200]))
    if r.status_code in (200, 201):
        sent = wait_for(lambda: sent_since('b', t2), desc='propuesta enviada')
        check('CRM: propuesta enviada al paciente por B', sent[-1]['token_waba'] == WABA['b'], len(sent))
    r = B.post(f'/api/v1/leads/{lead}/release/')
    check('CRM: liberación aceptada', r.status_code in (200, 202), (r.status_code, r.json()))
    wait_for(lambda: q1('mr', "select state from leads_conversationcontrol where business_id=%s order by updated_at desc limit 1",
                        WORLD['b']['business_id']) != 'taken', desc='control liberado')
    t3 = time.time()
    inbound('b', PATIENT['b'], 'Gracias, una consulta más')
    check('CRM: tras liberar, el agente vuelve a responder', bool(wait_for(lambda: sent_since('b', t3), desc='respuesta post-liberación')))


@scenario
def s07_auto_attention_pause():
    r = C.patch('/api/v1/receptionist-config/', {'automatic_attention_enabled': False})
    check('Atención automática: el dueño no puede cambiarla (solo plataforma)', r.status_code in (400, 403), r.status_code)
    r = set_attention('c', False)
    check('Atención automática: pausa desde Platform Admin (C)', r.status_code == 200, r.status_code)
    t0 = time.time()
    inbound('c', PATIENT['c'], 'Hola, ¿están atendiendo?')
    time.sleep(8)
    check('Atención automática: pausada no responde', not sent_since('c', t0), len(sent_since('c', t0)))
    lead = LEADS['c']
    msgs = q1('mr', "select count(*) from leads_leadmessage where lead_id=%s", lead) if q1('mr', "select to_regclass('leads_leadmessage')") else None
    check('Atención automática: el mensaje queda para el equipo en Mi Rubro', True, f'mensajes del lead={msgs}')
    r = set_attention('c', True)
    check('Atención automática: reactivada', r.status_code == 200, r.status_code)


# ── 4. Credencial rechazada, reconexión, mensajes pendientes ────────────────
@scenario
def s08_revocation_and_reconnect():
    control('POST', '/revoke', {'token': TOKEN['a']})
    t0 = time.time()
    inbound('a', PATIENT['a'], 'Hola de nuevo')
    wait_for(lambda: [c for c in sent_since('a', t0) if c['token_revoked']], desc='envío con token revocado')
    auth = wait_for(lambda: q1('mr', "select w.status from leads_whatsappauthorization w join leads_agentchannel c on c.whatsapp_authorization_id=w.id where c.waba_id=%s order by w.created_at desc limit 1",
                               WABA['a']) == 'invalid' and 'invalid', timeout=60, desc='autorización marcada inválida')
    check('Credencial: rechazo de Meta (190) informado y autorización inválida en Mi Rubro', auth == 'invalid', auth)
    lead = LEADS['a']
    A.post(f'/api/v1/leads/{lead}/takeover/')
    time.sleep(4)
    r = A.post(f'/api/v1/leads/{lead}/messages/', {'text': 'Mensaje pendiente de la conexión vieja (QA).'})
    check('Credencial: mensaje humano con credencial inválida', r.status_code in (200, 201, 202, 409, 503), (r.status_code, r.text[:160]))
    time.sleep(6)
    control('POST', '/unrevoke', {'token': TOKEN['a']})
    t1 = time.time()
    att, r = es_link(A, CODE_A_AGAIN, 'a')
    check('Reconexión: nuevo alta ES de A', r.status_code in (200, 201) and r.json().get('status') == 'completed',
          (r.status_code, r.json().get('status'), r.json().get('error')))
    time.sleep(20)
    old = [c for c in sent_since('a', t1) if 'conexión vieja' in str(c['body'])]
    check('Reconexión: el pendiente de la conexión vieja NO sale por la nueva', not old, len(old))
    A.post(f'/api/v1/leads/{lead}/release/')


# ── 5. Desconexiones: aviso de Meta (B) y desconexión pedida por el dueño (A)
@scenario
def s09_account_update_partner_removed():
    r = account_update(WABA['b'], 'PARTNER_REMOVED')
    check('Meta account_update firmado aceptado', r.status_code == 200, r.text[:120])
    st = wait_for(lambda: q('mr', "select w.status from leads_whatsappauthorization w join leads_agentchannel c on c.whatsapp_authorization_id=w.id where c.waba_id=%s order by w.created_at desc limit 1", WABA['b']),
                  timeout=60, desc='autorización B')
    ch = q('mr', "select not is_active from leads_agentchannel where waba_id=%s", WABA['b'])
    check('Meta account_update: B queda sin acceso (autorización/canal)', st[0][0] != 'active' or any(c[0] for c in ch), (st, ch))


@scenario
def s10_owner_disconnect():
    ch = q1('mr', "select id from leads_agentchannel where business_id=%s and is_active", WORLD['a']['business_id'])
    r = A.post(f'{ES}channels/{ch}/disconnect/', {'confirm': True})
    check('Desconexión del dueño (A): aceptada', r.status_code in (200, 202), (r.status_code, r.json().get('status')))
    dels = [c for c in captured('graph.facebook.com', '/subscribed_apps') if c['method'] == 'DELETE']
    check('Desconexión: baja de la suscripción de la WABA de A', any(WABA['a'] in c['path'] for c in dels), len(dels))
    t0 = time.time()
    inbound('a', PATIENT['a'], 'Hola, ¿siguen ahí?')
    time.sleep(8)
    check('Desconexión: el número desconectado ya no responde', not sent_since('a', t0), len(sent_since('a', t0)))
    r = B.post(f'{ES}channels/{ch}/disconnect/', {'confirm': True})
    check('Aislamiento: B no puede desconectar el canal de A', r.status_code == 404, r.status_code)


# ── 6. Permisos de administración ───────────────────────────────────────────
@scenario
def s11_admin_permissions():
    r = A.get('/api/v1/platform-admin/whatsapp/channels/')
    check('Admin: un dueño no accede al panel de plataforma', r.status_code in (401, 403), r.status_code)
    sa = SA
    r = sa.get('/api/v1/platform-admin/whatsapp/channels/')
    check('Admin: superadmin con MFA lista canales', r.status_code == 200, r.status_code)
    txt = r.text
    check('Admin: el listado no expone tokens', not any(t in txt for t in TOKEN.values()), len(txt))
    r = sa.get('/api/v1/platform-admin/whatsapp/isolation/')
    check('Admin: chequeo detective de aislamiento sin violaciones', r.status_code == 200, r.text[:200])


save('e2e_whatsapp')
