"""PROD-14 PR 4.2 — solicitudes de privacidad y eliminación coordinada.

Datos 100 % sintéticos, PostgreSQL descartable y un agente SIMULADO (ninguna
llamada real al bot, a Meta ni al proveedor de IA). Cubre:
- aislamiento entre comercios (mismo paciente en dos comercios, otro contacto
  en el mismo comercio);
- identidad no verificable, métodos no admitidos, dueño no verificado,
  referencias con datos personales;
- solicitudes duplicadas y acceso no autorizado;
- simulación sin efectos destructivos ni contenido;
- ejecución sobre datos sintéticos, verificación y marca anti-recreación;
- fallas parciales entre sistemas, reintentos e idempotencia;
- eventos tardíos del agente;
- protección de módulos ajenos (clientes);
- auditoría sin teléfonos ni contenido;
- imposibilidad de declarar «completada» sin verificación;
- banderas apagadas por defecto.
"""
from __future__ import annotations

import hashlib
import json
import threading
import uuid
from unittest import mock

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import AccessAuditLog, Membership
from apps.customers.models import Customer
from apps.leads import privacy_client as pc
from apps.leads.models import (
    Lead, LeadAgentMessage, LeadNote, LeadStaffMessage, MetaDataDeletionRequest, PrivacyErasureTombstone,
    PrivacyRequest,
)
from apps.leads.services import privacy_requests as pr
from apps.leads.whatsapp_operations_views import WhatsAppOpsThrottle

from .agent_client import bump, make_payload, signed_put
from .factories import TEST_KEY, make_business, make_channel, make_credential, make_instance
from .test_whatsapp_operations_pr4_1 import admin

API = '/api/v1/platform-admin/whatsapp/privacy-requests/'
PATIENT = '+5491155550101'
OTHER = '+5491155550202'
TEXT = 'Texto ficticio con un síntoma inventado'
BASE = dict(
    AGENT_INTEGRATION_ENABLED=True, AGENT_SECRET_ENCRYPTION_KEY=TEST_KEY,
    AGENT_TAKEOVER_BASE_URL='https://agent.invalid', AGENT_TAKEOVER_KEY_ID='privacy-test',
    AGENT_TAKEOVER_SECRET='privacy-test-secret-0123456789',
)
REMOTE = dict(BASE, WHATSAPP_PRIVACY_REMOTE_ENABLED=True)
EXECUTE = dict(REMOTE, WHATSAPP_PRIVACY_DELETION_EXECUTION_ENABLED=True)


class FakeResponse:
    def __init__(self, status: int, body: dict):
        self.status_code = status
        self.content = json.dumps(body).encode()


class FakeAgent:
    """El agente simulado: mensajes por (comercio, teléfono) y una «identidad»
    por clave (`ident`) que cambia la huella sin cambiar cantidades. Reproduce
    el contrato del agente real: huella de identidad en la simulación,
    ejecución ligada a la huella aprobada (409 `data_changed`), clave ligada
    al alcance (409 `execution_key_conflict`) e idempotencia (`duplicate`).
    Registra modo y execution_key de cada llamada, nunca el teléfono."""

    def __init__(self):
        self.data: dict[tuple[int, str], int] = {}
        self.ident: dict[tuple[int, str], str] = {}
        self.newer = 0
        self.fail_execute: int | None = None
        self.fail_scan: int | None = None
        self.calls: list[tuple[str, str]] = []
        self.applied: dict[str, tuple] = {}
        self.before_execute = None

    def _match(self, body):
        return [k for k in self.data if k[0] == body['business_id']
                and (body['scope'] == 'business' or k[1] == body.get('phone_e164'))]

    def _counts(self, keys):
        messages = sum(self.data[k] for k in keys)
        return {c: 0 for c in pc.AGENT_CATEGORIES} | {
            'messages': messages, 'conversations': sum(1 for k in keys if self.data[k]),
            'leads': sum(1 for k in keys if self.data[k]),
        }

    def _digest(self, keys):
        rows = sorted([k[0], k[1], self.data[k], self.ident.get(k, '')] for k in keys if self.data[k])
        return hashlib.sha256(json.dumps(rows).encode()).hexdigest()

    def request(self, method, url, data=None, headers=None, timeout=None, allow_redirects=None):
        assert headers['X-Mirubro-Signature'] and url.endswith(pc.PATH)
        body = json.loads(data)
        self.calls.append((body['mode'], body['execution_key']))
        keys = self._match(body)
        if body['mode'] == 'dry_run':
            if self.fail_scan:
                return FakeResponse(self.fail_scan, {'ok': False, 'error': {'code': 'x'}})
            return FakeResponse(200, {'ok': True, 'mode': 'dry_run', 'result': 'scanned',
                                      'counts': self._counts(keys), 'newer_than_cutoff': self.newer,
                                      'scope_digest': self._digest(keys)})
        if self.before_execute:
            self.before_execute()
        if self.fail_execute:
            return FakeResponse(self.fail_execute, {'ok': False, 'error': {'code': 'server_error'}})
        bound = (body['business_id'], body['scope'], body.get('phone_e164'), body['cutoff_at'],
                 body['expected_scope_digest'])
        if body['execution_key'] in self.applied:
            if self.applied[body['execution_key']] != bound:
                return FakeResponse(409, {'ok': False, 'error': {'code': 'execution_key_conflict'}})
            return FakeResponse(200, {'ok': True, 'mode': 'execute', 'result': 'duplicate',
                                      'counts': self._counts([]), 'newer_than_cutoff': 0})
        if self.newer or self._digest(keys) != body['expected_scope_digest']:
            return FakeResponse(409, {'ok': False, 'error': {'code': 'data_changed'}})
        counts = self._counts(keys)
        for k in keys:
            self.data[k] = 0
        self.applied[body['execution_key']] = bound
        return FakeResponse(200, {'ok': True, 'mode': 'execute', 'result': 'erased', 'counts': counts,
                                  'newer_than_cutoff': 0})


class _WorldMixin:
    def setUp(self):
        self.instance = make_instance(f'agent-{uuid.uuid4().hex[:8]}')
        self.credential = make_credential(self.instance, key_id=f'key-{uuid.uuid4().hex[:8]}')
        self.biz_a = make_business(f'a-{uuid.uuid4().hex[:6]}')
        self.biz_b = make_business(f'b-{uuid.uuid4().hex[:6]}')
        self.channel_a = make_channel(self.instance, self.biz_a, phone_number_id='1111111111')
        self.channel_b = make_channel(self.instance, self.biz_b, phone_number_id='2222222222')
        self.agent = FakeAgent()
        patcher = mock.patch('apps.leads.privacy_client.requests.request', side_effect=self.agent.request)
        patcher.start()
        self.addCleanup(patcher.stop)
        throttle = mock.patch.object(WhatsAppOpsThrottle, 'allow_request', return_value=True)
        throttle.start()
        self.addCleanup(throttle.stop)
        self.sa, self.sa_user = admin('superadmin')
        self.op, self.op_user = admin('operations')
        self.client = APIClient()
        self.target = self.sync(self.biz_a, self.channel_a, PATIENT, conv='a')  # el contacto a eliminar
        self.same_patient_b = self.sync(self.biz_b, self.channel_b, PATIENT, conv='b')
        self.other_contact_a = self.sync(self.biz_a, self.channel_a, OTHER, conv='c')
        self.agent.data = {(self.biz_a.pk, PATIENT): 4, (self.biz_b.pk, PATIENT): 3, (self.biz_a.pk, OTHER): 2}

    def payload(self, business, channel, phone, conv, external_lead_id=None, **overrides):
        data = make_payload(
            external_lead_id=external_lead_id,
            agent_instance_id=self.instance.external_id, business_id=business.pk,
            phone_number_id=channel.phone_number_id, phone_e164=phone,
            external_conversation_id=f'wac1_{conv * 32}'[:37],
            messages=[
                {'external_message_id': f'{conv}-1', 'role': 'user', 'sender': 'patient', 'text': TEXT,
                 'sent_at': '2026-10-04T12:00:00.000000Z', 'status': None},
                {'external_message_id': f'{conv}-2', 'role': 'assistant', 'sender': 'bot', 'text': 'Respuesta',
                 'sent_at': '2026-10-04T12:01:00.000000Z', 'status': 'sent'},
            ],
        )
        data.update(overrides)
        return data

    def sync(self, business, channel, phone, conv, payload=None):
        payload = payload or self.payload(business, channel, phone, conv)
        with override_settings(**BASE):
            response = signed_put(self.client, payload, key_id=self.credential.key_id)
        self.assertIn(response.status_code, (200, 201), response.content)
        lead = Lead.objects.get(agent_state__external_lead_id=payload['external_lead_id'])
        lead.sync_payload = payload
        return lead

    # ── API helpers ──
    def post(self, path='', body=None, client=None):
        return (client or self.sa).post(f'{API}{path}', {**(body or {}), 'confirm': True}, format='json')

    def create(self, kind='contact_data_deletion', **extra):
        response = self.post(body={'kind': kind, 'received_via': 'email', 'requester_type': 'contact', **extra})
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()['request']['id']

    def verify(self, rid, *, business=None, phone=PATIENT, method='contact_same_whatsapp_number',
               authority='data_subject', **extra):
        body = {'decision': 'verified', 'method': method, 'authority': authority, 'reference': 'TICKET-1042',
                'business_id': (business or self.biz_a).pk, **extra}
        if phone:
            body['phone_e164'] = phone
        return self.post(f'{rid}/identity/', body)

    def ready(self, **verify):
        rid = self.create()
        self.assertEqual(self.verify(rid, **verify).status_code, 200)
        response = self.post(f'{rid}/dry-run/')
        self.assertEqual(response.status_code, 200, response.content)
        return rid, response.json()['request']

    def approved(self):
        rid, req = self.ready()
        response = self.post(f'{rid}/approve/', {'fingerprint': req['dry_run_fingerprint']})
        self.assertEqual(response.status_code, 200, response.content)
        return rid, response.json()['request']

    def assertNoPersonalData(self, *payloads):
        for payload in payloads:
            text = json.dumps(payload, ensure_ascii=False, default=str)
            for forbidden in (PATIENT, OTHER, PATIENT[1:], TEXT, 'Ana Pérez', 'Dolor de muela'):
                self.assertNotIn(forbidden, text)


class _World(_WorldMixin, TestCase):
    pass


# ── Banderas apagadas ────────────────────────────────────────────────────────

@override_settings(**BASE)
class FlagsOffTests(_World):
    def test_remote_off_leaves_agent_unchecked_and_blocks_approval(self):
        rid, req = self.ready()
        self.assertEqual(req['dry_run']['agent']['status'], 'not_checked')
        self.assertIn('agent_not_checked', [i['code'] for i in req['dry_run']['impediments']])
        self.assertFalse(req['operations']['approve'])
        response = self.post(f'{rid}/approve/', {'fingerprint': req['dry_run_fingerprint']})
        self.assertEqual(response.json()['code'], 'impediments_present')
        self.assertEqual(self.agent.calls, [])  # ninguna llamada al agente

    def test_execution_flag_off_is_403_and_deletes_nothing(self):
        with override_settings(**REMOTE):
            rid, req = self.approved()
        with override_settings(**REMOTE):
            response = self.post(f'{rid}/execute/', {'fingerprint': req['approved_fingerprint']})
        self.assertEqual((response.status_code, response.json()['code']), (403, 'execution_disabled'))
        self.assertTrue(Lead.objects.filter(pk=self.target.pk).exists())
        self.assertFalse(any(mode == 'execute' for mode, _ in self.agent.calls))
        self.assertEqual(PrivacyRequest.objects.get(pk=rid).status, 'approved')

    def test_settings_default_off(self):
        from django.conf import settings as s

        self.assertFalse(getattr(s, 'WHATSAPP_PRIVACY_REMOTE_ENABLED'))
        self.assertFalse(getattr(s, 'WHATSAPP_PRIVACY_DELETION_EXECUTION_ENABLED'))


# ── Permisos y exposición ────────────────────────────────────────────────────

@override_settings(**REMOTE)
class AccessTests(_World):
    def test_reads_for_superadmin_and_operations_writes_superadmin_only(self):
        rid = self.create()
        self.assertEqual(self.sa.get(API).status_code, 200)
        self.assertEqual(self.op.get(API).status_code, 200)
        self.assertEqual(self.op.get(f'{API}{rid}/').status_code, 200)
        self.assertEqual(self.post(body={'kind': 'contact_data_deletion', 'received_via': 'email',
                                         'requester_type': 'contact'}, client=self.op).status_code, 403)
        for path in (f'{rid}/identity/', f'{rid}/dry-run/', f'{rid}/approve/', f'{rid}/execute/', f'{rid}/close/'):
            self.assertEqual(self.post(path, {}, client=self.op).status_code, 403, path)
        for role in ('support_agent', 'content_admin'):
            client, _ = admin(role)
            self.assertEqual(client.get(API).status_code, 403)
        self.assertIn(APIClient().get(API).status_code, (401, 403))

    def test_confirmation_is_required(self):
        response = self.sa.post(API, {'kind': 'contact_data_deletion', 'received_via': 'email',
                                      'requester_type': 'contact'}, format='json')
        self.assertEqual(response.json()['code'], 'confirmation_required')

    def test_responses_and_audit_never_carry_phone_or_content(self):
        rid, req = self.ready()
        self.assertEqual(req['subject_masked'], '•••• 0101')
        detail = self.sa.get(f'{API}{rid}/').json()
        listing = self.op.get(API, {'state': 'all'}).json()
        audit = list(AccessAuditLog.objects.filter(action__startswith='WHATSAPP_PRIVACY_').values('details'))
        self.assertTrue(audit)
        self.assertNoPersonalData(detail, listing, audit, req['dry_run'])


# ── Identidad y titularidad ──────────────────────────────────────────────────

@override_settings(**REMOTE)
class IdentityTests(_World):
    def test_insufficient_identity_stays_pending_and_cannot_simulate(self):
        rid = self.create()
        response = self.post(f'{rid}/identity/', {'decision': 'insufficient', 'method': 'contact_same_whatsapp_number',
                                                  'authority': 'data_subject', 'reference': 'TICKET-7'})
        self.assertEqual(response.json()['request']['status'], 'review_pending')
        self.assertEqual(self.post(f'{rid}/dry-run/').json()['code'], 'invalid_state')

    def test_method_and_authority_must_fit_the_kind(self):
        rid = self.create()
        self.assertEqual(self.verify(rid, method='name_matches').json()['code'], 'method_not_allowed')
        self.assertEqual(self.verify(rid, authority='business_controller').json()['code'], 'method_not_allowed')
        rid_d = self.create('receptionist_data_deletion')
        response = self.verify(rid_d, phone=None)  # método de contacto en D
        self.assertEqual(response.json()['code'], 'method_not_allowed')

    def test_owner_method_checks_an_active_owner_of_that_business(self):
        rid = self.create('receptionist_data_deletion')
        stranger = self.op_user
        response = self.verify(rid, phone=None, method='business_owner_verified', authority='business_controller',
                               owner_user_id=stranger.pk)
        self.assertEqual(response.json()['code'], 'owner_not_verified')
        Membership.objects.create(user=stranger, business=self.biz_b, role='owner')  # dueño de OTRO comercio
        response = self.verify(rid, phone=None, method='business_owner_verified', authority='business_controller',
                               owner_user_id=stranger.pk)
        self.assertEqual(response.json()['code'], 'owner_not_verified')
        Membership.objects.create(user=stranger, business=self.biz_a, role='owner')
        response = self.verify(rid, phone=None, method='business_owner_verified', authority='business_controller',
                               owner_user_id=stranger.pk)
        self.assertEqual(response.json()['request']['status'], 'identity_verified')

    def test_reference_cannot_carry_personal_data_and_phone_must_be_e164(self):
        rid = self.create()
        for reference in ('ana@example.com con dni', 'Ana Pérez', ''):
            body = {'decision': 'verified', 'method': 'contact_same_whatsapp_number', 'authority': 'data_subject',
                    'reference': reference, 'business_id': self.biz_a.pk, 'phone_e164': PATIENT}
            self.assertIn(self.post(f'{rid}/identity/', body).status_code, (400,), reference)
        self.assertEqual(self.verify(rid, phone='1155550101').json()['code'], 'invalid_phone')
        self.assertEqual(self.verify(rid, business=None, business_id=None).status_code, 400)

    def test_scope_is_fixed_after_verification(self):
        rid = self.create()
        self.verify(rid)
        self.assertEqual(self.verify(rid, business=self.biz_b).json()['code'], 'identity_already_reviewed')

    def test_duplicate_open_request_for_the_same_contact(self):
        first = self.create()
        self.verify(first)
        second = self.create()
        self.assertEqual(self.verify(second).json()['code'], 'duplicate_open_request')
        # El mismo número en OTRO comercio es otro alcance: se admite.
        self.assertEqual(self.verify(second, business=self.biz_b).status_code, 200)


# ── Simulación ───────────────────────────────────────────────────────────────

@override_settings(**REMOTE)
class DryRunTests(_World):
    def test_counts_only_one_contact_of_one_business_and_changes_nothing(self):
        before = (Lead.objects.count(), LeadAgentMessage.objects.count())
        rid, req = self.ready()
        dry = req['dry_run']
        self.assertEqual(dry['mirubro']['categories']['leads'], 1)
        self.assertEqual(dry['mirubro']['categories']['agent_messages'], 2)
        self.assertEqual(dry['agent']['categories']['messages'], 4)
        self.assertEqual(dry['total_records'], 2 + 1 + 4 + 1 + 1)  # mi rubro (lead, 2 msgs) + agente
        self.assertEqual(sorted(dry['not_covered']), sorted(pr.NOT_COVERED))
        self.assertEqual((Lead.objects.count(), LeadAgentMessage.objects.count()), before)
        self.assertEqual([m for m, _ in self.agent.calls], ['dry_run'])
        self.assertNoPersonalData(dry)

    def test_external_module_links_are_reported_and_preserved(self):
        customer = Customer.objects.create(business=self.biz_a, name='Cliente Ficticio', phone='1100000000')
        Lead.objects.filter(pk=self.target.pk).update(customer=customer)
        rid, req = self.ready()
        deps = {d['category']: d for d in req['dry_run']['dependencies']}
        self.assertEqual((deps['linked_customers']['count'], deps['linked_customers']['action']), (1, 'preserved'))


# ── Ejecución, verificación, idempotencia ────────────────────────────────────

@override_settings(**EXECUTE)
class ExecutionTests(_World):
    def execute(self, rid, fingerprint):
        return self.post(f'{rid}/execute/', {'fingerprint': fingerprint})

    def test_full_execution_deletes_only_the_scope_and_verifies(self):
        customer = Customer.objects.create(business=self.biz_a, name='Cliente Ficticio', phone='1100000001')
        Lead.objects.filter(pk=self.target.pk).update(customer=customer)
        LeadNote.objects.create(business=self.biz_a, lead=self.target, body='nota ficticia')
        rid, req = self.approved()
        response = self.execute(rid, req['approved_fingerprint'])
        body = response.json()['request']
        self.assertEqual(body['status'], 'completed', body)
        self.assertTrue(body['verification']['mirubro']['clean'] and body['verification']['agent']['clean'])
        self.assertFalse(Lead.objects.filter(pk=self.target.pk).exists())
        self.assertFalse(LeadNote.objects.filter(lead_id=self.target.pk).exists())
        # Otro comercio (mismo paciente) y otro contacto del mismo comercio: intactos.
        self.assertTrue(Lead.objects.filter(pk=self.same_patient_b.pk).exists())
        self.assertTrue(Lead.objects.filter(pk=self.other_contact_a.pk).exists())
        self.assertEqual(self.agent.data[(self.biz_b.pk, PATIENT)], 3)
        self.assertEqual(self.agent.data[(self.biz_a.pk, OTHER)], 2)
        # Módulo ajeno: el cliente se conserva.
        self.assertTrue(Customer.objects.filter(pk=customer.pk).exists())
        req_obj = PrivacyRequest.objects.get(pk=rid)
        self.assertEqual(req_obj.subject_phone_encrypted, '')  # teléfono descartado al completar
        self.assertTrue(PrivacyErasureTombstone.objects.filter(privacy_request=req_obj).exists())
        # «Completada» = alcance técnico de la Recepcionista IA, nada más.
        result = body['verification']['result']
        self.assertEqual(result['scope'], 'receptionist_ai_only')
        self.assertFalse(result['all_personal_data_deleted'])
        self.assertEqual([d['module'] for d in result['preserved_in_other_modules']], ['customers'])
        self.assertEqual(result['outside_direct_control'], ['meta_whatsapp', 'ycloud', 'ai_provider'])
        self.assertEqual(result['backups_pending_expiry'], ['database_backups'])
        self.assertIsNone(req_obj.execution_lease_until)
        # Ya completada: no se vuelve a ejecutar.
        self.assertEqual(self.execute(rid, req['approved_fingerprint']).json()['code'], 'invalid_state')
        audit = list(AccessAuditLog.objects.filter(action__startswith='WHATSAPP_PRIVACY_').values('details'))
        self.assertNoPersonalData(audit)

    def test_late_events_do_not_recreate_erased_data(self):
        rid, req = self.approved()
        self.execute(rid, req['approved_fingerprint'])
        old = bump(self.target.sync_payload, 2)
        with override_settings(**BASE):
            response = signed_put(self.client, old, key_id=self.credential.key_id)
        self.assertEqual((response.status_code, response.json()['error']['code']), (409, 'contact_erased'))
        # Un episodio de antes del corte con otro id: también rechazado.
        replay = self.payload(self.biz_a, self.channel_a, PATIENT, conv='a', external_lead_id=str(uuid.uuid4()))
        with override_settings(**BASE):
            r2 = signed_put(self.client, replay, key_id=self.credential.key_id)
        self.assertEqual(r2.status_code, 409, r2.content)
        # El contacto vuelve a escribir DESPUÉS: datos nuevos, sin los mensajes viejos.
        later = timezone.now() + timezone.timedelta(minutes=5)
        stamp = later.strftime('%Y-%m-%dT%H:%M:%S.%fZ')
        fresh = self.payload(self.biz_a, self.channel_a, PATIENT, conv='a', external_lead_id=str(uuid.uuid4()),
                             opened_at=stamp, last_message_at=stamp, occurred_at=stamp)
        fresh['messages'].append({'external_message_id': 'a-3', 'role': 'user', 'sender': 'patient',
                                  'text': 'Mensaje nuevo ficticio', 'sent_at': stamp, 'status': None})
        lead = self.sync(self.biz_a, self.channel_a, PATIENT, conv='a', payload=fresh)
        self.assertEqual(list(lead.agent_messages.values_list('external_message_id', flat=True)), ['a-3'])

    def test_data_changed_after_approval_requires_new_review(self):
        rid, req = self.approved()
        changed = bump(self.target.sync_payload, 2)
        changed['messages'].append({'external_message_id': 'a-9', 'role': 'user', 'sender': 'patient',
                                    'text': 'otro mensaje', 'sent_at': '2026-10-04T12:05:00.000000Z', 'status': None})
        self.sync(self.biz_a, self.channel_a, PATIENT, conv='a', payload=changed)
        body = self.execute(rid, req['approved_fingerprint']).json()['request']
        self.assertEqual((body['status'], body['last_error_code']), ('identity_verified', 'data_changed'))
        self.assertTrue(Lead.objects.filter(pk=self.target.pk).exists())
        self.assertFalse(any(mode == 'execute' for mode, _ in self.agent.calls))

    def test_agent_newer_records_block_execution(self):
        rid, req = self.approved()
        self.agent.newer = 1
        body = self.execute(rid, req['approved_fingerprint']).json()['request']
        self.assertEqual(body['last_error_code'], 'data_changed')
        self.assertTrue(Lead.objects.filter(pk=self.target.pk).exists())

    def test_partial_failure_is_never_completed_and_retry_is_idempotent(self):
        rid, req = self.approved()
        self.agent.fail_execute = 503
        body = self.execute(rid, req['approved_fingerprint']).json()['request']
        self.assertEqual(body['status'], 'partially_completed')
        self.assertEqual(body['execution']['mirubro']['status'], 'done')
        self.assertEqual(body['execution']['agent']['status'], 'failed')
        self.assertTrue(body['needs_intervention'])
        self.assertFalse(Lead.objects.filter(pk=self.target.pk).exists())  # Mi Rubro ya eliminó
        self.assertEqual(self.post(f'{rid}/close/', {'outcome': 'rejected', 'reason': 'duplicate'}).json()['code'],
                         'invalid_state')
        # Recuperado el agente: el reintento usa la MISMA execution_key y no repite Mi Rubro.
        self.agent.fail_execute = None
        body = self.execute(rid, req['approved_fingerprint']).json()['request']
        self.assertEqual(body['status'], 'completed')
        keys = {key for mode, key in self.agent.calls if mode == 'execute'}
        self.assertEqual(len(keys), 1)
        self.assertEqual(body['execution_attempts'], 2)

    def test_verification_failure_keeps_it_partial(self):
        rid, req = self.approved()
        original = self.agent.request

        def erased_but_still_there(method, url, data=None, **kw):
            response = original(method, url, data=data, **kw)
            if json.loads(data)['mode'] == 'execute':
                self.agent.data[(self.biz_a.pk, PATIENT)] = 1  # el agente dice «borrado» pero queda algo
            return response

        with mock.patch('apps.leads.privacy_client.requests.request', side_effect=erased_but_still_there):
            body = self.execute(rid, req['approved_fingerprint']).json()['request']
        self.assertEqual((body['status'], body['last_error_code']), ('partially_completed', 'verification_failed'))

    def test_completed_requires_verification_at_the_database(self):
        req = PrivacyRequest.objects.create(kind='contact_data_deletion', received_via='email')
        req.status = 'completed'
        with self.assertRaises(IntegrityError), transaction.atomic():
            req.save()
        rid = self.create()
        self.assertEqual(self.post(f'{rid}/close/', {'outcome': 'completed', 'reason': 'duplicate'}).status_code, 400)


# ── Huella: identidad del alcance, no cantidades ─────────────────────────────

@override_settings(**EXECUTE)
class ScopeFingerprintTests(_World):
    def execute(self, rid, fingerprint):
        return self.post(f'{rid}/execute/', {'fingerprint': fingerprint}).json()['request']

    def assertNeedsNewDryRun(self, body):
        self.assertEqual((body['status'], body['last_error_code']), ('identity_verified', 'data_changed'))
        self.assertIsNone(body['approved_fingerprint'])
        self.assertTrue(Lead.objects.filter(pk=self.target.pk).exists())
        self.assertFalse(any(mode == 'execute' for mode, _ in self.agent.calls))

    def test_replacing_a_message_with_the_same_counts_invalidates_the_approval(self):
        rid, req = self.approved()
        counts = req['dry_run']['mirubro']['categories']
        message = self.target.agent_messages.order_by('sent_at').first()
        LeadAgentMessage.objects.create(lead=self.target, external_message_id='a-swap', role=message.role,
                                        sender=message.sender, text='Texto reemplazado', sent_at=message.sent_at)
        message.delete()
        self.assertEqual(pr.mirubro_inventory(PrivacyRequest.objects.get(pk=rid))['counts'], counts)
        self.assertNeedsNewDryRun(self.execute(rid, req['approved_fingerprint']))

    def test_relation_change_invalidates_the_approval(self):
        rid, req = self.approved()
        customer = Customer.objects.create(business=self.biz_a, name='Cliente Ficticio', phone='1100000002')
        Lead.objects.filter(pk=self.target.pk).update(customer=customer)  # mismas cantidades, otra relación
        self.assertNeedsNewDryRun(self.execute(rid, req['approved_fingerprint']))

    def test_agent_records_swapped_with_the_same_counts_are_refused_by_the_agent(self):
        rid, req = self.approved()
        self.agent.ident[(self.biz_a.pk, PATIENT)] = 'otro-registro'  # mismas cantidades en el agente
        body = self.execute(rid, req['approved_fingerprint'])
        self.assertEqual((body['status'], body['last_error_code']), ('identity_verified', 'data_changed'))
        self.assertTrue(Lead.objects.filter(pk=self.target.pk).exists())  # Mi Rubro no borró nada
        self.assertEqual(self.agent.data[(self.biz_a.pk, PATIENT)], 4)
        # Nueva simulación y aprobación: otra huella y otra clave.
        again = self.post(f'{rid}/dry-run/').json()['request']
        self.assertNotEqual(again['dry_run_fingerprint'], req['dry_run_fingerprint'])
        approved = self.post(f'{rid}/approve/', {'fingerprint': again['dry_run_fingerprint']}).json()['request']
        self.assertEqual(self.execute(rid, approved['approved_fingerprint'])['status'], 'completed')
        keys = [key for mode, key in self.agent.calls if mode == 'execute']
        self.assertEqual(len(set(keys)), 2)

    def test_fingerprint_binds_request_kind_business_subject_cutoff_and_identities(self):
        rid, _ = self.ready()
        req = PrivacyRequest.objects.get(pk=rid)
        material = pr.mirubro_inventory(req, timezone.now())['material']
        base = pr._fingerprint(req, '2026-12-22T00:00:00+00:00', material, 'a' * 64)
        variants = [
            pr._fingerprint(req, '2026-12-22T00:00:01+00:00', material, 'a' * 64),
            pr._fingerprint(req, '2026-12-22T00:00:00+00:00', material, 'b' * 64),
            pr._fingerprint(req, '2026-12-22T00:00:00+00:00', {**material, 'notes': ['x']}, 'a' * 64),
        ]
        for field, value in (('business_ref', self.biz_b.pk), ('kind', 'receptionist_data_deletion'),
                             ('subject_digest', 'f' * 64)):
            clone = PrivacyRequest.objects.get(pk=rid)
            setattr(clone, field, value)
            variants.append(pr._fingerprint(clone, '2026-12-22T00:00:00+00:00', material, 'a' * 64))
        other = PrivacyRequest.objects.get(pk=rid)
        other.pk = uuid.uuid4()
        variants.append(pr._fingerprint(other, '2026-12-22T00:00:00+00:00', material, 'a' * 64))
        self.assertEqual(len({base, *variants}), len(variants) + 1)

    def test_the_scope_snapshot_is_internal(self):
        rid, req = self.ready()
        self.assertNotIn('scope_snapshot', json.dumps(self.sa.get(f'{API}{rid}/').json()))
        self.assertNotIn('scope_digest', json.dumps(req))

    def test_execution_key_is_new_per_approval_and_bound_to_the_scope(self):
        rid, req = self.approved()
        first_key = str(PrivacyRequest.objects.get(pk=rid).execution_key)
        self.agent.fail_execute = 503
        self.execute(rid, req['approved_fingerprint'])  # Mi Rubro borra; el agente falla
        self.agent.fail_execute = None
        # Otro alcance con la misma clave: el agente la rechaza (no repite sobre otro alcance).
        forged = dict(self.agent.applied)
        self.agent.applied[first_key] = ('otro',)
        body = self.execute(rid, req['approved_fingerprint'])
        self.assertEqual((body['status'], body['last_error_code']), ('partially_completed', 'execution_key_conflict'))
        self.agent.applied = forged
        body = self.execute(rid, req['approved_fingerprint'])
        self.assertEqual(body['status'], 'completed')
        self.assertEqual({key for mode, key in self.agent.calls if mode == 'execute'}, {first_key})


# ── Interrupciones, arrendamiento y concurrencia lógica ──────────────────────

@override_settings(**EXECUTE)
class InterruptionTests(_World):
    def execute(self, rid, fingerprint):
        return self.post(f'{rid}/execute/', {'fingerprint': fingerprint})

    def test_interruption_after_the_agent_erased_is_resumed_after_the_lease(self):
        rid, req = self.approved()
        # El proceso muere después de que el agente borró y antes de registrar nada.
        with mock.patch.object(pr, '_delete_mirubro', side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                pr.execute(actor=self.sa_user, req_id=rid, fingerprint=req['approved_fingerprint'])
        stuck = PrivacyRequest.objects.get(pk=rid)
        self.assertEqual(stuck.status, 'executing')
        self.assertEqual(self.agent.data[(self.biz_a.pk, PATIENT)], 0)  # el agente sí borró
        response = self.execute(rid, req['approved_fingerprint'])
        self.assertEqual(response.json()['code'], 'execution_in_progress')  # arrendamiento vigente
        PrivacyRequest.objects.filter(pk=rid).update(execution_lease_until=timezone.now() - timezone.timedelta(1))
        body = self.execute(rid, req['approved_fingerprint']).json()['request']
        self.assertEqual(body['status'], 'completed', body)
        self.assertEqual(body['execution']['agent']['result'], 'duplicate')  # misma clave, sin repetir
        self.assertFalse(Lead.objects.filter(pk=self.target.pk).exists())

    def test_interruption_after_the_local_deletion_keeps_its_record(self):
        rid, req = self.approved()
        with mock.patch.object(pr, '_verify', side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                pr.execute(actor=self.sa_user, req_id=rid, fingerprint=req['approved_fingerprint'])
        stuck = PrivacyRequest.objects.get(pk=rid)
        self.assertEqual(stuck.execution['mirubro']['status'], 'done')  # registrado en la misma transacción
        PrivacyRequest.objects.filter(pk=rid).update(execution_lease_until=timezone.now() - timezone.timedelta(1))
        body = self.execute(rid, req['approved_fingerprint']).json()['request']
        self.assertEqual(body['status'], 'completed')

    def test_a_superseded_attempt_does_not_write_its_result(self):
        rid, req = self.approved()

        def take_over():
            PrivacyRequest.objects.filter(pk=rid).update(execution_attempts=99)

        self.agent.before_execute = take_over
        pr.execute(actor=self.sa_user, req_id=rid, fingerprint=req['approved_fingerprint'])
        stuck = PrivacyRequest.objects.get(pk=rid)
        self.assertEqual(stuck.status, 'executing')  # el intento reemplazado no escribió resultado
        self.assertTrue(Lead.objects.filter(pk=self.target.pk).exists())
        self.assertTrue(AccessAuditLog.objects.filter(action='WHATSAPP_PRIVACY_EXECUTION_SUPERSEDED').exists())

    def test_contact_and_business_requests_of_one_business_never_run_together(self):
        rid, req = self.approved()
        other = PrivacyRequest.objects.create(
            kind='receptionist_data_deletion', received_via='email', business=self.biz_a, business_ref=self.biz_a.pk,
            identity_status='verified', status='executing',
            execution_lease_until=timezone.now() + timezone.timedelta(minutes=5),
        )
        response = self.execute(rid, req['approved_fingerprint'])
        self.assertEqual(response.json()['code'], 'another_execution_in_progress')
        self.assertTrue(Lead.objects.filter(pk=self.target.pk).exists())
        self.assertFalse(PrivacyErasureTombstone.objects.exists())
        other.execution_lease_until = timezone.now() - timezone.timedelta(minutes=1)
        other.save()
        self.assertEqual(self.execute(rid, req['approved_fingerprint']).json()['request']['status'], 'completed')

    def test_scope_change_after_a_partial_execution_needs_a_new_dry_run(self):
        rid, req = self.approved()
        with mock.patch.object(pr, '_delete_mirubro', side_effect=pr.PrivacyError('db_unavailable')):
            body = self.execute(rid, req['approved_fingerprint']).json()['request']
        self.assertEqual(body['status'], 'partially_completed')  # el agente borró, Mi Rubro falló
        LeadNote.objects.create(business=self.biz_a, lead=self.target, body='nota posterior ficticia')
        body = self.execute(rid, req['approved_fingerprint']).json()['request']
        self.assertEqual((body['status'], body['last_error_code']), ('partially_completed', 'data_changed'))
        self.assertTrue(LeadNote.objects.filter(lead=self.target).exists())  # nada posterior borrado
        self.assertFalse(body['operations']['execute'])
        self.assertTrue(body['operations']['dry_run'])
        again = self.post(f'{rid}/dry-run/').json()['request']
        self.assertEqual(again['status'], 'dry_run_ready')
        self.assertEqual(len(again['execution']['history']), 1)
        approved = self.post(f'{rid}/approve/', {'fingerprint': again['dry_run_fingerprint']}).json()['request']
        body = self.execute(rid, approved['approved_fingerprint']).json()['request']
        self.assertEqual(body['status'], 'completed')
        self.assertFalse(Lead.objects.filter(pk=self.target.pk).exists())

    def test_closing_without_any_deletion_removes_the_tombstone(self):
        rid, req = self.approved()
        self.agent.newer = 1  # el agente rechaza: nada se borró
        body = self.execute(rid, req['approved_fingerprint']).json()['request']
        self.assertEqual(body['status'], 'identity_verified')
        self.assertTrue(PrivacyErasureTombstone.objects.filter(privacy_request_id=rid).exists())
        self.post(f'{rid}/close/', {'outcome': 'rejected', 'reason': 'requester_withdrew'})
        self.assertFalse(PrivacyErasureTombstone.objects.filter(privacy_request_id=rid).exists())
        # El contacto vuelve a sincronizar con normalidad.
        self.sync(self.biz_a, self.channel_a, PATIENT, conv='a', payload=bump(self.target.sync_payload, 2))

    def test_a_retried_tombstone_is_widened_never_narrowed(self):
        rid, req = self.approved()
        self.agent.newer = 1
        self.execute(rid, req['approved_fingerprint'])
        first = PrivacyErasureTombstone.objects.get(privacy_request_id=rid).cutoff_at
        self.agent.newer = 0
        again = self.post(f'{rid}/dry-run/').json()['request']
        self.post(f'{rid}/approve/', {'fingerprint': again['dry_run_fingerprint']})
        self.execute(rid, again['dry_run_fingerprint'])
        self.assertGreater(PrivacyErasureTombstone.objects.get(privacy_request_id=rid).cutoff_at, first)


# ── Recepcionista IA del comercio (D) ────────────────────────────────────────

@override_settings(**EXECUTE)
class ReceptionistScopeTests(_World):
    def test_active_channel_is_an_impediment_and_scope_is_the_business(self):
        Membership.objects.create(user=self.op_user, business=self.biz_a, role='owner')
        rid = self.create('receptionist_data_deletion', requester_type='business_owner')
        self.verify(rid, phone=None, method='business_owner_verified', authority='business_controller',
                    owner_user_id=self.op_user.pk)
        req = self.post(f'{rid}/dry-run/').json()['request']
        self.assertIn('channel_still_active', [i['code'] for i in req['dry_run']['impediments']])
        self.channel_a.is_active = False
        self.channel_a.save(update_fields=['is_active'])
        req = self.post(f'{rid}/dry-run/').json()['request']
        self.assertEqual(req['dry_run']['impediments'], [])
        self.assertEqual(req['dry_run']['mirubro']['categories']['leads'], 2)  # los dos contactos de A
        self.post(f'{rid}/approve/', {'fingerprint': req['dry_run_fingerprint']})
        body = self.post(f'{rid}/execute/', {'fingerprint': req['dry_run_fingerprint']}).json()['request']
        self.assertEqual(body['status'], 'completed')
        self.assertFalse(Lead.objects.filter(business=self.biz_a).exists())
        self.assertTrue(Lead.objects.filter(pk=self.same_patient_b.pk).exists())
        self.assertEqual(self.agent.data[(self.biz_b.pk, PATIENT)], 3)


# ── Solicitudes de Meta (B) ──────────────────────────────────────────────────

@override_settings(**EXECUTE)
class MetaRequestTests(_World):
    def meta_request(self, code='ABCDEF0123456789'):
        MetaDataDeletionRequest.objects.create(confirmation_code=code, user_digest=uuid.uuid4().hex * 2,
                                               status='review_pending', identification='unidentifiable')
        rid = self.create('meta_data_deletion', meta_request_code=code)
        self.assertEqual(self.post(f'{rid}/identity/', {
            'decision': 'verified', 'method': 'meta_signed_request', 'authority': 'meta_user',
            'reference': 'META-CALLBACK'}).status_code, 200)
        return rid

    def test_meta_request_has_no_scope_of_its_own(self):
        rid = self.meta_request()
        self.assertEqual(self.post(f'{rid}/dry-run/').json()['code'], 'meta_request_has_no_scope')
        # No se puede atribuir comercio ni contacto a la solicitud de Meta.
        other = self.create('meta_data_deletion', meta_request_code=self.second_code())
        response = self.post(f'{other}/identity/', {
            'decision': 'verified', 'method': 'meta_signed_request', 'authority': 'meta_user',
            'reference': 'META-CALLBACK', 'business_id': self.biz_a.pk})
        self.assertEqual(response.json()['code'], 'meta_request_has_no_scope')

    def second_code(self):
        MetaDataDeletionRequest.objects.create(confirmation_code='0123456789ABCDEF', user_digest='7' * 64,
                                               status='review_pending', identification='unidentifiable')
        return '0123456789ABCDEF'

    def complete_child(self, parent):
        child = self.create(parent_id=parent)
        self.verify(child)  # identidad PROPIA del contacto, no la del usuario de Facebook
        req = self.post(f'{child}/dry-run/').json()['request']
        self.post(f'{child}/approve/', {'fingerprint': req['dry_run_fingerprint']})
        body = self.post(f'{child}/execute/', {'fingerprint': req['dry_run_fingerprint']}).json()['request']
        self.assertEqual(body['status'], 'completed')
        return child

    def resolve(self, rid, **overrides):
        return self.post(f'{rid}/resolve-meta/', {'scope_review': 'children_complete',
                                                  'platform_data': 'no_platform_records',
                                                  'reference': 'REVIEW-77', **overrides})

    def test_a_finished_child_never_resolves_the_meta_request_by_itself(self):
        parent = self.meta_request()
        self.complete_child(parent)
        self.assertEqual(PrivacyRequest.objects.get(pk=parent).status, 'identity_verified')
        meta = MetaDataDeletionRequest.objects.get(confirmation_code='ABCDEF0123456789')
        self.assertEqual(meta.status, 'review_pending')  # el estado público no cambia
        detail = self.sa.get(f'{API}{parent}/').json()['request']
        self.assertEqual(detail['children_summary']['by_status'], {'completed': 1})
        self.assertTrue(detail['operations']['resolve_meta'])

    def test_resolution_needs_the_whole_scope_and_never_declares_meta_compliance(self):
        parent = self.meta_request()
        self.complete_child(parent)
        open_child = self.create(parent_id=parent)
        self.assertEqual(self.resolve(parent).json()['code'], 'children_open')
        self.post(f'{open_child}/close/', {'outcome': 'rejected', 'reason': 'identity_not_verified'})
        self.assertEqual(self.resolve(parent, scope_review='one_child_done').status_code, 400)
        self.assertEqual(self.resolve(parent, platform_data='assumed').status_code, 400)
        body = self.resolve(parent, platform_data='platform_records_reviewed').json()['request']
        self.assertEqual(body['status'], 'scope_resolved')
        self.assertEqual(body['verification']['meta_compliance'], 'not_declared_pending_procedure_validation')
        self.assertFalse(body['verification']['meta_public_status_changed'])
        self.assertEqual(body['verification']['children']['by_status'], {'completed': 1, 'rejected': 1})
        meta = MetaDataDeletionRequest.objects.get(confirmation_code='ABCDEF0123456789')
        self.assertEqual(meta.status, 'review_pending')
        # Ya resuelta: no admite más hijas.
        response = self.post(body={'kind': 'contact_data_deletion', 'received_via': 'email',
                                   'requester_type': 'contact', 'parent_id': parent})
        self.assertEqual(response.json()['code'], 'parent_closed')

    def test_partial_child_blocks_the_resolution(self):
        parent = self.meta_request()
        child = self.create(parent_id=parent)
        self.verify(child)
        req = self.post(f'{child}/dry-run/').json()['request']
        self.post(f'{child}/approve/', {'fingerprint': req['dry_run_fingerprint']})
        self.agent.fail_execute = 503
        body = self.post(f'{child}/execute/', {'fingerprint': req['dry_run_fingerprint']}).json()['request']
        self.assertEqual(body['status'], 'partially_completed')
        self.assertEqual(self.resolve(parent).json()['code'], 'children_open')
        self.assertFalse(self.sa.get(f'{API}{parent}/').json()['request']['operations']['resolve_meta'])

    def test_meta_request_is_never_closed_as_no_data_nor_completed(self):
        parent = self.meta_request()
        response = self.post(f'{parent}/close/', {'outcome': 'closed_no_data', 'reason': 'no_data_found'})
        self.assertEqual(response.json()['code'], 'meta_use_resolve')
        self.assertEqual(MetaDataDeletionRequest.objects.get(confirmation_code='ABCDEF0123456789').status,
                         'review_pending')
        # Sin hijas: se resuelve solo con la revisión explícita del alcance.
        self.assertEqual(self.resolve(parent).json()['request']['status'], 'scope_resolved')
        req = PrivacyRequest.objects.get(pk=parent)
        req.status = 'completed'
        req.verified_at = req.completed_at = timezone.now()
        with self.assertRaises(IntegrityError), transaction.atomic():
            req.save()

    def test_duplicate_meta_tracking_is_refused(self):
        self.meta_request()
        response = self.post(body={'kind': 'meta_data_deletion', 'received_via': 'email',
                                   'requester_type': 'unknown', 'meta_request_code': 'ABCDEF0123456789'})
        self.assertEqual(response.json()['code'], 'duplicate_open_request')

    def test_contact_close_no_data_needs_a_complete_zero_simulation(self):
        rid, req = self.ready()
        response = self.post(f'{rid}/close/', {'outcome': 'closed_no_data', 'reason': 'no_data_found'})
        self.assertEqual(response.json()['code'], 'no_data_not_verified')


# ── Concurrencia con PostgreSQL real (hilos y conexiones propias) ────────────

@override_settings(**EXECUTE)
class ConcurrencyTests(_WorldMixin, TransactionTestCase):
    """Cada hilo usa su propia conexión a PostgreSQL. Sin llamadas reales."""

    available_apps = list(settings.INSTALLED_APPS)  # flush con CASCADE (patrón del repo)

    def run_threads(self, *targets):
        results, errors = {}, []

        def wrap(name, fn):
            try:
                results[name] = fn()
            except Exception as exc:  # pragma: no cover - se informa abajo
                errors.append((name, exc))
            finally:
                connection.close()

        threads = [threading.Thread(target=wrap, args=(name, fn)) for name, fn in targets]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertFalse(any(t.is_alive() for t in threads), 'hilo bloqueado')
        self.assertEqual(errors, [])
        return results

    def call_execute(self, rid, fingerprint):
        try:
            return pr.execute(actor=self.sa_user, req_id=rid, fingerprint=fingerprint).status
        except pr.PrivacyError as exc:
            return exc.code

    def test_two_simultaneous_executions_of_one_request(self):
        rid, req = self.approved()
        gate, entered = threading.Event(), threading.Event()

        def slow_agent():
            entered.set()
            gate.wait(10)

        self.agent.before_execute = slow_agent

        def second():
            entered.wait(10)
            try:
                return self.call_execute(rid, req['approved_fingerprint'])
            finally:
                gate.set()

        results = self.run_threads(('first', lambda: self.call_execute(rid, req['approved_fingerprint'])),
                                   ('second', second))
        self.assertEqual(results['first'], 'completed')
        self.assertEqual(results['second'], 'execution_in_progress')
        self.assertEqual(len([1 for mode, _ in self.agent.calls if mode == 'execute']), 1)

    def test_contact_and_business_requests_racing_in_one_business(self):
        rid, req = self.approved()
        Membership.objects.create(user=self.op_user, business=self.biz_a, role='owner')
        self.channel_a.is_active = False
        self.channel_a.save(update_fields=['is_active'])
        rid_d = self.create('receptionist_data_deletion', requester_type='business_owner')
        self.verify(rid_d, phone=None, method='business_owner_verified', authority='business_controller',
                    owner_user_id=self.op_user.pk)
        dry = self.post(f'{rid_d}/dry-run/').json()['request']
        self.post(f'{rid_d}/approve/', {'fingerprint': dry['dry_run_fingerprint']})
        gate, entered = threading.Event(), threading.Event()

        def slow_agent():
            if not entered.is_set():
                entered.set()
                gate.wait(10)

        self.agent.before_execute = slow_agent

        def business():
            entered.wait(10)
            try:
                return self.call_execute(rid_d, dry['dry_run_fingerprint'])
            finally:
                gate.set()

        results = self.run_threads(('contact', lambda: self.call_execute(rid, req['approved_fingerprint'])),
                                   ('business', business))
        self.assertEqual((results['contact'], results['business']), ('completed', 'another_execution_in_progress'))
        # El alcance de D cambió (C borró parte): su reintento exige simular de nuevo.
        body = self.post(f'{rid_d}/execute/', {'fingerprint': dry['dry_run_fingerprint']}).json()['request']
        self.assertEqual((body['status'], body['last_error_code']), ('identity_verified', 'data_changed'))
        self.assertTrue(Lead.objects.filter(pk=self.other_contact_a.pk).exists())

    def test_event_arriving_while_the_tombstone_is_being_written_is_rejected(self):
        rid, req = self.approved()
        written, release = threading.Event(), threading.Event()
        late = bump(self.target.sync_payload, 2)
        late['messages'].append({'external_message_id': 'a-7', 'role': 'user', 'sender': 'patient',
                                 'text': 'Mensaje tardío ficticio', 'sent_at': '2026-10-04T12:09:00.000000Z',
                                 'status': None})
        timeline = []

        def writer():
            with transaction.atomic():
                obj = PrivacyRequest.objects.get(pk=rid)
                pr._write_tombstone(obj, timezone.now())
                written.set()
                release.wait(10)
                timeline.append('tombstone_committed')

        def receiver():
            written.wait(10)
            threading.Timer(0.5, release.set).start()
            with override_settings(**BASE):
                response = signed_put(APIClient(), late, key_id=self.credential.key_id)
            timeline.append('event_answered')
            return response.status_code, response.json().get('error', {}).get('code')

        results = self.run_threads(('writer', writer), ('receiver', receiver))
        self.assertEqual(timeline, ['tombstone_committed', 'event_answered'])  # esperó a la marca
        self.assertEqual(results['receiver'], (409, 'contact_erased'))
        self.assertFalse(LeadAgentMessage.objects.filter(external_message_id='a-7').exists())

    def test_event_committed_before_the_tombstone_changes_the_scope(self):
        rid, req = self.approved()
        changed = bump(self.target.sync_payload, 2)
        changed['messages'].append({'external_message_id': 'a-8', 'role': 'user', 'sender': 'patient',
                                    'text': 'Mensaje en vuelo ficticio', 'sent_at': '2026-10-04T12:08:00.000000Z',
                                    'status': None})
        with override_settings(**BASE):
            self.assertEqual(signed_put(APIClient(), changed, key_id=self.credential.key_id).status_code, 200)
        body = self.post(f'{rid}/execute/', {'fingerprint': req['approved_fingerprint']}).json()['request']
        self.assertEqual((body['status'], body['last_error_code']), ('identity_verified', 'data_changed'))
        self.assertTrue(LeadAgentMessage.objects.filter(external_message_id='a-8').exists())

    def test_a_send_that_starts_after_the_approval_blocks_the_local_deletion(self):
        rid, req = self.approved()
        message = LeadStaffMessage.objects.create(lead=self.target, text='Respuesta ficticia de recepción',
                                                  occurred_at=timezone.now(), next_attempt_at=timezone.now())
        # La nueva respuesta cambia el alcance: nueva simulación y aprobación.
        dry = self.post(f'{rid}/execute/', {'fingerprint': req['approved_fingerprint']}).json()['request']
        self.assertEqual(dry['last_error_code'], 'data_changed')
        dry = self.post(f'{rid}/dry-run/').json()['request']
        self.post(f'{rid}/approve/', {'fingerprint': dry['dry_run_fingerprint']})
        claimed, release = threading.Event(), threading.Event()

        def sender():
            with transaction.atomic():
                row = LeadStaffMessage.objects.select_for_update().get(pk=message.pk)
                claimed.set()
                release.wait(10)
                row.status = 'delivering'
                row.lease_until = timezone.now() + timezone.timedelta(minutes=1)
                row.save(update_fields=['status', 'lease_until'])

        def executor():
            claimed.wait(10)
            threading.Timer(0.5, release.set).start()
            return self.call_execute(rid, dry['dry_run_fingerprint'])

        results = self.run_threads(('sender', sender), ('executor', executor))
        self.assertEqual(results['executor'], 'partially_completed')
        req_obj = PrivacyRequest.objects.get(pk=rid)
        self.assertEqual(req_obj.execution['mirubro']['code'], 'staff_messages_delivering')
        self.assertTrue(Lead.objects.filter(pk=self.target.pk).exists())
