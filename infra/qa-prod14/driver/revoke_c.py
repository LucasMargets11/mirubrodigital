import time
from qa_lib import *
control('POST', '/revoke', {'token': TOKEN['c']})
t0 = time.time()
inbound('c', '5491155557031', 'Hola, soy Paciente Monitoreo y quiero un turno')
wait_for(lambda: [c for c in sent_messages('c') if c['at'] >= t0 and c['token_revoked']], timeout=60, desc='envío revocado C')
st = wait_for(lambda: (q1('mr', "select w.status from leads_whatsappauthorization w join leads_agentchannel c on c.whatsapp_authorization_id=w.id where c.business_id=%s and c.is_active", WORLD['c']['business_id']) or 'x') != 'active' and 'changed', timeout=90, desc='auth C')
print('auth C:', q1('mr', "select w.status from leads_whatsappauthorization w join leads_agentchannel c on c.whatsapp_authorization_id=w.id where c.business_id=%s and c.is_active", WORLD['c']['business_id']))
