"""PROD-14 PR 4.3 — Simulador de Graph API de Meta y de la API de OpenAI.

SOLO PARA EL ENTORNO DESCARTABLE `infra/qa-prod14`. No es Meta ni OpenAI: un
resultado verde acá NO valida el comportamiento real de ninguno de los dos.

- Escucha HTTP plano en :8080; el `edge` (nginx) termina TLS con la CA de
  prueba para `graph.facebook.com` y `api.openai.com` y reenvía con el header
  `Host` original. Dentro de la red interna esos nombres resuelven al edge, no
  a Internet (la red no tiene salida).
- Estado en memoria; datos 100 % ficticios (WABA/números de prueba, tokens
  `qa-token-*`). Ningún valor real.
- Captura cada pedido (método, host, ruta, query, cuerpo JSON) para que las
  pruebas verifiquen, por ejemplo, `store:false` y la ausencia del teléfono en
  lo que recibiría OpenAI. La captura vive en memoria del contenedor.
- API de control en :8081 (solo red interna):
    GET  /captured?host=api.openai.com     pedidos capturados
    POST /reset                            vacía capturas
    POST /revoke   {"token": "..."}        el token pasa a error 190
    POST /fail     {"path_contains": "...", "status": 503, "times": 1}
    GET  /state                            WABA, números, suscripciones

Escenarios de `code` (Embedded Signup): ver CODES.
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

APP_ID = '900000000000001'          # app de prueba (ficticia)
LOCK = threading.Lock()

# WABA y números ficticios. A y B: Embedded Signup; C: plataforma (vinculación asistida).
WABAS = {
    '810000000000001': {'phones': ['820000000000001'], 'token': 'qa-token-waba-a-0000000000000000000001'},
    '810000000000002': {'phones': ['820000000000002'], 'token': 'qa-token-waba-b-0000000000000000000002'},
    '810000000000003': {'phones': ['820000000000003', '820000000000004'],
                        'token': 'qa-token-platform-c-00000000000000000003'},
}
PHONES = {
    '820000000000001': {'display': '+54 9 11 5555-0001', 'name': 'Comercio A QA', 'waba': '810000000000001'},
    '820000000000002': {'display': '+54 9 11 5555-0002', 'name': 'Comercio B QA', 'waba': '810000000000002'},
    '820000000000003': {'display': '+54 9 11 5555-0003', 'name': 'Comercio C QA', 'waba': '810000000000003'},
    '820000000000004': {'display': '+54 9 11 5555-0004', 'name': 'Plataforma QA 2', 'waba': '810000000000003'},
}
# code de Embedded Signup → WABA cuyo token se entrega. «expired» simula el rechazo de Meta.
CODES = {
    'qa-code-waba-a-' + 'x' * 20: '810000000000001',
    'qa-code-waba-b-' + 'x' * 20: '810000000000002',
    'qa-code-waba-a-again-' + 'x' * 14: '810000000000001',
    'qa-code-waba-a-third-' + 'x' * 14: '810000000000001',
    'qa-code-waba-a-fourth' + 'x' * 14: '810000000000001',
    'qa-code-waba-a-fifth-' + 'x' * 14: '810000000000001',
}
SUBSCRIBED: set[str] = set()
REVOKED: set[str] = set()
FAILS: list[dict] = []
CAPTURED: list[dict] = []
MAX_CAPTURED = 5000


def _token_waba(token: str) -> str | None:
    for waba, data in WABAS.items():
        if data['token'] == token:
            return waba
    return None


def _graph_error(code: int, message: str, status: int = 400, subcode: int | None = None) -> tuple[int, dict]:
    error = {'message': message, 'type': 'OAuthException', 'code': code, 'fbtrace_id': 'QA' + uuid.uuid4().hex[:10]}
    if subcode is not None:
        error['error_subcode'] = subcode
    return status, {'error': error}


# ── OpenAI (Responses API) ───────────────────────────────────────────────────

def _last_patient_text(body: dict) -> str:
    """Último texto del paciente en `input` (cadena o lista de mensajes)."""
    items = body.get('input')
    if isinstance(items, str):
        # El bot arma un solo texto (contexto del comercio + instrucciones +
        # «Mensaje actual de la persona:»). Solo cuenta ese mensaje: el resto
        # menciona «recepción» y dispararía una derivación falsa.
        m = re.search(r'Mensaje actual de la persona:\n(.*?)(?:\n\n|\nDatos actuales|\nPrimer contacto|\nInstrucci|$)',
                      items, re.S)
        return m.group(1) if m else ''
    text = ''
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict) or item.get('role') != 'user':
                continue
            content = item.get('content')
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = ' '.join(c.get('text', '') for c in content if isinstance(c, dict))
    return text


def _agent_reply(text: str) -> dict:
    t = text.lower()
    name = None
    m = re.search(r'(?:soy|me llamo)\s+([a-záéíóúñ]+(?:\s+[a-záéíóúñ]+)?)', t)
    if m:
        name = m.group(1).title()
    handoff = any(k in t for k in ('humano', 'persona', 'recepción', 'recepcion', 'urgente'))
    turno = 'turno' in t
    reason = 'Consulta QA' if turno or handoff else None
    return {
        'reply_to_patient': 'Gracias, te comunico con recepción.' if handoff else 'Hola, soy la recepcionista virtual (QA).',
        'intent': 'ASK_HUMAN' if handoff else ('ASK_TURN' if turno else 'GREETING'),
        'urgency': 'urgente' in t,
        'handoff_required': handoff,
        'collected_data': {'name': name, 'reason': reason, 'preferred_time': 'mañana' if 'mañana' in t else None},
        'internal_summary': 'Resumen QA sin datos personales.' if (turno or handoff) else None,
        'lead_ready': bool(name and (turno or handoff)),
        'missing_fields': [] if name else ['name'],
        'handoff_summary': 'Pide hablar con recepción (QA).' if handoff else None,
        'asks_for_name': not name,
    }


def _openai_response(body: dict) -> tuple[int, dict]:
    reply = json.dumps(_agent_reply(_last_patient_text(body)), ensure_ascii=False)
    rid = 'resp_qa_' + uuid.uuid4().hex
    return 200, {
        'id': rid, 'object': 'response', 'created_at': int(time.time()), 'status': 'completed',
        'model': body.get('model', 'gpt-4.1-mini'), 'store': body.get('store', True),
        'output': [{
            'id': 'msg_qa_' + uuid.uuid4().hex, 'type': 'message', 'role': 'assistant', 'status': 'completed',
            'content': [{'type': 'output_text', 'text': reply, 'annotations': []}],
        }],
        'usage': {'input_tokens': 900, 'output_tokens': 120, 'total_tokens': 1020,
                  'input_tokens_details': {'cached_tokens': 0}, 'output_tokens_details': {'reasoning_tokens': 0}},
        'error': None, 'incomplete_details': None,
    }


# ── Graph API ────────────────────────────────────────────────────────────────

def _graph(method: str, path: str, query: dict, body: dict, bearer: str | None) -> tuple[int, dict]:
    parts = [p for p in path.split('/') if p]
    if parts and re.fullmatch(r'v[0-9]+\.[0-9]', parts[0]):
        parts = parts[1:]
    q = {k: v[0] for k, v in query.items()}
    token = bearer or q.get('access_token')

    if parts == ['oauth', 'access_token']:
        if q.get('client_id') != APP_ID:
            return _graph_error(101, 'Error validating application.')
        waba = CODES.get(q.get('code', ''))
        if not waba:
            return _graph_error(100, 'Invalid verification code format.', subcode=36007)
        return 200, {'access_token': WABAS[waba]['token'], 'token_type': 'bearer'}

    if parts == ['debug_token']:
        input_token = q.get('input_token', '')
        waba = _token_waba(input_token)
        if not waba or input_token in REVOKED:
            return 200, {'data': {'is_valid': False, 'app_id': APP_ID,
                                  'error': {'code': 190, 'message': 'Invalid OAuth access token.'}}}
        granular = [{'scope': s, 'target_ids': [waba]}
                    for s in ('whatsapp_business_management', 'whatsapp_business_messaging')]
        return 200, {'data': {'is_valid': True, 'app_id': APP_ID, 'type': 'SYSTEM_USER', 'expires_at': 0,
                              'scopes': ['whatsapp_business_management', 'whatsapp_business_messaging'],
                              'granular_scopes': granular}}

    if not token or _token_waba(token) is None:
        return _graph_error(190, 'Invalid OAuth access token.', status=401)
    if token in REVOKED:
        return _graph_error(190, 'Error validating access token: the session has been invalidated.', status=401, subcode=460)
    token_waba = _token_waba(token)

    if len(parts) == 2 and parts[0] in WABAS:
        waba = parts[0]
        if waba != token_waba:
            return _graph_error(200, 'Permissions error', status=403)
        if parts[1] == 'phone_numbers':
            return 200, {'data': [{'id': p, 'display_phone_number': PHONES[p]['display'],
                                   'verified_name': PHONES[p]['name'], 'code_verification_status': 'VERIFIED',
                                   'quality_rating': 'GREEN', 'platform_type': 'CLOUD_API'}
                                  for p in WABAS[waba]['phones']]}
        if parts[1] == 'subscribed_apps':
            if method == 'POST':
                SUBSCRIBED.add(waba)
                return 200, {'success': True}
            if method == 'DELETE':
                SUBSCRIBED.discard(waba)
                return 200, {'success': True}
            rows = [{'whatsapp_business_api_data': {'id': APP_ID, 'name': 'App QA'}}] if waba in SUBSCRIBED else []
            return 200, {'data': rows}

    if parts and parts[0] in PHONES:
        phone = parts[0]
        if PHONES[phone]['waba'] != token_waba:
            return _graph_error(100, 'Unsupported get request.', subcode=33)
        if len(parts) == 1:
            return 200, {'id': phone, 'status': 'CONNECTED', 'platform_type': 'CLOUD_API',
                         'code_verification_status': 'VERIFIED', 'is_on_biz_app': False,
                         'display_phone_number': PHONES[phone]['display'], 'verified_name': PHONES[phone]['name'],
                         'quality_rating': 'GREEN'}
        if parts[1] == 'register' and method == 'POST':
            return 200, {'success': True}
        if parts[1] == 'messages' and method == 'POST':
            to = str(body.get('to', ''))
            return 200, {'messaging_product': 'whatsapp', 'contacts': [{'input': to, 'wa_id': to}],
                         'messages': [{'id': 'wamid.QA' + uuid.uuid4().hex}]}
    return _graph_error(100, 'Unknown path components', status=400)


def _injected_failure(path: str) -> int | None:
    with LOCK:
        for rule in FAILS:
            if rule['path_contains'] in path and rule['times'] > 0:
                rule['times'] -= 1
                return rule['status']
    return None


class MockHandler(BaseHTTPRequestHandler):
    server_version = 'qa-mock/1'

    def log_message(self, fmt, *args):  # solo método y ruta, nunca cuerpos
        print('mock %s %s' % (self.command, urlsplit(self.path).path), flush=True)

    def _body(self) -> tuple[bytes, dict]:
        raw = self.rfile.read(int(self.headers.get('Content-Length') or 0))
        try:
            return raw, (json.loads(raw) if raw else {})
        except ValueError:
            return raw, {}

    def _send(self, status: int, payload: dict):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self):
        host = (self.headers.get('Host') or '').split(':')[0]
        split = urlsplit(self.path)
        raw, body = self._body()
        auth = self.headers.get('Authorization') or ''
        bearer = auth[7:] if auth.lower().startswith('bearer ') else None
        with LOCK:
            # token_waba: WABA a la que pertenece el bearer usado (el token no se guarda).
            CAPTURED.append({'at': time.time(), 'method': self.command, 'host': host, 'path': split.path,
                             'query': split.query, 'body': body,
                             'token_waba': _token_waba(bearer) if bearer else None,
                             'token_revoked': bool(bearer and bearer in REVOKED)})
            del CAPTURED[:-MAX_CAPTURED]
        status = _injected_failure(split.path)
        if status:
            return self._send(status, {'error': {'message': 'QA injected failure', 'code': 2}})
        if host == 'api.openai.com' and split.path == '/v1/responses' and self.command == 'POST':
            return self._send(*_openai_response(body))
        if host == 'graph.facebook.com':
            return self._send(*_graph(self.command, split.path, parse_qs(split.query), body, bearer))
        return self._send(404, {'error': {'message': 'unknown host or path (QA mock)'}})

    do_GET = do_POST = do_DELETE = do_PUT = _handle


class ControlHandler(MockHandler):
    def _handle(self):
        split = urlsplit(self.path)
        _, body = self._body()
        q = {k: v[0] for k, v in parse_qs(split.query).items()}
        with LOCK:
            if split.path == '/captured':
                rows = [c for c in CAPTURED if not q.get('host') or c['host'] == q['host']]
                return self._send(200, {'captured': rows})
            if split.path == '/reset' and self.command == 'POST':
                CAPTURED.clear()
                FAILS.clear()
                REVOKED.clear()
                return self._send(200, {'ok': True})
            if split.path == '/revoke' and self.command == 'POST':
                REVOKED.add(body.get('token', ''))
                return self._send(200, {'ok': True})
            if split.path == '/unrevoke' and self.command == 'POST':
                REVOKED.discard(body.get('token', ''))
                return self._send(200, {'ok': True})
            if split.path == '/fail' and self.command == 'POST':
                FAILS.append({'path_contains': body['path_contains'], 'status': int(body.get('status', 503)),
                              'times': int(body.get('times', 1))})
                return self._send(200, {'ok': True})
            if split.path == '/state':
                return self._send(200, {'subscribed': sorted(SUBSCRIBED), 'revoked': len(REVOKED),
                                        'wabas': {w: d['phones'] for w, d in WABAS.items()}})
        return self._send(404, {'error': 'unknown control path'})

    do_GET = do_POST = _handle


if __name__ == '__main__':
    threading.Thread(target=ThreadingHTTPServer(('0.0.0.0', 8081), ControlHandler).serve_forever, daemon=True).start()
    print('qa-mock listening :8080 (mock) and :8081 (control)', flush=True)
    ThreadingHTTPServer(('0.0.0.0', 8080), MockHandler).serve_forever()
