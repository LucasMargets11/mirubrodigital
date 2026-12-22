"""PROD-14 PR 4.1 — Platform Admin › WhatsApp: lectura transversal, operaciones,
señales de monitoreo y notificaciones deduplicadas.

Todo con Graph simulado (el mundo de Embedded Signup de PR 1–3: ninguna llamada
real a Meta) y PostgreSQL descartable. Cubre:
- permisos por rol (lectura superadmin/operations; operaciones solo superadmin,
  salvo el chequeo de aislamiento) y navegación;
- aislamiento entre comercios en las respuestas (filtros, autorización de
  plataforma sin otros comercios, número enmascarado);
- ausencia de secretos y de datos de contacto en respuestas, auditoría y alertas;
- exactitud de estados (misma fila que la ficha del cliente) y de métricas;
- operaciones auditadas, confirmación explícita y restricciones de reintento;
- deduplicación, escalamiento, recuperación y aleteo de las notificaciones;
- compatibilidad: monitor PROD-13F y bandera apagada por defecto.
"""
from __future__ import annotations

import datetime as dt
import json
import uuid
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.admin_notification import AdminNotification
from apps.accounts.models import AccessAuditLog
from apps.accounts.platform_permissions import get_authorized_sections
from apps.accounts.testing import force_admin_authenticate
from apps.billing.tests.test_reception_service_02b import _business, _reception, _superadmin
from apps.leads.management.commands import receptionist_ops_alert as ops_alert
from apps.leads.models import (
    AgentChannel, MetaDataDeletionRequest, WhatsAppAuthorization, WhatsAppCredentialRejection, WhatsAppDisconnection,
    WhatsAppEmbeddedSignup,
)
from apps.leads.services import receptionist_monitoring as mon
from apps.leads.services import waba_isolation_check as wic
from apps.leads.services import whatsapp_disconnection as wd
from apps.leads.services import whatsapp_operations as ops
from apps.leads.services import whatsapp_ops_alerts as alerts
from apps.leads.services.receptionist_monitoring import CRITICAL, WARNING, Finding
from apps.leads.whatsapp_operations_views import WhatsAppOpsThrottle

from .factories import make_channel
from .test_meta_graph_10b1 import TOKEN, WABA, meta_error
from .test_whatsapp_disconnection_14 import ES_SETTINGS, _Linked, unsubscribed
from .test_whatsapp_embedded_signup_14 import PHONE, SECRETS

API = '/api/v1/platform-admin/whatsapp/'
READ_PATHS = (
    'overview/', 'channels/', 'signups/', 'disconnections/', 'credential-incidents/', 'isolation/',
    'deletion-requests/', 'audit/',
)
DISPLAY_PHONE = '+54 9 11 5555-0000'  # el del mundo simulado de PR 3
ASSISTED_PHONE_ID = '555000111222'
ASSISTED_WABA = '777000111222'


def admin(role='superadmin'):
    user = _superadmin()
    if role != 'superadmin':
        user.account_profile.internal_role = role
        user.account_profile.save(update_fields=['internal_role'])
    client = APIClient()
    force_admin_authenticate(client, user)
    return client, user


class _World(_Linked):
    """Comercio A con número vinculado por Embedded Signup (flujo simulado) y
    comercio B con un canal asistido (sin autorización: requiere intervención)."""

    def build(self, *, throttle=False):
        self.make_world()
        self.link()
        self.other = _business()
        _reception(self.other)
        self.assisted = make_channel(
            self.instance, self.other, phone_number_id=ASSISTED_PHONE_ID, waba_id=ASSISTED_WABA,
        )
        self.sa, self.sa_user = admin('superadmin')
        self.op, self.op_user = admin('operations')
        cache.clear()
        if not throttle:  # el throttle real se prueba aparte
            patcher = mock.patch.object(WhatsAppOpsThrottle, 'allow_request', return_value=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def get(self, path, client=None, **params):
        response = (client or self.sa).get(f'{API}{path}', params)
        return response

    def post(self, path, body=None, client=None):
        return (client or self.sa).post(f'{API}{path}', body if body is not None else {}, format='json')

    def assertClean(self, *texts):
        """Sin secretos, sin el número completo y sin tokens en ningún texto."""
        for text in texts:
            text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, default=str)
            for secret in (*SECRETS, TOKEN, DISPLAY_PHONE, '5555-0000'):
                self.assertNotIn(secret, text)
            for key in ('access_token', 'encrypted_', 'attempt_token', 'code_digest', 'registration_pin',
                        'meta_session_id', 'user_digest'):
                self.assertNotIn(key, text)

    def escalate_disconnection(self):
        self.meta(meta_error(400, 100, transient=False))
        self.assertEqual(self.disconnect().json()['status'], 'action_required')
        return WhatsAppDisconnection.objects.get()


# ── Permisos y navegación ────────────────────────────────────────────────────

@override_settings(**ES_SETTINGS)
class PermissionTests(_World, TestCase):
    def setUp(self):
        self.build()

    def test_read_endpoints_allow_superadmin_and_operations_only(self):
        for path in READ_PATHS:
            self.assertEqual(self.get(path).status_code, 200, path)
            self.assertEqual(self.get(path, self.op).status_code, 200, path)
            for role in ('support_agent', 'content_admin'):
                client, _ = admin(role)
                self.assertEqual(self.get(path, client).status_code, 403, (path, role))
            self.assertIn(self.get(path, APIClient()).status_code, (401, 403), path)
            # Un usuario del comercio (token comercial) no tiene identidad de admin.
            self.assertIn(self.get(path, self.client).status_code, (401, 403), path)

    def test_responses_are_not_cached(self):
        for path in READ_PATHS:
            self.assertEqual(self.get(path)['Cache-Control'], 'no-store', path)

    def test_sensitive_operations_are_superadmin_only(self):
        disconnection = self.escalate_disconnection()
        body = {'reason': 'Prueba', 'confirm': True}
        for path in (f'disconnections/{disconnection.pk}/retry/', f'disconnections/{disconnection.pk}/close/'):
            self.assertEqual(self.post(path, body, self.op).status_code, 403, path)
        resolution = {'entity_type': 'whatsapp_embedded_signup', 'entity_id': str(uuid.uuid4()),
                      'outcome': 'resolved_manually', 'note': 'x', 'confirm': True}
        self.assertEqual(self.post('incidents/resolution/', resolution, self.op).status_code, 403)
        support, _ = admin('support_agent')
        self.assertEqual(self.post('isolation/check/', {'confirm': True}, support).status_code, 403)
        self.assertFalse(AccessAuditLog.objects.filter(
            action__in=['WHATSAPP_DISCONNECTION_RETRY_REQUESTED', 'WHATSAPP_DISCONNECTION_FORCE_CLOSED',
                        ops.INCIDENT_RESOLUTION_ACTION, wic.CHECK_COMPLETED_ACTION],
        ).exists())

    def test_navigation_section(self):
        self.assertIn('whatsapp', get_authorized_sections('superadmin'))
        self.assertIn('whatsapp', get_authorized_sections('operations'))
        self.assertNotIn('whatsapp', get_authorized_sections('support_agent'))
        self.assertNotIn('whatsapp', get_authorized_sections('content_admin'))

    def test_no_route_deletes_data_or_marks_requests_deleted(self):
        self.assertEqual(self.post('deletion-requests/', {'confirm': True}).status_code, 405)
        self.assertFalse(self.get('deletion-requests/').json()['effective_deletion_available'])


# ── Canales: exactitud, aislamiento y ausencia de secretos ───────────────────

@override_settings(**ES_SETTINGS)
class ChannelListTests(_World, TestCase):
    def setUp(self):
        self.build()

    def rows(self, **params):
        response = self.get('channels/', **params)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_embedded_signup_and_assisted_rows(self):
        body = self.rows()
        self.assertEqual(body['total'], 2)
        self.assertFalse(body['external_verification']['performed'])
        by_id = {r['id']: r for r in body['results']}
        es_row, assisted = by_id[str(self.channel.pk)], by_id[str(self.assisted.pk)]
        self.assertEqual(es_row['business'], {'id': self.business.pk, 'name': self.business.name})
        self.assertEqual(es_row['link']['origin'], 'embedded_signup')
        self.assertEqual(es_row['link']['onboarding_mode'], self.signup_mode())
        self.assertEqual(es_row['display_phone_masked'], '•••• 0000')
        self.assertEqual((es_row['waba_id'], es_row['phone_number_id']), (WABA, PHONE))
        self.assertEqual(es_row['local']['status'], 'credential_ready')
        self.assertEqual(es_row['meta']['status'], 'valid')
        self.assertIsNotNone(es_row['meta']['observed_at'])
        self.assertEqual(es_row['automatic_attention']['enabled'], self.attention_enabled(self.business))
        self.assertEqual(assisted['link'], {'origin': 'assisted', 'onboarding_mode': None})
        self.assertEqual(assisted['local']['status'], 'whatsapp_authorization_missing')
        self.assertEqual(assisted['meta']['status'], 'missing')
        self.assertIsNone(assisted['webhook']['subscription_observed'])
        self.assertTrue(assisted['attention']['required'])
        self.assertClean(body)

    def signup_mode(self):
        signup = WhatsAppEmbeddedSignup.objects.get(channel=self.channel)
        return signup.onboarding_mode or None

    @staticmethod
    def attention_enabled(business):
        from apps.leads.models import ReceptionistConfig

        return ReceptionistConfig.objects.filter(business=business).values_list(
            'automatic_attention_enabled', flat=True).first()

    def test_state_matches_the_per_client_view(self):
        """La fila global usa la misma regla que la ficha del cliente."""
        detail = self.sa.get(f'/api/v1/platform-admin/clients/{self.business.pk}/whatsapp-connections/').json()
        per_client = next(c for c in detail['channels'] if c['id'] == str(self.channel.pk))
        row = next(r for r in self.rows()['results'] if r['id'] == str(self.channel.pk))
        self.assertEqual(row['local']['status'], per_client['local_status'])
        self.assertEqual(row['meta']['status'], per_client['meta_verification']['status'])
        self.assertEqual(row['attention'], per_client['attention'])
        self.assertEqual(row['webhook']['subscription_observed'],
                         per_client['meta_verification'].get('app_subscribed_observed'))

    def test_filters_isolate_businesses(self):
        only_b = self.rows(search=str(self.other.pk))
        self.assertEqual([r['business']['id'] for r in only_b['results']], [self.other.pk])
        self.assertEqual([r['id'] for r in self.rows(origin='assisted')['results']], [str(self.assisted.pk)])
        self.assertEqual([r['id'] for r in self.rows(origin='embedded_signup')['results']], [str(self.channel.pk)])
        self.assertEqual([r['id'] for r in self.rows(attention='required')['results']], [str(self.assisted.pk)])
        self.assertEqual(self.rows(status='inactive')['total'], 0)
        # Buscar por número no devuelve nada: la búsqueda es solo por comercio.
        self.assertEqual(self.rows(search='5555')['total'], 0)

    def test_invalid_filter_and_pagination(self):
        response = self.get('channels/', status='todos')
        self.assertEqual((response.status_code, response.json()['code']), (400, 'invalid_filter'))
        page = self.rows(page_size=1, page=2)
        self.assertEqual((page['total'], page['total_pages'], page['page'], len(page['results'])), (2, 2, 2, 1))
        clamped = self.rows(page=99, page_size=500)
        self.assertEqual((clamped['page'], clamped['page_size']), (1, ops.MAX_PAGE_SIZE))

    def test_platform_authorization_never_reveals_other_businesses(self):
        platform = WhatsAppAuthorization(owner_business=None)
        platform.set_token('PLATFORM-TOKEN-NOT-REAL-' + 'p' * 40)
        platform.save()
        AgentChannel.objects.filter(pk=self.assisted.pk).update(whatsapp_authorization=platform)
        row = next(r for r in self.rows()['results'] if r['id'] == str(self.assisted.pk))
        self.assertEqual(row['local']['authorization']['kind'], 'platform')
        text = json.dumps(row)
        self.assertNotIn(str(self.business.pk), json.dumps(row['local']))
        self.assertNotIn('PLATFORM-TOKEN', text)

    def test_revoked_credential_is_reflected_locally_not_as_meta(self):
        WhatsAppAuthorization.objects.filter(pk=self.authorization.pk).update(
            status='revoked', revoked_at=timezone.now(), updated_at=timezone.now())
        row = next(r for r in self.rows()['results'] if r['id'] == str(self.channel.pk))
        self.assertEqual(row['local']['status'], 'whatsapp_authorization_revoked')
        # La evidencia de Meta queda invalidada (no se presenta como verificada).
        self.assertEqual(row['meta']['status'], 'invalidated')
        self.assertIsNone(row['webhook']['subscription_observed'])
        self.assertTrue(row['attention']['required'])


# ── Resumen y métricas ───────────────────────────────────────────────────────

@override_settings(**ES_SETTINGS)
class OverviewTests(_World, TestCase):
    def setUp(self):
        self.build()

    def test_kpis_are_exact(self):
        WhatsAppEmbeddedSignup.objects.create(
            business=self.other, attempt_token_digest='a' * 64, status='failed', expires_at=timezone.now())
        WhatsAppEmbeddedSignup.objects.create(
            business=self.other, attempt_token_digest='b' * 64, status='started',
            expires_at=timezone.now() + dt.timedelta(hours=1))
        self.escalate_disconnection()
        kpis = self.get('overview/').json()['kpis']
        self.assertEqual(kpis['active_channels'], 1)  # el ES quedó desconectado
        self.assertEqual((kpis['active_embedded_signup'], kpis['active_assisted']), (0, 1))
        self.assertEqual(kpis['businesses_with_channel'], 1)
        self.assertEqual((kpis['signups_open'], kpis['signups_failed_24h']), (1, 1))
        self.assertEqual((kpis['disconnections_open'], kpis['disconnections_escalated']), (1, 1))
        self.assertEqual((kpis['isolation_violations'], kpis['deletion_requests_open']), (0, 0))

    def test_overview_without_secrets_and_alerts_flag_off_by_default(self):
        body = self.get('overview/').json()
        self.assertFalse(body['alerts_enabled'])
        self.assertClean(body)


# ── Aislamiento: estado y chequeo manual ─────────────────────────────────────

@override_settings(**ES_SETTINGS)
class IsolationTests(_World, TestCase):
    def setUp(self):
        self.build()

    def test_manual_check_is_audited_with_the_requester(self):
        response = self.post('isolation/check/', {}, self.op)
        self.assertEqual((response.status_code, response.json()['code']), (400, 'confirmation_required'))
        response = self.post('isolation/check/', {'confirm': True}, self.op)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body['violations'], [])
        self.assertEqual((body['last_check']['trigger'], body['last_check']['violations']), ('manual', 0))
        self.assertEqual(body['last_check']['requested_by'], self.op_user.email)
        audit = AccessAuditLog.objects.get(action=wic.CHECK_COMPLETED_ACTION)
        self.assertEqual((audit.actor_id, audit.details['trigger']), (self.op_user.pk, 'manual'))

    def test_scheduled_run_leaves_a_system_heartbeat(self):
        self.assertEqual(wic.run_waba_isolation_check(), {'violations': 0})
        audit = AccessAuditLog.objects.get(action=wic.CHECK_COMPLETED_ACTION)
        self.assertEqual((audit.actor_id, audit.actor_type, audit.details['trigger']), (None, 'SYSTEM', 'scheduled'))

    def test_live_violations_are_listed_with_business_refs_only(self):
        fake = [{'reason': 'waba_shared', 'channel_id': str(self.channel.pk), 'other_channel_id': str(self.assisted.pk),
                 'signup_id': None, 'business_id': self.business.pk, 'other_business_id': self.other.pk}]
        with mock.patch.object(ops, 'waba_isolation_violations', return_value=fake):
            body = self.get('isolation/').json()
        self.assertEqual(body['violations'][0]['reason'], 'waba_shared')
        self.assertEqual({body['violations'][0]['business']['id'], body['violations'][0]['other_business']['id']},
                         {self.business.pk, self.other.pk})
        self.assertEqual(body['rule_version'], 1)
        self.assertClean(body)


# ── Desconexiones: operaciones auditadas y restricciones de reintento ───────

@override_settings(**ES_SETTINGS)
class DisconnectionOperationTests(_World, TestCase):
    def setUp(self):
        self.build()
        self.disconnection = self.escalate_disconnection()

    def path(self, op):
        return f'disconnections/{self.disconnection.pk}/{op}/'

    def test_listing_states(self):
        escalated = self.get('disconnections/', state='escalated').json()
        self.assertEqual(escalated['total'], 1)
        row = escalated['results'][0]
        self.assertEqual((row['status'], row['webhook'], row['operations']), (
            'action_required', 'pending', {'retry': True, 'close': True}))
        self.assertEqual(row['steps']['meta_permissions'], 'not_revoked')
        self.assertIsNotNone(row['credential_discard_due'])
        self.assertEqual(self.get('disconnections/', state='no_credential').json()['total'], 0)
        self.assertClean(escalated)

    def test_retry_requires_confirmation_reason_and_is_audited(self):
        self.assertEqual(self.post(self.path('retry'), {'reason': 'x'}).json()['code'], 'confirmation_required')
        self.assertEqual(self.post(self.path('retry'), {'confirm': True}).json()['field'], 'reason')
        self.assertEqual(self.post(self.path('retry'), {'reason': 'x', 'confirm': True, 'token': 'y'}).status_code, 400)
        response = self.post(self.path('retry'), {'reason': 'Configuración corregida', 'confirm': True})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['outcome'], 'retry_scheduled')
        audit = AccessAuditLog.objects.get(action='WHATSAPP_DISCONNECTION_RETRY_REQUESTED')
        self.assertEqual((audit.actor_id, audit.details['note']), (self.sa_user.pk, 'Configuración corregida'))
        self.disconnection.refresh_from_db()
        self.assertEqual((self.disconnection.attempts, self.disconnection.escalated_at), (0, None))
        self.assertClean(response.json())

    def test_retry_cooldown(self):
        self.assertEqual(self.post(self.path('retry'), {'reason': 'uno', 'confirm': True}).status_code, 200)
        response = self.post(self.path('retry'), {'reason': 'dos', 'confirm': True})
        self.assertEqual((response.status_code, response.json()['code']), (409, 'retry_cooldown'))
        self.assertEqual(AccessAuditLog.objects.filter(action='WHATSAPP_DISCONNECTION_RETRY_REQUESTED').count(), 1)

    def test_retry_refused_while_a_worker_holds_it(self):
        WhatsAppDisconnection.objects.filter(pk=self.disconnection.pk).update(
            status='in_progress', lease_until=timezone.now() + dt.timedelta(minutes=2))
        response = self.post(self.path('retry'), {'reason': 'x', 'confirm': True})
        self.assertEqual((response.status_code, response.json()['code']), (409, 'retry_not_applicable'))

    def test_retry_never_recovers_a_discarded_credential(self):
        authorization = WhatsAppAuthorization.objects.get(pk=self.authorization.pk)
        authorization.set_token(wd.TOKEN_TOMBSTONE)
        WhatsAppAuthorization.objects.filter(pk=authorization.pk).update(
            encrypted_access_token=authorization.encrypted_access_token)
        response = self.post(self.path('retry'), {'reason': 'x', 'confirm': True})
        self.assertEqual((response.status_code, response.json()['code']), (409, wd.CREDENTIAL_UNAVAILABLE))
        self.assertFalse(AccessAuditLog.objects.filter(action='WHATSAPP_DISCONNECTION_RETRY_REQUESTED').exists())

    def test_close_is_audited_and_does_not_claim_meta_revocation(self):
        response = self.post(self.path('close'), {'reason': 'Comercio avisado', 'confirm': True})
        self.assertEqual(response.status_code, 200, response.content)
        row = response.json()['disconnection']
        self.assertEqual((row['status'], row['webhook']), ('completed', 'unconfirmed'))
        self.assertEqual(row['steps']['meta_permissions'], 'not_revoked')
        audit = AccessAuditLog.objects.get(action='WHATSAPP_DISCONNECTION_FORCE_CLOSED')
        self.assertEqual((audit.actor_id, audit.details['reason']), (self.sa_user.pk, 'manual'))
        again = self.post(self.path('close'), {'reason': 'otra', 'confirm': True})
        self.assertEqual((again.status_code, again.json()['code']), (409, 'already_completed'))
        retry = self.post(self.path('retry'), {'reason': 'x', 'confirm': True})
        self.assertEqual((retry.status_code, retry.json()['code']), (409, 'already_completed'))

    def test_unknown_disconnection(self):
        response = self.post(f'disconnections/{uuid.uuid4()}/close/', {'reason': 'x', 'confirm': True})
        self.assertEqual(response.status_code, 404)



@override_settings(**ES_SETTINGS)
class ThrottleTests(_World, TestCase):
    def setUp(self):
        self.build(throttle=True)

    def test_operations_are_throttled_per_user(self):
        with mock.patch.object(WhatsAppOpsThrottle, 'THROTTLE_RATES', {'admin_whatsapp_ops': '2/minute'}):
            codes = [self.post('isolation/check/', {'confirm': True}).status_code for _ in range(3)]
            other = self.post('isolation/check/', {'confirm': True}, self.op).status_code
        self.assertEqual(codes, [200, 200, 429])
        self.assertEqual(other, 200)
        # Las lecturas no consumen el throttle de operaciones.
        self.assertEqual(self.get('overview/').status_code, 200)


# ── Incidentes: resolución manual registrada, sin cambiar estados ───────────

@override_settings(**ES_SETTINGS)
class IncidentResolutionTests(_World, TestCase):
    def setUp(self):
        self.build()
        self.rejection = WhatsAppCredentialRejection.objects.create(
            business=self.business, channel=self.channel, authorization=self.authorization,
            connection_ref='a' * 64, category='permission', meta_code=10, status='recorded',
        )

    def resolve(self, **overrides):
        body = {'entity_type': 'whatsapp_credential_rejection', 'entity_id': str(self.rejection.pk),
                'outcome': 'resolved_manually', 'note': 'Permiso restituido por el comercio', 'confirm': True}
        return self.post('incidents/resolution/', {**body, **overrides})

    def test_resolution_is_recorded_without_changing_state(self):
        before = self.get('credential-incidents/', state='review').json()
        self.assertTrue(before['results'][0]['needs_team_review'])
        self.assertIsNone(before['results'][0]['resolution'])
        response = self.resolve()
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual((response.json()['recorded'], response.json()['state_changed']), (True, False))
        self.rejection.refresh_from_db()
        self.assertEqual(self.rejection.status, 'recorded')
        self.authorization.refresh_from_db()
        self.assertEqual(self.authorization.status, 'active')
        audit = AccessAuditLog.objects.get(action=ops.INCIDENT_RESOLUTION_ACTION)
        self.assertEqual((audit.actor_id, audit.business_id, audit.details['local_effect']),
                         (self.sa_user.pk, self.business.pk, 'none'))
        after = self.get('credential-incidents/', state='review').json()['results'][0]
        self.assertEqual(after['resolution']['outcome'], 'resolved_manually')
        self.assertEqual(after['resolution']['recorded_by'], self.sa_user.email)

    def test_resolution_validation(self):
        self.assertEqual(self.resolve(confirm=False).json()['code'], 'confirmation_required')
        self.assertEqual(self.resolve(outcome='deleted').json()['field'], 'outcome')
        self.assertEqual(self.resolve(entity_type='lead').json()['field'], 'entity_type')
        self.assertEqual(self.resolve(entity_id=str(uuid.uuid4())).status_code, 404)
        self.assertEqual(self.resolve(note='x' * 281).json()['field'], 'note')
        WhatsAppCredentialRejection.objects.filter(pk=self.rejection.pk).update(status='pending')
        response = self.resolve()
        self.assertEqual((response.status_code, response.json()['code']), (409, 'incident_not_reviewable'))
        self.assertFalse(AccessAuditLog.objects.filter(action=ops.INCIDENT_RESOLUTION_ACTION).exists())

    def test_failed_signup_and_isolation_detection(self):
        failed = WhatsAppEmbeddedSignup.objects.create(
            business=self.other, attempt_token_digest='c' * 64, status='failed', failed_step='exchange',
            failure_code='token_invalid', expires_at=timezone.now())
        self.assertEqual(self.resolve(entity_type='whatsapp_embedded_signup', entity_id=str(failed.pk)).status_code, 201)
        started = WhatsAppEmbeddedSignup.objects.create(
            business=self.other, attempt_token_digest='d' * 64, status='started',
            expires_at=timezone.now() + dt.timedelta(hours=1))
        self.assertEqual(
            self.resolve(entity_type='whatsapp_embedded_signup', entity_id=str(started.pk)).status_code, 409)
        detection = AccessAuditLog.objects.create(
            action=wic.AUDIT_ACTION, actor=None, actor_type='SYSTEM', entity_type='waba_isolation',
            entity_id='scheduled_check', details={'violations': 1})
        response = self.resolve(entity_type='waba_isolation_violation', entity_id=str(detection.pk))
        self.assertEqual(response.status_code, 201, response.content)
        recent = self.get('isolation/').json()['recent_detections']
        self.assertEqual(recent[0]['resolution']['outcome'], 'resolved_manually')

    def test_noted_rejection_stops_its_review_signal(self):
        keys = {f.key for f in ops.whatsapp_operational_findings()}
        self.assertIn(f'whatsapp.credential_review.b{self.business.pk}', keys)
        self.resolve()
        keys = {f.key for f in ops.whatsapp_operational_findings()}
        self.assertNotIn(f'whatsapp.credential_review.b{self.business.pk}', keys)


# ── Altas, solicitudes de eliminación y auditoría ───────────────────────────

@override_settings(**ES_SETTINGS)
class ListingTests(_World, TestCase):
    def setUp(self):
        self.build()

    def test_signups_states_without_secret_fields(self):
        old = timezone.now() - dt.timedelta(hours=2)
        stalled = WhatsAppEmbeddedSignup.objects.create(
            business=self.other, attempt_token_digest='e' * 64, status='exchanging',
            expires_at=timezone.now() + dt.timedelta(hours=1))
        WhatsAppEmbeddedSignup.objects.filter(pk=stalled.pk).update(updated_at=old)
        WhatsAppEmbeddedSignup.objects.create(
            business=self.other, attempt_token_digest='f' * 64, status='failed', failure_code='permission_denied',
            expires_at=timezone.now())
        body = self.get('signups/', state='stalled').json()
        self.assertEqual([r['id'] for r in body['results']], [str(stalled.pk)])
        self.assertTrue(body['results'][0]['stalled'])
        failed = self.get('signups/', state='failed').json()
        self.assertEqual(failed['results'][0]['failure_code'], 'permission_denied')
        self.assertClean(self.get('signups/', state='all').json())

    def test_deletion_requests_are_read_only_tracking(self):
        request = MetaDataDeletionRequest.objects.create(
            confirmation_code='ABCDEF0123456789', user_digest='9' * 64, status='review_pending',
            identification='unidentifiable')
        MetaDataDeletionRequest.objects.filter(pk=request.pk).update(created_at=timezone.now() - dt.timedelta(days=9))
        body = self.get('deletion-requests/').json()
        row = body['results'][0]
        self.assertEqual((row['status'], row['overdue'], row['days_open']), ('review_pending', True, 9))
        self.assertClean(body)

    def test_tracking_codes_and_free_text_notes_are_restricted_to_superadmin(self):
        MetaDataDeletionRequest.objects.create(
            confirmation_code='ABCDEF0123456789', user_digest='8' * 64, status='review_pending',
            identification='unidentifiable')
        full = self.get('deletion-requests/').json()['results'][0]
        masked = self.get('deletion-requests/', self.op).json()['results'][0]
        self.assertEqual((full['confirmation_code'], full['confirmation_code_masked']), ('ABCDEF0123456789', False))
        self.assertEqual((masked['confirmation_code'], masked['confirmation_code_masked']), ('••••6789', True))
        self.assertNotIn('ABCDEF0123456789', json.dumps(self.get('deletion-requests/', self.op).json()))
        AccessAuditLog.objects.create(
            action='WHATSAPP_INCIDENT_RESOLUTION_NOTED', actor=self.sa_user, actor_type='USER', business=self.business,
            entity_type='x', entity_id='1', details={'outcome': 'resolved_manually', 'note': 'Nota libre del equipo'})
        op_audit = json.dumps(self.get('audit/', self.op, action='WHATSAPP_INCIDENT_RESOLUTION_NOTED').json())
        self.assertNotIn('Nota libre del equipo', op_audit)
        self.assertIn('note_restricted', op_audit)
        sa_audit = json.dumps(self.get('audit/', action='WHATSAPP_INCIDENT_RESOLUTION_NOTED').json(), ensure_ascii=False)
        self.assertIn('Nota libre del equipo', sa_audit)

    def test_partial_evaluation_is_declared_and_never_looks_healthy(self):
        with mock.patch.object(ops, 'MAX_EVALUATED_CHANNELS', 1):
            channels = self.get('channels/').json()
            overview = self.get('overview/').json()
            signups = self.get('signups/', state='all').json()
        self.assertTrue(channels['truncated'])
        self.assertEqual(channels['evaluation'], {'complete': False, 'evaluated': 1, 'total': 2, 'limit': 1})
        self.assertEqual((overview['kpis']['active_channels'], overview['kpis']['active_unclassified']), (2, 1))
        self.assertFalse(overview['evaluation']['complete'])
        self.assertIn('whatsapp.evaluation_partial', [f['key'] for f in overview['findings']])
        self.assertIn('truncated', signups)
        complete = self.get('channels/').json()
        self.assertEqual((complete['truncated'], complete['evaluation']['complete']), (False, True))

    def test_audit_lists_only_whatsapp_actions_with_filtered_details(self):
        AccessAuditLog.objects.create(action='PASSWORD_RESET', actor=None, actor_type='SYSTEM', details={})
        body = self.get('audit/').json()
        self.assertTrue(body['results'])
        self.assertTrue(all(r['action'].startswith('WHATSAPP_') for r in body['results']))
        text = json.dumps(body)
        self.assertNotIn(PHONE, text)
        self.assertNotIn(WABA, text)
        for row in body['results']:
            self.assertTrue(set(row['details']) <= ops.AUDIT_SAFE_DETAIL_KEYS)
        self.assertEqual(self.get('audit/', action='PASSWORD_RESET').status_code, 400)
        linked = self.get('audit/', action='WHATSAPP_CHANNEL_LINKED').json()
        self.assertTrue(all(r['action'] == 'WHATSAPP_CHANNEL_LINKED' for r in linked['results']))
        self.assertClean(body)


# ── Señales de monitoreo ─────────────────────────────────────────────────────

@override_settings(**ES_SETTINGS)
class FindingTests(_World, TestCase):
    def setUp(self):
        self.build()
        wic.run_waba_isolation_check()  # latido reciente

    def keys(self, now=None):
        return {f.key: f for f in ops.whatsapp_operational_findings(now)}

    def test_clean_world_has_no_findings(self):
        self.assertEqual(self.keys(), {})

    def test_isolation_violation_is_critical(self):
        fake = [{'reason': 'signup_in_progress', 'channel_id': None, 'other_channel_id': None,
                 'signup_id': str(uuid.uuid4()), 'business_id': self.business.pk, 'other_business_id': self.other.pk}]
        with mock.patch.object(ops, 'waba_isolation_violations', return_value=fake):
            finding = self.keys()['whatsapp.isolation_violation']
        self.assertEqual(finding.severity, CRITICAL)

    def test_missing_isolation_check(self):
        AccessAuditLog.objects.filter(action=wic.CHECK_COMPLETED_ACTION).delete()
        # Sin latido nunca: se mide desde el inicio verificable del monitoreo.
        start = ops.monitoring_start()
        self.assertIsNotNone(start)  # migración 0038 aplicada en esta base
        self.assertNotIn('task.check_whatsapp_waba_isolation.missing', self.keys())
        warning = self.keys(start + dt.timedelta(hours=30))['task.check_whatsapp_waba_isolation.missing']
        self.assertEqual(warning.severity, WARNING)
        self.assertIn('nunca registrado; monitoreo iniciado', warning.message)
        self.assertEqual(
            self.keys(start + dt.timedelta(hours=80))['task.check_whatsapp_waba_isolation.missing'].severity, CRITICAL)
        with mock.patch.object(ops, 'monitoring_start', return_value=None):
            unverifiable = self.keys()['task.check_whatsapp_waba_isolation.missing']
        self.assertEqual(unverifiable.severity, WARNING)
        self.assertIn('sin referencia de inicio verificable', unverifiable.message)
        wic.run_waba_isolation_check()
        self.assertNotIn('task.check_whatsapp_waba_isolation.missing', self.keys(timezone.now() + dt.timedelta(hours=2)))
        self.assertEqual(
            self.keys(timezone.now() + dt.timedelta(hours=30))['task.check_whatsapp_waba_isolation.missing'].severity,
            WARNING)
        self.assertEqual(
            self.keys(timezone.now() + dt.timedelta(hours=80))['task.check_whatsapp_waba_isolation.missing'].severity,
            CRITICAL)

    def test_manual_check_does_not_hide_a_stopped_scheduled_task(self):
        AccessAuditLog.objects.filter(action=wic.CHECK_COMPLETED_ACTION).delete()
        wic.run_waba_isolation_check()  # programada
        later = timezone.now() + dt.timedelta(hours=30)
        wic.run_waba_isolation_check(actor=self.op_user)  # manual
        AccessAuditLog.objects.filter(action=wic.CHECK_COMPLETED_ACTION, details__trigger='manual').update(
            created_at=later)
        finding = self.keys(later + dt.timedelta(minutes=1))['task.check_whatsapp_waba_isolation.missing']
        self.assertEqual(finding.severity, WARNING)
        self.assertIn('última corrida programada hace 30 h', finding.message)
        beats = ops.isolation_check_heartbeats()
        self.assertEqual((beats['scheduled']['trigger'], beats['manual']['trigger']), ('scheduled', 'manual'))
        self.assertEqual(beats['manual']['requested_by'], self.op_user.email)

    def test_escalated_disconnection_and_overdue_tasks(self):
        disconnection = self.escalate_disconnection()
        keys = self.keys()
        self.assertEqual(keys['whatsapp.disconnection_escalated'].severity, WARNING)
        WhatsAppDisconnection.objects.filter(pk=disconnection.pk).update(last_error_code=wd.CREDENTIAL_UNAVAILABLE)
        keys = self.keys()
        self.assertIn('whatsapp.disconnection_escalated_no_credential', keys)
        self.assertNotIn('whatsapp.disconnection_escalated', keys)
        WhatsAppDisconnection.objects.filter(pk=disconnection.pk).update(
            escalated_at=None, next_retry_at=timezone.now() - dt.timedelta(hours=1))
        self.assertIn('task.retry_whatsapp_disconnections.overdue', self.keys())
        retained = self.keys(timezone.now() + wd.CREDENTIAL_MAX_PENDING + dt.timedelta(hours=2))
        self.assertEqual(retained['task.expire_whatsapp_pending_credentials.overdue'].severity, CRITICAL)

    def test_signup_and_rejection_backlogs(self):
        signup = WhatsAppEmbeddedSignup.objects.create(
            business=self.other, attempt_token_digest='1' * 64, status='exchanged', verified_waba_id='4040',
            expires_at=timezone.now() - dt.timedelta(hours=3))
        WhatsAppEmbeddedSignup.objects.filter(pk=signup.pk).update(updated_at=timezone.now() - dt.timedelta(hours=3))
        WhatsAppCredentialRejection.objects.create(
            business=self.business, channel=self.channel, connection_ref='b' * 64, category='token', meta_code=190,
            next_check_at=timezone.now() - dt.timedelta(hours=1))
        for _ in range(3):
            WhatsAppEmbeddedSignup.objects.create(
                business=self.other, attempt_token_digest=uuid.uuid4().hex * 2, status='failed',
                expires_at=timezone.now())
        keys = self.keys()
        for key in ('whatsapp.signup_stalled', 'task.purge_whatsapp_signup_secrets.overdue',
                    'task.retry_whatsapp_credential_rejections.overdue', 'whatsapp.signup_failures'):
            self.assertIn(key, keys)

    def test_webhook_subscription_signals(self):
        evidence = {**self.channel.meta_verification, 'app_subscribed': False}
        AgentChannel.objects.filter(pk=self.channel.pk).update(meta_verification=evidence)
        AccessAuditLog.objects.create(action='WHATSAPP_WEBHOOK_SUBSCRIBE_UNCONFIRMED', actor=None,
                                      actor_type='SYSTEM', business=self.business, details={})
        keys = self.keys()
        self.assertIn('whatsapp.webhook_not_subscribed', keys)
        self.assertIn('whatsapp.webhook_subscribe_unconfirmed', keys)

    def test_messages_pass_the_ops_alert_filter_and_carry_no_contact_data(self):
        self.escalate_disconnection()
        WhatsAppCredentialRejection.objects.create(
            business=self.business, channel=self.channel, connection_ref='c' * 64, category='permission',
            meta_code=10, status='inconclusive')
        AccessAuditLog.objects.filter(action=wic.CHECK_COMPLETED_ACTION).delete()
        fake = [{'reason': 'waba_shared', 'channel_id': str(self.channel.pk), 'other_channel_id': None,
                 'signup_id': None, 'business_id': self.business.pk, 'other_business_id': self.other.pk}]
        with mock.patch.object(ops, 'waba_isolation_violations', return_value=fake):
            findings = ops.whatsapp_operational_findings(timezone.now() + wd.CREDENTIAL_MAX_PENDING + dt.timedelta(hours=2))
        self.assertGreaterEqual(len(findings), 4)
        lines = '\n'.join(f'new\t{f.severity}\t{f.key}\t{f.message}' for f in findings)
        events = ops_alert.parse_events(lines)
        self.assertEqual(len(events), len(findings), events)  # ninguna línea rechazada por el filtro
        for f in findings:
            self.assertNotIn(WABA, f.message)
            self.assertNotIn(PHONE, f.message)
            self.assertNotIn(str(self.channel.pk), f.message)
            self.assertClean(f.message)

    def test_receptionist_monitor_includes_them_only_with_the_flag(self):
        self.escalate_disconnection()
        self.assertFalse(any(f.key.startswith('whatsapp.disconnection') for f in mon.evaluate_receptionist_health()))
        with override_settings(WHATSAPP_OPS_ALERTS_ENABLED=True):
            self.assertTrue(any(f.key == 'whatsapp.disconnection_escalated'
                                for f in mon.evaluate_receptionist_health()))


# ── Notificaciones del panel: deduplicación ──────────────────────────────────

W1 = Finding(WARNING, 'whatsapp.disconnection_escalated', '1 desconexión(es) escalada(s) (comercios 7)')
C1 = Finding(CRITICAL, 'whatsapp.disconnection_escalated', '1 desconexión(es) escalada(s) (comercios 7)')
W2 = Finding(WARNING, 'whatsapp.signup_stalled', '1 alta(s) sin progreso (comercios 7)')


class AlertDedupTests(TestCase):
    def open_(self):
        return AdminNotification.objects.filter(notif_type=alerts.NOTIF_TYPE).exclude(
            status__in=['resolved', 'archived'])

    def test_flag_off_writes_nothing(self):
        self.assertEqual(alerts.sync_admin_notifications(findings=[W1]), {'enabled': False})
        self.assertFalse(AdminNotification.objects.exists())

    @override_settings(WHATSAPP_OPS_ALERTS_ENABLED=True)
    def test_one_open_notification_per_key_and_no_repeats(self):
        now = timezone.now()
        first = alerts.sync_admin_notifications(now, findings=[W1, W2])
        self.assertEqual(first['created'], 2)
        for i in range(1, 6):
            again = alerts.sync_admin_notifications(now + dt.timedelta(minutes=10 * i), findings=[W1, W2])
            self.assertEqual((again['created'], again['kept']), (0, 2))
        self.assertEqual(self.open_().count(), 2)
        note = self.open_().get(related_object_id=W1.key)
        self.assertEqual((note.severity, note.target_role, note.action_url),
                         ('warning', 'operations', '/admin/whatsapp?tab=desconexiones'))
        # Leerla no la duplica.
        note.mark_read()
        self.assertEqual(alerts.sync_admin_notifications(now, findings=[W1, W2])['created'], 0)

    @override_settings(WHATSAPP_OPS_ALERTS_ENABLED=True)
    def test_escalation_recovery_and_flapping(self):
        now = timezone.now()
        alerts.sync_admin_notifications(now, findings=[W1])
        escalated = alerts.sync_admin_notifications(now + dt.timedelta(minutes=10), findings=[C1])
        self.assertEqual(escalated['escalated'], 1)
        self.assertEqual(list(self.open_().values_list('severity', flat=True)), ['critical'])
        warning = AdminNotification.objects.get(severity='warning')
        self.assertEqual((warning.status, warning.metadata['auto_resolved_reason']), ('resolved', 'escalated'))
        # Recupera: se cierra sola.
        cleared = alerts.sync_admin_notifications(now + dt.timedelta(minutes=20), findings=[])
        self.assertEqual((cleared['resolved'], self.open_().count()), (1, 0))
        # Una crítica que vuelve enseguida se notifica igual (no la oculta el cooldown).
        back = alerts.sync_admin_notifications(now + dt.timedelta(minutes=30), findings=[C1])
        self.assertEqual((back['created'], back['suppressed']), (1, 0))

    @override_settings(WHATSAPP_OPS_ALERTS_ENABLED=True)
    def test_warning_flapping_is_suppressed_until_the_cooldown(self):
        now = timezone.now()
        alerts.sync_admin_notifications(now, findings=[W1])
        alerts.sync_admin_notifications(now + dt.timedelta(minutes=10), findings=[])
        flap = alerts.sync_admin_notifications(now + dt.timedelta(minutes=20), findings=[W1])
        self.assertEqual((flap['created'], flap['suppressed']), (0, 1))
        back = alerts.sync_admin_notifications(now + dt.timedelta(hours=2), findings=[W1])
        self.assertEqual(back['created'], 1)

    @override_settings(WHATSAPP_OPS_ALERTS_ENABLED=True)
    def test_isolation_violation_reappearing_after_resolution_is_notified(self):
        iso = Finding(CRITICAL, 'whatsapp.isolation_violation', 'aislamiento WhatsApp: 1 violación(es) (7,8)')
        now = timezone.now()
        alerts.sync_admin_notifications(now, findings=[iso])
        # El equipo la resuelve a mano y la violación desaparece y vuelve.
        note = self.open_().get()
        note.status, note.resolved_at = 'resolved', now + dt.timedelta(minutes=5)
        note.save(update_fields=['status', 'resolved_at'])
        alerts.sync_admin_notifications(now + dt.timedelta(minutes=10), findings=[])
        again = alerts.sync_admin_notifications(now + dt.timedelta(minutes=20), findings=[iso])
        self.assertEqual(again['created'], 1)
        # Sigue abierta y aparecen otros comercios: se actualiza el texto, sin duplicar.
        changed = Finding(CRITICAL, iso.key, 'aislamiento WhatsApp: 2 violación(es) (7,8,9)')
        kept = alerts.sync_admin_notifications(now + dt.timedelta(minutes=30), findings=[changed])
        self.assertEqual((kept['created'], kept['kept']), (0, 1))
        self.assertEqual(self.open_().get().message, changed.message)

    @override_settings(WHATSAPP_OPS_ALERTS_ENABLED=True)
    def test_notifications_are_visible_to_operations_and_clean(self):
        alerts.sync_admin_notifications(findings=[W1])
        client, _ = admin('operations')
        body = client.get('/api/v1/platform-admin/notifications/', {'type': alerts.NOTIF_TYPE}).json()
        self.assertEqual(len(body['results']), 1)
        superadmin, _ = admin('superadmin')
        self.assertEqual(
            len(superadmin.get('/api/v1/platform-admin/notifications/', {'type': alerts.NOTIF_TYPE}).json()['results']), 1)
        support, _ = admin('support_agent')
        hidden = support.get('/api/v1/platform-admin/notifications/', {'type': alerts.NOTIF_TYPE}).json()
        self.assertEqual(len(hidden['results']), 0)
        text = json.dumps(body)
        for forbidden in (TOKEN, PHONE, WABA, DISPLAY_PHONE):
            self.assertNotIn(forbidden, text)
