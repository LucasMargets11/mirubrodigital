"""PROD-14 PR 4.3 — utilidades de las pruebas E2E (corren en el contenedor `driver`,
red interna sin salida; confía solo en la CA de prueba).

Todo pasa por las aplicaciones reales: webhooks firmados como Meta hacia el
bot, API real de Mi Rubro con login real (cookies), simulador de Meta/OpenAI
por su API de control. Las consultas a las bases son solo de verificación.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import uuid

import psycopg
import pyotp
import requests

RT = os.environ.get('QA_RUNTIME', '/runtime')
BOT = 'https://recepcionista.qa.test'
MR = 'https://api.qa.test'
CONTROL = 'http://mock:8081'
SECRETS = dict(l.strip().split('=', 1) for l in open(f'{RT}/secrets.env') if '=' in l and not l.startswith('#'))
WORLD = json.load(open(f'{RT}/world.json')) if os.path.exists(f'{RT}/world.json') else {}
PHONE = {'a': '820000000000001', 'b': '820000000000002', 'c': '820000000000003'}
WABA = {'a': '810000000000001', 'b': '810000000000002', 'c': '810000000000003'}
TOKEN = {'a': 'qa-token-waba-a-0000000000000000000001', 'b': 'qa-token-waba-b-0000000000000000000002',
         'c': 'qa-token-platform-c-00000000000000000003'}
RESULTS: list[dict] = []


def _env(path):
    return dict(l.strip().split('=', 1) for l in open(path) if '=' in l and not l.startswith('#'))


def db(which: str):
    if which == 'mr':
        e = _env(f'{RT}/postgres-mr.env')
        return psycopg.connect(host='mr-postgres', dbname=e['POSTGRES_DB'], user=e['POSTGRES_USER'],
                               password=e['POSTGRES_PASSWORD'], autocommit=True)
    e = _env(f'{RT}/postgres-bot.env')
    return psycopg.connect(host='bot-postgres', dbname=e['POSTGRES_DB'], user=e['POSTGRES_USER'],
                           password=e['POSTGRES_PASSWORD'], autocommit=True)


def q(which: str, sql: str, *params):
    with db(which) as conn:
        return conn.execute(sql, params).fetchall()


def q1(which: str, sql: str, *params):
    rows = q(which, sql, *params)
    return rows[0][0] if rows else None


# ── Meta simulado ────────────────────────────────────────────────────────────

def webhook(payload: dict, *, secret: str | None = None) -> requests.Response:
    raw = json.dumps(payload, separators=(',', ':')).encode()
    sig = hmac.new((secret or SECRETS['QA_APP_SECRET']).encode(), raw, hashlib.sha256).hexdigest()
    return requests.post(f'{BOT}/webhooks/whatsapp', data=raw, timeout=20,
                         headers={'Content-Type': 'application/json', 'X-Hub-Signature-256': f'sha256={sig}'})


def inbound(key_or_phone_id: str, wa_from: str, text: str, *, name='Paciente QA', ts=None) -> tuple[str, requests.Response]:
    phone_id = PHONE.get(key_or_phone_id, key_or_phone_id)
    wamid = 'wamid.QAIN' + uuid.uuid4().hex
    value = {
        'messaging_product': 'whatsapp',
        'metadata': {'display_phone_number': '5491155550000', 'phone_number_id': phone_id},
        'contacts': [{'profile': {'name': name}, 'wa_id': wa_from}],
        'messages': [{'from': wa_from, 'id': wamid, 'timestamp': str(int(ts or time.time())),
                      'type': 'text', 'text': {'body': text}}],
    }
    payload = {'object': 'whatsapp_business_account',
               'entry': [{'id': '0', 'changes': [{'field': 'messages', 'value': value}]}]}
    return wamid, webhook(payload)


def account_update(waba_id: str, event: str = 'PARTNER_REMOVED') -> requests.Response:
    payload = {'object': 'whatsapp_business_account', 'entry': [{'id': waba_id, 'time': int(time.time()), 'changes': [
        {'field': 'account_update', 'value': {'event': event, 'waba_info': {'waba_id': waba_id}}}]}]}
    return webhook(payload)


def control(method: str, path: str, body: dict | None = None):
    r = requests.request(method, f'{CONTROL}{path}', json=body, timeout=10)
    r.raise_for_status()
    return r.json()


def captured(host: str, path_contains: str = '') -> list[dict]:
    return [c for c in control('GET', f'/captured?host={host}')['captured'] if path_contains in c['path']]


def sent_messages(phone_key: str) -> list[dict]:
    return captured('graph.facebook.com', f'/{PHONE.get(phone_key, phone_key)}/messages')


# ── Mi Rubro real ────────────────────────────────────────────────────────────

class Owner:
    def __init__(self, key: str):
        self.key, self.business_id = key, WORLD[key]['business_id']
        self.s = requests.Session()
        r = self.s.post(f'{MR}/api/v1/auth/login/', json={'email': WORLD[key]['owner'],
                                                          'password': SECRETS['QA_OWNER_PASSWORD']}, timeout=90)
        assert r.status_code == 200, (r.status_code, r.text[:200])
        self.s.headers['X-Business-Id'] = str(self.business_id)
        self.s.cookies.set('bid', str(self.business_id))

    def get(self, path, **kw):
        return self.s.get(f'{MR}{path}', timeout=30, **kw)

    def post(self, path, body=None, **kw):
        return self.s.post(f'{MR}{path}', json=body or {}, timeout=30, headers=self._csrf(), **kw)

    def patch(self, path, body=None):
        return self.s.patch(f'{MR}{path}', json=body or {}, timeout=30, headers=self._csrf())

    def _csrf(self):
        token = self.s.cookies.get('csrftoken')
        return {'X-CSRFToken': token, 'Referer': MR + '/'} if token else {'Referer': MR + '/'}


class Admin(Owner):
    # ADMIN-AUTH-01G: escrituras con Origin del panel (como el navegador).
    def _csrf(self):
        return {'Origin': 'http://localhost:13000'}

    def __init__(self, role='superadmin'):
        self.s = requests.Session()
        pw = SECRETS['QA_SUPERADMIN_PASSWORD' if role == 'superadmin' else 'QA_OPERATIONS_PASSWORD']
        r = self.s.post(f'{MR}/api/v1/platform-admin/auth/login/', json={'email': f'qa-{role}@qa.test', 'password': pw},
                        timeout=90)
        assert r.status_code == 200, (r.status_code, r.text[:200])
        body = r.json()
        if body.get('mfa_required'):
            totp = pyotp.TOTP(open(f'{RT}/qa-totp.txt').read().strip())
            # el código TOTP no se acepta dos veces en la misma ventana (anti-replay)
            time.sleep(31 - int(time.time()) % 30)
            r = self.s.post(f'{MR}/api/v1/platform-admin/auth/mfa-verify/',
                            json={'mfa_token': body['mfa_token'], 'otp_code': totp.now()}, timeout=20)
            assert r.status_code == 200, (r.status_code, r.text[:200])


# ── Resultados ───────────────────────────────────────────────────────────────

def wait_for(fn, timeout=40, every=1.0, desc=''):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        last = fn()
        if last:
            return last
        time.sleep(every)
    raise AssertionError(f'timeout esperando: {desc} (último={last!r})')


def check(name: str, ok: bool, detail=''):
    RESULTS.append({'escenario': name, 'ok': bool(ok), 'detalle': str(detail)[:300]})
    print(('OK   ' if ok else 'FALLA') + f' {name}' + (f' — {detail}' if detail else ''), flush=True)
    return ok


def save(name: str):
    os.makedirs(f'{RT}/evidence', exist_ok=True)
    with open(f'{RT}/evidence/{name}.json', 'w') as f:
        json.dump(RESULTS, f, indent=2, ensure_ascii=False)
    bad = [r for r in RESULTS if not r['ok']]
    print(f'== {name}: {len(RESULTS) - len(bad)}/{len(RESULTS)} OK', flush=True)
