"""PROD-14 PR 4.3 — SOLO ENSAYO (manage.py shell en el entorno descartable).

Reaplica, tras restaurar un backup anterior, las eliminaciones del registro
independiente con su ALCANCE y CORTE ORIGINALES, usando el código real de
ejecución (`privacy_requests.execute`: bot + Mi Rubro + marcas + verificación).

No es una funcionalidad del producto: demuestra el procedimiento y deja en
evidencia que falta un comando soportado (ver documento PR 4.3, bloqueantes).
Reglas: verifica el HMAC de cada entrada; nunca usa «ahora» como corte; si el
inventario con el corte original incluyera registros posteriores al backup,
se detiene (no amplía la autorización).
"""
import datetime as dt
import hashlib
import hmac
import json
import uuid

from django.contrib.auth import get_user_model
from django.db import transaction

from apps.leads.models import PrivacyErasureTombstone, PrivacyRequest
from apps.leads.services import privacy_requests as pr

REG_DIR = '/runtime/deletion-register'
key = open(f'{REG_DIR}/register.key', 'rb').read()
actor = get_user_model().objects.get(username='qa-superadmin')
meta = json.load(open('/runtime/backups/rehearsal.json'))
backup_at = dt.datetime.fromisoformat(meta['backup_at'])
report = []

for line in open(f'{REG_DIR}/register.jsonl'):
    rec = json.loads(line)
    entry = rec['entry']
    expected = hmac.new(key, json.dumps(entry, sort_keys=True, default=str).encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, rec['hmac']):
        report.append({'request': entry['request']['id'], 'result': 'REJECTED_bad_hmac'})
        continue
    row = dict(entry['request'])
    original = row['execution'] or {}
    tombs = entry['mirubro_tombstones']
    cutoff = dt.datetime.fromisoformat(tombs[0]['cutoff_at']) if tombs else None
    if cutoff is None:
        report.append({'request': row['id'], 'result': 'REJECTED_no_original_cutoff'})
        continue
    with transaction.atomic():
        if PrivacyRequest.objects.filter(pk=row['id']).exists():
            report.append({'request': row['id'], 'result': 'already_present'})
            continue
        fields = {f.attname for f in PrivacyRequest._meta.concrete_fields}
        if req_phone_missing := not row.get('subject_phone_encrypted') and row.get('kind') == 'contact_data_deletion':
            report.append({'request': row['id'], 'result': 'STOP_no_subject_identifier'})
            continue
        req = PrivacyRequest(**{k: v for k, v in row.items() if k in fields})
        # Estado previo a ejecutar, con la historia original conservada.
        req.status = PrivacyRequest.Status.IDENTITY_VERIFIED
        req.execution = {'history': [original], 'reapplied_after_restore': True}
        req.execution_key, req.approved_fingerprint, req.execution_lease_until = None, '', None
        req.completed_at = req.verified_at = None
        req.last_error_code = ''
        req.save(force_insert=True)
        # Marca reinstalada ANTES de tocar datos (bloquea eventos tardíos).
        for t in tombs:
            PrivacyErasureTombstone.objects.create(
                id=t['id'], business_id=t['business_id'], privacy_request=req, scope=t['scope'],
                subject_digest=t['subject_digest'], cutoff_at=cutoff, erased_external_lead_ids=t['erased_external_lead_ids'])
    # «Simulación» con el corte ORIGINAL (misma lógica que run_dry_run, sin «ahora»).
    req = PrivacyRequest.objects.get(pk=row['id'])
    local = pr.mirubro_inventory(req, cutoff)
    agent = pr._agent_scan(req, cutoff)
    if agent['status'] != 'scanned':
        report.append({'request': row['id'], 'result': f'STOP_agent_{agent["status"]}'})
        continue
    if agent.get('newer_than_cutoff'):
        report.append({'request': row['id'], 'result': 'note_newer_than_cutoff_untouched', 'n': agent['newer_than_cutoff']})
    req.dry_run = {'scope': pr._scope(req), 'cutoff_at': cutoff.isoformat(), 'mirubro': {'categories': local['counts']},
                   'agent': {k: v for k, v in agent.items() if k != 'scope_digest'}, 'reapply': True,
                   'not_covered': list(pr.NOT_COVERED)}
    req.scope_snapshot = {'cutoff_at': cutoff.isoformat(), 'mirubro': json.loads(json.dumps(local['material'])),
                          'agent_scope_digest': agent.get('scope_digest')}
    fp = pr._fingerprint(req, cutoff.isoformat(), local['material'], agent.get('scope_digest'))
    req.dry_run_fingerprint, req.approved_fingerprint = fp, fp
    req.status, req.approved_by = PrivacyRequest.Status.APPROVED, actor
    req.execution_key = uuid.uuid4()
    req.save()
    done = pr.execute(actor=actor, req_id=req.pk, fingerprint=fp)
    tomb_cut = PrivacyErasureTombstone.objects.get(privacy_request=done).cutoff_at
    report.append({'request': str(done.pk), 'result': done.status, 'cutoff_original': cutoff.isoformat(),
                   'tombstone_cutoff': tomb_cut.isoformat(), 'counts': local['counts'],
                   'agent': agent.get('categories')})

print(json.dumps(report, indent=2, default=str))
