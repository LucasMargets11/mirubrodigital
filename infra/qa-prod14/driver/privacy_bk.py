"""PROD-14 PR 4.3 — Ensayo de backup/restauración con eliminaciones (driver).

  delete   ejecuta (API admin) la eliminación de P7 en C — DESPUÉS del backup
  export   registro independiente de eliminaciones (fuera de la base respaldada)
  check    tras restaurar: los datos borrados reaparecieron (riesgo documentado)
  verify   tras reaplicar: ambos sistemas en cero, marcas con el corte ORIGINAL,
           resto intacto; luego reconexión: evento tardío rechazado, conversación
           nueva aceptada

Registro (`/runtime/deletion-register/register.jsonl`): una línea por ejecución
con la fila de la solicitud (teléfono SOLO cifrado), sus marcas en Mi Rubro y
en el bot, y un HMAC-SHA256 con una clave que NO vive en la base ni en el
backup (`register.key`). Sin la clave no se puede alterar sin que se note; sin
la clave de cifrado de Mi Rubro no se puede leer el teléfono.
"""
import hashlib
import hmac
import json
import os
import sys
import time

from qa_lib import *
from privacy import BIZ, PR, P, act, counts_bot, counts_mr, dry_and_approve, identify, new_request

STAGE = sys.argv[1]
REG_DIR = f'{RT}/deletion-register'
REG = f'{REG_DIR}/register.jsonl'
KEY = f'{REG_DIR}/register.key'
BK = f'{RT}/backups/rehearsal.json'


def sign(entry: dict) -> str:
    key = open(KEY, 'rb').read()
    return hmac.new(key, json.dumps(entry, sort_keys=True, default=str).encode(), hashlib.sha256).hexdigest()


if STAGE == 'delete':
    sa = Admin('superadmin')
    meta = json.load(open(BK))
    req = new_request(sa)
    identify(sa, req['id'], P[7])
    fp, dry = dry_and_approve(sa, req['id'])
    # DISEÑO PROPUESTO (no es el comportamiento actual del producto): capturar el
    # identificador cifrado ANTES de ejecutar, porque al completar Mi Rubro lo
    # descarta (privacy_requests.py: subject_phone_encrypted = '').
    os.makedirs(REG_DIR, exist_ok=True)
    pre = q1('mr', 'select subject_phone_encrypted from leads_privacyrequest where id=%s', req['id'])
    json.dump({'request_id': req['id'], 'subject_phone_encrypted': pre}, open(f'{REG_DIR}/pending-capture.json', 'w'))
    code, body = act(sa, req['id'], 'execute', fingerprint=fp)
    st = body.get('request', {}).get('status')
    check('Backup: eliminación de P7 ejecutada DESPUÉS del backup', st == 'completed' and counts_mr(BIZ['c'], P[7]) == 0, (code, st))
    meta['deletion'] = {'request_id': req['id'], 'cutoff_at': dry['cutoff_at']}
    json.dump(meta, open(BK, 'w'), indent=2)
    save('backup_delete')

elif STAGE == 'export':
    os.makedirs(REG_DIR, exist_ok=True)
    if not os.path.exists(KEY):
        open(KEY, 'wb').write(os.urandom(32))
    meta = json.load(open(BK))
    rows = q('mr', "select row_to_json(r) from leads_privacyrequest r where status in ('completed','partially_completed') "
                   "and execution_started_at > %s", meta['backup_at'])
    n = 0
    with open(REG, 'w') as f:
        for (row,) in rows:
            row.pop('dry_run', None)  # inventario detallado: no hace falta para reaplicar
            cap = f'{REG_DIR}/pending-capture.json'
            captured_pre = json.load(open(cap)) if os.path.exists(cap) else {}
            if not row.get('subject_phone_encrypted') and captured_pre.get('request_id') == row['id']:
                row['subject_phone_encrypted'] = captured_pre['subject_phone_encrypted']  # cifrado, nunca en claro
                row['_captured_before_completion'] = True
            tombs = [t for (t,) in q('mr', 'select row_to_json(t) from leads_privacyerasuretombstone t where privacy_request_id=%s', row['id'])]
            key = (row.get('execution') or {}).get('execution_key') or row.get('execution_key')
            bot = [e for (e,) in q('bot', 'select row_to_json(e) from "PrivacyErasure" e where "businessId"=%s and "cutoffAt"=%s',
                                   row['business_ref'], (tombs[0]['cutoff_at'] if tombs else None))] if tombs else []
            entry = {'v': 1, 'exported_at': time.time(), 'request': row, 'mirubro_tombstones': tombs, 'bot_erasures': bot}
            f.write(json.dumps({'entry': entry, 'hmac': sign(entry)}, default=str) + '\n')
            n += 1
    txt = open(REG).read()
    check('Registro: exportado fuera de la base respaldada', n >= 1, {'entradas': n, 'archivo': REG})
    check('Registro: sin teléfono en claro', P[7] not in txt and P[7][-8:] not in txt, len(txt))
    check('Registro: incluye el identificador CIFRADO capturado antes de completar (diseño propuesto)',
          '_captured_before_completion' in txt, 'sin él no se puede reaplicar una C')
    if os.path.exists(f'{REG_DIR}/pending-capture.json'):
        os.remove(f'{REG_DIR}/pending-capture.json')
    save('backup_export')

elif STAGE == 'check':
    check('Restauración: el backup anterior trae de vuelta los datos de P7 (riesgo esperado)',
          counts_mr(BIZ['c'], P[7]) == 1 and counts_bot(BIZ['c'], P[7])[0] >= 1,
          {'mr': counts_mr(BIZ['c'], P[7]), 'bot': counts_bot(BIZ['c'], P[7])})
    meta = json.load(open(BK))
    gone = q1('mr', 'select count(*) from leads_privacyrequest where id=%s', meta['deletion']['request_id'])
    check('Restauración: la base restaurada ya no tiene la solicitud (por eso hace falta el registro)', gone == 0, gone)
    save('backup_check')

elif STAGE == 'verify':
    meta = json.load(open(BK))
    cutoff = meta['deletion']['cutoff_at']
    check('Reaplicación: Mi Rubro sin datos de P7', counts_mr(BIZ['c'], P[7]) == 0, counts_mr(BIZ['c'], P[7]))
    check('Reaplicación: bot sin datos de P7', counts_bot(BIZ['c'], P[7]) == (0, 0), counts_bot(BIZ['c'], P[7]))
    t = q('mr', 'select cutoff_at from leads_privacyerasuretombstone where privacy_request_id=%s', meta['deletion']['request_id'])
    same = bool(t) and abs(t[0][0].timestamp() - __import__('datetime').datetime.fromisoformat(cutoff).timestamp()) < 0.001
    check('Reaplicación: marca de Mi Rubro con el corte ORIGINAL (no ampliado)', same, (t, cutoff))
    b = q('bot', 'select "cutoffAt" from "PrivacyErasure" where "businessId"=%s order by "executedAt" desc limit 1', BIZ['c'])
    check('Reaplicación: marca del bot con el corte ORIGINAL', bool(b) and abs(b[0][0].timestamp() -
          __import__('datetime').datetime.fromisoformat(cutoff).timestamp()) < 0.001, (b, cutoff))
    others = {i: counts_mr(BIZ['c'], P[i]) for i in (2, 8)}
    check('Reaplicación: otros contactos intactos', all(v == 1 for v in others.values()), others)
    # reconexión: recién ahora vuelve a entrar tráfico
    inbound('c', P[7], 'Mensaje tardío anterior al corte (QA)', ts=time.time() - 7200)
    time.sleep(10)
    check('Reconexión: evento tardío anterior al corte no resucita a P7', counts_mr(BIZ['c'], P[7]) == 0, counts_mr(BIZ['c'], P[7]))
    inbound('c', P[7], 'Hola, soy Contacto QA 7, escribo de nuevo')
    wait_for(lambda: counts_mr(BIZ['c'], P[7]), timeout=60, desc='lead nuevo P7')
    check('Reconexión: conversación nueva posterior aceptada', counts_mr(BIZ['c'], P[7]) == 1, counts_mr(BIZ['c'], P[7]))
    save('backup_verify')
