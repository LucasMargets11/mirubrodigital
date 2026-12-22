"""Reintento tardío de Meta: mismo wamid de un mensaje ya eliminado."""
import json, time, uuid
from qa_lib import *
from privacy import BIZ, act, counts_bot, counts_mr, dry_and_approve, identify, new_request

P9 = '5491155556009'
wamid = 'wamid.QAREPLAY' + uuid.uuid4().hex
value = {'messaging_product': 'whatsapp', 'metadata': {'display_phone_number': '5491155550000', 'phone_number_id': PHONE['c']},
         'contacts': [{'profile': {'name': 'Paciente QA'}, 'wa_id': P9}],
         'messages': [{'from': P9, 'id': wamid, 'timestamp': str(int(time.time())), 'type': 'text',
                       'text': {'body': 'Hola, soy Contacto QA 9, dato a eliminar'}}]}
payload = {'object': 'whatsapp_business_account', 'entry': [{'id': '0', 'changes': [{'field': 'messages', 'value': value}]}]}
r = webhook(payload)
wait_for(lambda: counts_mr(BIZ['c'], P9), timeout=60, desc='lead P9')
time.sleep(5)
r2 = webhook(payload)
time.sleep(5)
check('Duplicado antes del borrado: el mismo wamid no se procesa dos veces', counts_bot(BIZ['c'], P9)[1] == 2, counts_bot(BIZ['c'], P9))
sa = Admin('superadmin')
req = new_request(sa)
identify(sa, req['id'], P9)
fp, _ = dry_and_approve(sa, req['id'])
code, body = act(sa, req['id'], 'execute', fingerprint=fp)
check('P9 eliminado en ambos sistemas', body.get('request', {}).get('status') == 'completed' and counts_bot(BIZ['c'], P9) == (0, 0), counts_bot(BIZ['c'], P9))
r3 = webhook(payload)   # Meta reintenta el MISMO evento después del borrado
time.sleep(12)
after = {'mr': counts_mr(BIZ['c'], P9), 'bot': counts_bot(BIZ['c'], P9),
         'texto_en_bot': q1('bot', 'select count(*) from "Message" where text like %s', '%dato a eliminar%')}
check('Reintento tardío (mismo wamid) tras el borrado: no recrea el contenido eliminado',
      after['texto_en_bot'] == 0 and after['mr'] == 0, after)
save('privacy_replay')
