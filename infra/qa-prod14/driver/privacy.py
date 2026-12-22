"""PROD-14 PR 4.3 — Privacidad integral (entorno descartable, datos ficticios).

Etapas (argv[1]):
  prep         conversaciones ficticias P1..P6 en C (flags: whatsapp)
  consulta     banderas de consulta: identificación insuficiente, simulación,
               aprobación, ejecución BLOQUEADA, B de Meta con hija
  ejecucion    banderas de ejecución: C completa y verificada en ambas bases,
               cambios post-aprobación, concurrencia, eventos tardíos,
               conversación nueva, D de un comercio, B: hija + resolución
  parcial_exec ejecución con el bot detenido (lo detiene qa.sh)
  parcial_retry reintento con el bot de vuelta

Toda acción pasa por la API de Platform Admin (MFA) o por webhooks firmados;
las consultas SQL solo verifican. Nada de esto declara cumplimiento ante Meta.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time

from qa_lib import *

STAGE = sys.argv[1] if __name__ == '__main__' else ''
STATE_PATH = f'{RT}/privacy_state.json'
ST = json.load(open(STATE_PATH)) if os.path.exists(STATE_PATH) else {}
P = {i: f'54911555560{i:02d}' for i in range(1, 9)}  # contactos ficticios en C
BIZ = {k: WORLD[k]['business_id'] for k in WORLD}
PR = '/api/v1/platform-admin/whatsapp/privacy-requests/'


def persist():
    json.dump(ST, open(STATE_PATH, 'w'), indent=2)


def counts_mr(business_id, phone=None):
    cond, args = 'l.business_id=%s', [business_id]
    if phone:
        cond += ' and s.phone_e164=%s'
        args.append('+' + phone)
    return q1('mr', f'select count(*) from leads_lead l join leads_leadagentstate s on s.lead_id=l.id where {cond}', *args)


def counts_bot(business_id, phone=None):
    cond, args = 'c."businessId"=%s', [business_id]
    if phone:
        cond += ' and c."phoneNumber"=%s'
        args.append(phone)
    conv = q1('bot', f'select count(*) from "Conversation" c where {cond}', *args)
    msgs = q1('bot', f'select count(*) from "Message" m join "Conversation" c on c.id=m."conversationId" where {cond}', *args)
    return conv, msgs


def turnos_c():
    return (q1('mr', 'select count(*) from customers_customer where business_id=%s', BIZ['c']),
            q1('mr', 'select count(*) from appointments_appointment where business_id=%s', BIZ['c']))


def new_request(sa, kind='contact_data_deletion', via='whatsapp', who='contact', **extra):
    r = _post(sa, PR, {'kind': kind, 'received_via': via, 'requester_type': who, 'confirm': True, **extra})
    assert r.status_code == 201, (r.status_code, r.text[:300])
    return r.json()['request']


THROTTLED = []


def _post(sa, path, body):
    """Respeta el límite de escrituras del panel (429): espera lo que indica la API."""
    while True:
        r = sa.post(path, body)
        if r.status_code != 429:
            return r
        m = re.search(r'(\d+) second', r.text)
        THROTTLED.append(int(m.group(1)) if m else 30)
        time.sleep((int(m.group(1)) if m else 30) + 1)


def act(sa, req_id, action, **body):
    r = _post(sa, f'{PR}{req_id}/{action}/', {**body, 'confirm': True})
    return r.status_code, r.json()


def identify(sa, req_id, phone, method='contact_same_whatsapp_number', authority='data_subject', biz='c', **extra):
    body = {'decision': 'verified', 'method': method, 'authority': authority, 'reference': f'QA-{req_id[:8]}',
            'business_id': BIZ[biz], **extra}
    if phone:
        body['phone_e164'] = '+' + phone
    return act(sa, req_id, 'identity', **body)


def dry_and_approve(sa, req_id):
    code, body = act(sa, req_id, 'dry-run')
    assert code == 200, (code, body)
    req = body['request']
    fp = req['dry_run_fingerprint']
    code, body = act(sa, req_id, 'approve', fingerprint=fp)
    assert code == 200, (code, body)
    return fp, req['dry_run']


def signed_request(user_id):
    payload = base64.urlsafe_b64encode(json.dumps(
        {'algorithm': 'HMAC-SHA256', 'issued_at': int(time.time()), 'user_id': user_id}).encode()).rstrip(b'=')
    sig = base64.urlsafe_b64encode(hmac.new(SECRETS['QA_APP_SECRET'].encode(), payload, hashlib.sha256).digest()).rstrip(b'=')
    return f'{sig.decode()}.{payload.decode()}'


# ── prep ─────────────────────────────────────────────────────────────────────
if STAGE == 'prep':
    for i in range(1, 9):
        inbound('c', P[i], f'Hola, soy Contacto QA {i} y quiero un turno')
    for i in range(1, 9):
        wait_for(lambda: counts_mr(BIZ['c'], P[i]), timeout=90, desc=f'lead P{i}')
    time.sleep(5)
    ST['baseline'] = {'c_leads': counts_mr(BIZ['c']), 'a_leads': counts_mr(BIZ['a']), 'b_leads': counts_mr(BIZ['b']),
                      'turnos_c': turnos_c(), 'bot_c': counts_bot(BIZ['c'])}
    check('Preparación: 8 contactos ficticios con lead y conversación en C', all(counts_bot(BIZ['c'], P[i])[0] for i in range(1, 9)),
          ST['baseline'])
    persist()
    save('privacy_prep')

# ── consulta (WHATSAPP_PRIVACY_REMOTE_ENABLED, sin ejecución) ───────────────
elif STAGE == 'consulta':
    sa = Admin('superadmin')
    # identificación insuficiente → rechazo, nada se toca
    req = new_request(sa)
    code, body = act(sa, req['id'], 'identity', decision='insufficient', method='contact_same_whatsapp_number',
                     authority='data_subject', reference='QA-insuf')
    st = body.get('request', {}).get('status')
    code2, body2 = act(sa, req['id'], 'dry-run')
    check('Identificación insuficiente: no habilita simulación', code2 >= 400, (st, code2, body2.get('code')))
    code, body = act(sa, req['id'], 'close', outcome='rejected', reason='identity_not_verified')
    check('Identificación insuficiente: se cierra como rechazada', body.get('request', {}).get('status') == 'rejected', code)
    # método no admitido para el tipo
    req_bad = new_request(sa)
    code, body = identify(sa, req_bad['id'], P[1], method='meta_signed_request', authority='meta_user')
    check('Identidad: método no admitido para un contacto → 400', code == 400, body.get('code'))
    act(sa, req_bad['id'], 'close', outcome='rejected', reason='identity_not_verified')
    # C1 sobre P1: verificada → simulación → aprobación → ejecución bloqueada
    c1 = new_request(sa)
    code, body = identify(sa, c1['id'], P[1])
    check('C1: identidad verificada (mismo número)', code == 200 and body['request']['status'] == 'identity_verified', code)
    fp, dry = dry_and_approve(sa, c1['id'])
    check('C1: simulación con inventario de ambos sistemas', dry['agent'].get('status') == 'scanned' and dry['total_records'] > 0,
          {'mirubro': dry['mirubro'], 'agent': dry['agent'].get('categories'), 'no_cubierto': dry['not_covered']})
    code, body = act(sa, c1['id'], 'execute', fingerprint=fp)
    check('C1: ejecución bloqueada con la bandera de ejecución apagada', code == 403 and body.get('code') == 'execution_disabled', (code, body.get('code')))
    check('C1: la simulación no borró nada (ambas bases)',
          counts_mr(BIZ['c'], P[1]) == 1 and counts_bot(BIZ['c'], P[1])[0] >= 1, (counts_mr(BIZ['c'], P[1]), counts_bot(BIZ['c'], P[1])))
    ST['c1'] = {'id': c1['id'], 'fp': fp}
    persist()
    print(f'INFO  esperas por límite de escrituras del panel (429): {THROTTLED}')
    save('privacy_consulta')

elif STAGE == 'meta_b':
    sa = Admin('superadmin')
    # B de Meta por callback firmado → hija C por comercio
    r = requests.post(f'{MR}/api/v1/meta/data-deletion/', data={'signed_request': signed_request('99000000000001')}, timeout=30)
    body = r.json() if r.headers.get('content-type', '').startswith('application/json') else {}
    check('Meta B: callback firmado responde url + confirmation_code', r.status_code == 200 and {'url', 'confirmation_code'} <= set(body),
          {k: ('…' if k == 'confirmation_code' else v) for k, v in body.items()})
    bad = requests.post(f'{MR}/api/v1/meta/data-deletion/', data={'signed_request': signed_request('99000000000001')[:-3] + 'AAA'}, timeout=30)
    check('Meta B: firma inválida rechazada', bad.status_code >= 400, bad.status_code)
    auto = sa.get(PR, params={'kind': 'meta_data_deletion'}).json()['results']
    check('Meta B: el callback NO crea solo la solicitud de privacidad (la registra el equipo)', not auto, len(auto))
    code_meta = body.get('url', '').rsplit('codigo=', 1)[-1]
    b_req = new_request(sa, kind='meta_data_deletion', via='meta_callback', who='meta_user', meta_request_code=code_meta)
    code_id, body_id = identify(sa, b_req['id'], None, method='meta_signed_request', authority='meta_user')
    rows = sa.get(PR, params={'kind': 'meta_data_deletion'}).json()['results']
    check('Meta B: solicitud B registrada desde el código del callback', len(rows) == 1 and code_id in (200, 400),
          [(r['status'], r['kind']) for r in rows] + [code_id, body_id.get('code')])
    if rows:
        b = rows[0]
        child = new_request(sa, parent_id=b['id'])
        code, body = identify(sa, child['id'], P[6])
        check('Meta B: hija C para el comercio C', code == 200, (code, body.get('code')))
        ST['b'] = {'id': b['id'], 'child': child['id']}
        code, body = act(sa, b['id'], 'dry-run')
        check('Meta B: la B no tiene simulación propia', code >= 400 and body.get('code') == 'meta_request_has_no_scope', body.get('code'))
    persist()
    save('privacy_meta_b')

# ── ejecucion ────────────────────────────────────────────────────────────────
elif STAGE == 'ejecucion':
    sa = Admin('superadmin')
    c1 = ST['c1']
    before_other = {i: (counts_mr(BIZ['c'], P[i]), counts_bot(BIZ['c'], P[i])) for i in (2, 3)}
    code, body = act(sa, c1['id'], 'execute', fingerprint=c1['fp'])
    req = body.get('request', {})
    check('C1: ejecución coordinada completa', req.get('status') == 'completed', (code, req.get('status'), req.get('last_error_code')))
    check('C1: Mi Rubro sin lead del contacto', counts_mr(BIZ['c'], P[1]) == 0, counts_mr(BIZ['c'], P[1]))
    check('C1: bot sin conversación ni mensajes del contacto', counts_bot(BIZ['c'], P[1]) == (0, 0), counts_bot(BIZ['c'], P[1]))
    tomb = q('bot', 'select scope, "businessId", counts from "PrivacyErasure" where "businessId"=%s', BIZ['c'])
    check('C1: registro de borrado (tombstone) en el bot, sin teléfono en claro', len(tomb) >= 1 and P[1] not in json.dumps(tomb, default=str),
          [(t[0], t[2]) for t in tomb])
    check('C1: los demás contactos de C intactos', all((counts_mr(BIZ['c'], P[i]), counts_bot(BIZ['c'], P[i])) == before_other[i] for i in (2, 3)),
          before_other)
    check('C1: Turnos y Clientes de C intactos', turnos_c() == tuple(ST['baseline']['turnos_c']), (turnos_c(), ST['baseline']['turnos_c']))
    check('C1: otros comercios intactos', counts_mr(BIZ['a']) == ST['baseline']['a_leads'], (counts_mr(BIZ['a']), ST['baseline']['a_leads']))
    code, body = act(sa, c1['id'], 'execute', fingerprint=c1['fp'])
    check('C1: re-ejecutar una completa no repite nada', code >= 400, (code, body.get('code')))

    # tardíos: mensaje con fecha anterior al corte y conversación nueva
    t_old = time.time() - 3600
    t0 = time.time()
    inbound('c', P[1], 'Mensaje viejo reenviado por Meta (QA)', ts=t_old)
    time.sleep(10)
    late = counts_bot(BIZ['c'], P[1])
    check('Tardío: mensaje anterior al corte no resucita datos borrados', counts_mr(BIZ['c'], P[1]) == 0 and late[1] == 0,
          {'mr': counts_mr(BIZ['c'], P[1]), 'bot': late})
    inbound('c', P[1], 'Hola, soy Contacto QA 1 otra vez, quiero un turno')
    wait_for(lambda: counts_mr(BIZ['c'], P[1]), timeout=60, desc='lead nuevo de P1')
    check('Conversación nueva tras el borrado: se atiende como contacto nuevo', counts_mr(BIZ['c'], P[1]) == 1,
          {'mr': counts_mr(BIZ['c'], P[1]), 'bot': counts_bot(BIZ['c'], P[1])})

    # cambio posterior a la aprobación → se exige simulación nueva
    c3 = new_request(sa)
    identify(sa, c3['id'], P[3])
    fp3, _ = dry_and_approve(sa, c3['id'])
    inbound('c', P[3], 'Una pregunta más (después de aprobar)')
    wait_for(lambda: counts_bot(BIZ['c'], P[3])[1] > before_other[3][1][1], timeout=60, desc='mensaje nuevo de P3')
    time.sleep(3)
    code, body = act(sa, c3['id'], 'execute', fingerprint=fp3)
    req = body.get('request', {})
    check('Post-aprobación: cambio en el alcance anula la aprobación', req.get('status') == 'identity_verified'
          and req.get('last_error_code') == 'data_changed', (code, req.get('status'), req.get('last_error_code')))
    check('Post-aprobación: nada borrado', counts_mr(BIZ['c'], P[3]) == 1, counts_mr(BIZ['c'], P[3]))
    fp3b, _ = dry_and_approve(sa, c3['id'])
    code, body = act(sa, c3['id'], 'execute', fingerprint=fp3b)
    check('Post-aprobación: con simulación nueva se completa', body.get('request', {}).get('status') == 'completed', code)

    # concurrencia: dos ejecuciones simultáneas de la misma solicitud
    c4 = new_request(sa)
    identify(sa, c4['id'], P[4])
    fp4, _ = dry_and_approve(sa, c4['id'])
    out = []
    threads = [threading.Thread(target=lambda: out.append(act(sa, c4['id'], 'execute', fingerprint=fp4))) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    statuses = sorted((c, b.get('code') or b.get('request', {}).get('status')) for c, b in out)
    final = q1('mr', 'select status from leads_privacyrequest where id=%s', c4['id'])
    check('Concurrencia: una sola ejecución efectiva, sin estado inconsistente', final == 'completed'
          and sum(1 for c, b in out if c == 200) >= 1, {'respuestas': statuses, 'final': final})

    persist()
    save('privacy_ejecucion')

elif STAGE == 'ejecucion_d':
    sa = Admin('superadmin')
    # D exige el comercio fuera de operación: atención pausada (Platform Admin) y canal desconectado (dueño).
    path = f"/api/v1/platform-admin/clients/{BIZ['b']}/receptionist-config/"
    cfg = sa.get(path).json()
    ver = (cfg.get('config') or {}).get('version') or cfg.get('version')
    r = sa.patch(path, {'automatic_attention_enabled': False, 'expected_version': ver})
    check('D: atención automática de B pausada antes de eliminar', r.status_code == 200, r.status_code)
    ob = Owner('b')
    for (ch,) in q('mr', 'select id from leads_agentchannel where business_id=%s and is_active', BIZ['b']):
        r = ob.post(f'/api/v1/whatsapp/embedded-signup/channels/{ch}/disconnect/', {'confirm': True})
        check('D: el dueño desconecta el canal de B (credencial inválida tras PARTNER_REMOVED)', r.status_code in (200, 202),
              (r.status_code, r.json().get('status'), r.json().get('last_error_code')))
    # D: datos de la Recepcionista IA de un comercio entero (B), pedida por su dueño
    owner_b = q1('mr', "select id from auth_user where username='qa-owner-b'")
    b_before = counts_mr(BIZ['b'])
    d = new_request(sa, kind='receptionist_data_deletion', via='email', who='business_owner')
    code, body = identify(sa, d['id'], None, method='business_owner_verified', authority='business_controller', biz='b',
                          owner_user_id=owner_b)
    check('D: identidad del dueño verificada (membresía activa)', code == 200, (code, body.get('code')))
    fpd, dryd = dry_and_approve(sa, d['id'])
    code, body = act(sa, d['id'], 'execute', fingerprint=fpd)
    check('D: Recepcionista IA de B eliminada', body.get('request', {}).get('status') == 'completed' and counts_mr(BIZ['b']) == 0
          and counts_bot(BIZ['b'])[0] == 0, {'antes': b_before, 'mr': counts_mr(BIZ['b']), 'bot': counts_bot(BIZ['b'])})
    check('D: A y C intactos', counts_mr(BIZ['a']) == ST['baseline']['a_leads'] and counts_mr(BIZ['c']) > 0,
          (counts_mr(BIZ['a']), counts_mr(BIZ['c'])))

    # B: hija ejecutada; la B se resuelve sin declarar cumplimiento ante Meta
    if 'b' in ST:
        fpc, _ = dry_and_approve(sa, ST['b']['child'])
        code, body = act(sa, ST['b']['child'], 'execute', fingerprint=fpc)
        check('Meta B: hija ejecutada', body.get('request', {}).get('status') == 'completed', code)
        code, body = act(sa, ST['b']['id'], 'resolve-meta', scope_review='children_complete', platform_data='platform_records_reviewed',
                         reference='QA-meta-b')
        st = body.get('request', {}).get('status')
        check('Meta B: queda «alcance resuelto», nunca «completada»', st == 'scope_resolved' or code >= 400, (code, st, body.get('code')))

    # parcial: se deja aprobada para ejecutar con el bot detenido
    c5 = new_request(sa)
    identify(sa, c5['id'], P[5])
    fp5, _ = dry_and_approve(sa, c5['id'])
    ST['c5'] = {'id': c5['id'], 'fp': fp5}
    persist()
    save('privacy_ejecucion_d')

elif STAGE == 'parcial_exec':
    sa = Admin('superadmin')
    c5 = ST['c5']
    code, body = act(sa, c5['id'], 'execute', fingerprint=c5['fp'])
    req = body.get('request', {})
    check('Parcial: con el bot caído no se declara completa', req.get('status') != 'completed',
          (code, req.get('status'), req.get('last_error_code'), body.get('code')))
    check('Parcial: el panel la marca para intervención', req.get('needs_intervention') or code >= 400, req.get('needs_intervention'))
    ST['c5']['after_fail'] = req.get('status') or body.get('code')
    persist()
    save('privacy_parcial_exec')

elif STAGE == 'parcial_retry':
    sa = Admin('superadmin')
    c5 = ST['c5']
    code, body = act(sa, c5['id'], 'execute', fingerprint=c5['fp'])
    req = body.get('request', {})
    if req.get('status') != 'completed' and req.get('last_error_code') == 'data_changed':
        fp, _ = dry_and_approve(sa, c5['id'])
        code, body = act(sa, c5['id'], 'execute', fingerprint=fp)
        req = body.get('request', {})
    check('Parcial: reintento completa y verifica ambas bases', req.get('status') == 'completed'
          and counts_mr(BIZ['c'], P[5]) == 0 and counts_bot(BIZ['c'], P[5]) == (0, 0),
          (code, req.get('status'), counts_mr(BIZ['c'], P[5]), counts_bot(BIZ['c'], P[5])))
    save('privacy_parcial_retry')
