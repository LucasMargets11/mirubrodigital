"""PROD-14 PR 4.3 — Contenido enviado al proveedor de IA (simulado).

Revisa cada request capturado por el simulador en /v1/responses: `store:false`,
sin teléfonos ni identificadores internos, y salida compatible con turnos,
leads y derivación. No hay llamadas reales al proveedor (red sin salida).
"""
import json
import re

from qa_lib import *

calls = captured('api.openai.com', '/v1/responses')
check('Payload: hubo llamadas al modelo simulado para revisar', len(calls) > 0, len(calls))
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', re.I)
PHONE = re.compile(r'(?<!\d)(?:\+?54\s?9?\s?)?(?:11|2\d{2,3})\s?\d{4}[\s-]?\d{4}(?!\d)')
wa_ids = {r[0] for r in q('bot', 'select distinct "phoneNumber" from "Conversation"')}
internal = {str(r[0]) for r in q('mr', 'select id from leads_lead')} | {str(r[0]) for r in q('bot', 'select id from "Conversation"')}
internal |= {r[0] for r in q('mr', "select external_conversation_id from leads_leadagentstate where external_conversation_id<>''")}

problems = {'store': 0, 'phone': 0, 'internal_id': 0, 'uuid': 0, 'metadata_ids': 0}
for c in calls:
    body = c['body']
    text = json.dumps(body, ensure_ascii=False)
    if body.get('store') is not False:
        problems['store'] += 1
    if any(w in text for w in wa_ids) or PHONE.search(json.dumps(body.get('input'), ensure_ascii=False)):
        problems['phone'] += 1
    if any(i and i in text for i in internal):
        problems['internal_id'] += 1
    if UUID.search(text):
        problems['uuid'] += 1
    md = body.get('metadata') or {}
    if any(k for k in md if 'phone' in k or 'lead' in k or 'business' in k):
        problems['metadata_ids'] += 1
check('Payload: store:false en todas las llamadas', problems['store'] == 0, problems['store'])
check('Payload: sin teléfono del contacto (ni wa_id ni formato telefónico)', problems['phone'] == 0, problems['phone'])
check('Payload: sin ids internos (lead, conversación, external_conversation_id)', problems['internal_id'] == 0, problems['internal_id'])
check('Payload: sin UUID de ningún tipo', problems['uuid'] == 0, problems['uuid'])
keys = sorted({k for c in calls for k in c['body']})
check('Payload: campos de primer nivel enviados', True, keys)
fmt = [((c['body'].get('text') or {}).get('format') or {}).get('type') for c in calls]
check('Payload: salida estructurada (json_schema) para turnos/leads/derivación', all(f == 'json_schema' for f in fmt), sorted(set(map(str, fmt))))
save('openai_payload')
