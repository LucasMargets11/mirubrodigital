import sys, time, json, uuid
from qa_lib import *
STATE = f'{RT}/webhook_down.json'
if sys.argv[1] == 'down':
    wamid, r = inbound('c', '5491155557041', 'Hola, soy Paciente Caída y quiero un turno')
    check('Webhook caído: el borde responde 5xx (Meta reintenta)', r.status_code >= 500, r.status_code)
    json.dump({'wamid': wamid, 'status': r.status_code}, open(STATE, 'w'))
else:
    s = json.load(open(STATE))
    # reintento de Meta: mismo evento (mismo wamid)
    value = {'messaging_product': 'whatsapp', 'metadata': {'display_phone_number': '5491155550000', 'phone_number_id': PHONE['c']},
             'contacts': [{'profile': {'name': 'Paciente QA'}, 'wa_id': '5491155557041'}],
             'messages': [{'from': '5491155557041', 'id': s['wamid'], 'timestamp': str(int(time.time())), 'type': 'text',
                           'text': {'body': 'Hola, soy Paciente Caída y quiero un turno'}}]}
    r = webhook({'object': 'whatsapp_business_account', 'entry': [{'id': '0', 'changes': [{'field': 'messages', 'value': value}]}]})
    ok = wait_for(lambda: q1('mr', "select count(*) from leads_leadagentstate where phone_e164='+5491155557041'"), timeout=60, desc='lead tras reintento')
    check('Recuperación del webhook: el reintento de Meta se procesa una vez', r.status_code == 200 and ok == 1, (r.status_code, ok))
save('webhook_' + sys.argv[1])
