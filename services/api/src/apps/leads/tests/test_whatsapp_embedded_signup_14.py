"""PROD-14 (PR 1) — Embedded Signup de WhatsApp iniciado por el comercio.

Todo con Graph simulado (sesión falsa de PROD-10B1): ninguna llamada real a
Meta, ningún código, token ni cuenta reales. PostgreSQL descartable del runner.

Cubre: cliente Graph (canje, estado del número, registro), API HTTP y sus
banderas, roles y aislamiento multitenant, verificación contra Meta de lo que
declara el navegador, aislamiento por WABA (también para la vía asistida),
registro deshabilitado por defecto, coexistencia, recuperación tras fallas
parciales, lease contra trabajadores obsoletos, concurrencia real y limpieza.
"""
from __future__ import annotations

import datetime as dt
import io
import logging
import os
import threading
import uuid
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client as DjangoClient
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import AccessAuditLog, Membership
from apps.billing.tests.test_reception_service_02b import _business, _reception, _superadmin
from apps.leads.models import AgentChannel, ReceptionistConfig, WhatsAppAuthorization, WhatsAppEmbeddedSignup, lock_waba
from apps.leads.services import meta_graph as mg
from apps.leads.services import receptionist_config as rc
from apps.leads.services import whatsapp_authorizations as wa
from apps.leads.services import whatsapp_embedded_signup as es
from apps.leads.services import whatsapp_link as wl
from apps.leads.whatsapp_embedded_signup_views import EmbeddedSignupThrottle

from .factories import TEST_KEY, enable_reception_attention, make_instance
from .test_meta_graph_10b1 import (
    APP_ID, APP_SECRET, META_SETTINGS, PHONE, TOKEN, WABA, FakeResponse, FakeSession, apps, debug, meta_error,
    our_app, phones,
)

User = get_user_model()

CODE = 'AQD-test-code-NOT-REAL-' + 'c' * 60
CODE_2 = 'AQD-otro-code-NOT-REAL-' + 'd' * 60
PHONE_2 = '987654321099'
WABA_2 = '102030405099'
INSTANCE = 'shared-agent-14'
CONFIG_ID = '900000000000001'  # ficticio
SECRETS = (TOKEN, CODE, CODE_2, APP_SECRET, f'{APP_ID}|{APP_SECRET}')
ES_SETTINGS = dict(
    META_SETTINGS, AGENT_SECRET_ENCRYPTION_KEY=TEST_KEY, AGENT_INTEGRATION_ENABLED=True,
    WHATSAPP_LINK_AGENT_INSTANCE_ID=INSTANCE, WHATSAPP_EMBEDDED_SIGNUP_ENABLED=True,
    WHATSAPP_EMBEDDED_SIGNUP_CONFIG_ID=CONFIG_ID, WHATSAPP_COEXISTENCE_ENABLED=False,
)
BASE = '/api/v1/whatsapp/embedded-signup/'


def ts(days: float) -> int:
    return int((timezone.now() + dt.timedelta(days=days)).timestamp())


def exchanged(token=TOKEN):
    return FakeResponse(200, {'access_token': token, 'token_type': 'bearer'})


def phone_state(*, status='CONNECTED', platform='CLOUD_API', on_biz_app=False, verification='VERIFIED', pid=PHONE):
    return FakeResponse(200, {
        'id': pid, 'status': status, 'platform_type': platform, 'code_verification_status': verification,
        'is_on_biz_app': on_biz_app, 'display_phone_number': '+54 9 11 5555-0000', 'verified_name': 'Clínica Sol',
        'quality_rating': 'GREEN',
    })


def es_routes(*, exchange=None, state=None, debug_response=None, phone_list=None, subscribed=None, register=None,
              waba=WABA, phone=PHONE):
    routes = {
        'oauth/access_token': exchange if exchange is not None else exchanged(),
        'debug_token': debug_response or debug(expires_at=0, data_access_expires_at=ts(90), granular_scopes=[
            {'scope': 'whatsapp_business_management', 'target_ids': [waba]},
            {'scope': 'whatsapp_business_messaging', 'target_ids': [waba]},
        ]),
        f'{waba}/phone_numbers': phone_list or phones(phone),
        f'{waba}/subscribed_apps': subscribed if subscribed is not None else apps(our_app()),
        phone: state if state is not None else phone_state(pid=phone),
    }
    if register is not None:
        routes[f'{phone}/register'] = register
    return routes


def paths(session: FakeSession) -> list[str]:
    return [call['url'].split('/', 4)[4] for call in session.calls]


def member(business, role='owner'):
    user = User.objects.create_user(username=f'{role}-{uuid.uuid4().hex[:8]}', password='x')
    Membership.objects.bulk_create([Membership(user=user, business=business, role=role)])
    client = APIClient()
    client.force_authenticate(user=user)
    client.cookies['bid'] = str(business.id)
    client.credentials(HTTP_X_BUSINESS_ID=str(business.id))
    return client, user


class _World:
    def make_world(self):
        self.business = _business()
        _reception(self.business)
        self.instance = make_instance(INSTANCE)
        self.client, self.user = member(self.business, 'owner')
        self.session = FakeSession(es_routes())
        # Sin sesión explícita el cliente usa `requests.request`: se desvía a la
        # sesión falsa vigente (nunca sale a la red).
        patcher = mock.patch.object(mg.requests, 'request', side_effect=lambda *a, **k: self.session.request(*a, **k))
        patcher.start()
        self.addCleanup(patcher.stop)
        # El throttle real se prueba aparte (test_post_endpoints_are_throttled).
        throttle = mock.patch.object(EmbeddedSignupThrottle, 'allow_request', return_value=True)
        throttle.start()
        self.addCleanup(throttle.stop)

    def use(self, **kwargs):
        self.session = FakeSession(es_routes(**kwargs))
        return self.session

    def start(self, client=None):
        response = (client or self.client).post(f'{BASE}attempts/', {}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def complete(self, attempt, *, client=None, code=CODE, event=es.EVENT_FINISH, waba=WABA, phone=PHONE, **extra):
        body = {'attempt_token': attempt['attempt_token'], 'code': code, 'event': event, 'waba_id': waba,
                'phone_number_id': phone, **extra}
        return (client or self.client).post(f"{BASE}attempts/{attempt['attempt_id']}/complete/", body, format='json')

    def signup(self, attempt) -> WhatsAppEmbeddedSignup:
        return WhatsAppEmbeddedSignup.objects.get(pk=attempt['attempt_id'])

    def assertNoSecrets(self, *texts):
        for text in texts:
            for secret in SECRETS:
                self.assertNotIn(secret, str(text))

    def assertNoSecretsAnywhere(self, *extra):
        audits = list(AccessAuditLog.objects.values_list('details', flat=True))
        rows = list(WhatsAppEmbeddedSignup.objects.values())
        self.assertNoSecrets(audits, rows, *extra)


_RealClient = mg.MetaGraphClient


@override_settings(**ES_SETTINGS)
class _Base(_World, TestCase):
    def setUp(self):
        self.make_world()


# ── Cliente Graph ────────────────────────────────────────────────────────────

@override_settings(**META_SETTINGS)
class GraphClientTests(TestCase):
    def client_for(self, routes):
        session = FakeSession(routes)
        return _RealClient(session=session), session

    def test_exchange_code_uses_app_credentials_without_bearer_or_redirect_uri(self):
        client, session = self.client_for({'oauth/access_token': exchanged()})
        self.assertEqual(client.exchange_code(CODE), TOKEN)
        call = session.calls[0]
        self.assertEqual(call['method'], 'GET')
        self.assertEqual(call['params'], {'client_id': APP_ID, 'client_secret': APP_SECRET, 'code': CODE})
        self.assertNotIn('Authorization', call['headers'])
        self.assertNotIn('redirect_uri', call['params'])
        self.assertFalse(call['allow_redirects'])

    def test_exchange_rejection_is_normalized_and_never_leaks(self):
        client, _ = self.client_for({'oauth/access_token': meta_error(400, 100, 36007)})
        with self.assertRaises(mg.MetaGraphError) as ctx:
            client.exchange_code(CODE)
        self.assertEqual(ctx.exception.code, mg.CODE_INVALID)
        self.assertFalse(ctx.exception.transient)
        for secret in SECRETS:
            self.assertNotIn(secret, str(ctx.exception))
            self.assertNotIn(secret, repr(ctx.exception.__dict__))

    def test_exchange_transient_failure_stays_transient(self):
        client, _ = self.client_for({'oauth/access_token': meta_error(500, 2, transient=True)})
        with self.assertRaises(mg.MetaGraphError) as ctx:
            client.exchange_code(CODE)
        self.assertTrue(ctx.exception.transient)

    def test_exchange_rejects_malformed_code_and_response_without_token(self):
        client, session = self.client_for({'oauth/access_token': FakeResponse(200, {'token_type': 'bearer'})})
        for bad in ('', 'short', 'x' * 3000, 'con espacio ' * 5, None, 123):
            with self.assertRaises(mg.MetaGraphError) as ctx:
                client.exchange_code(bad)
            self.assertEqual(ctx.exception.code, mg.INVALID_INPUT)
        self.assertEqual(session.calls, [])
        with self.assertRaises(mg.MetaGraphError) as ctx:
            client.exchange_code(CODE)
        self.assertEqual(ctx.exception.code, mg.INVALID_RESPONSE)

    def test_phone_number_state_reads_documented_fields(self):
        client, session = self.client_for({PHONE: phone_state(on_biz_app=True)})
        state = client.phone_number_state(PHONE, TOKEN)
        self.assertEqual((state.status, state.platform_type, state.code_verification_status, state.is_on_biz_app),
                         ('CONNECTED', 'CLOUD_API', 'VERIFIED', True))
        self.assertIn('is_on_biz_app', session.calls[0]['params']['fields'])
        self.assertEqual(session.calls[0]['headers']['Authorization'], f'Bearer {TOKEN}')

    def test_phone_number_state_rejects_other_id(self):
        client, _ = self.client_for({PHONE: phone_state(pid=PHONE_2)})
        with self.assertRaises(mg.MetaGraphError) as ctx:
            client.phone_number_state(PHONE, TOKEN)
        self.assertEqual(ctx.exception.code, mg.INVALID_RESPONSE)

    def test_register_phone_posts_json_and_validates_pin(self):
        client, session = self.client_for({f'{PHONE}/register': FakeResponse(200, {'success': True})})
        for bad in ('12345', '1234567', 'abcdef', None):
            with self.assertRaises(mg.MetaGraphError):
                client.register_phone(PHONE, TOKEN, bad)
        self.assertEqual(session.calls, [])
        self.assertTrue(client.register_phone(PHONE, TOKEN, '123456'))
        call = session.calls[0]
        self.assertEqual((call['method'], call['json']), ('POST', {'messaging_product': 'whatsapp', 'pin': '123456'}))

    def test_verify_can_require_explicit_scope_and_lists_waba_numbers(self):
        session = FakeSession({
            'debug_token': debug(granular_scopes=[
                {'scope': 'whatsapp_business_management'}, {'scope': 'whatsapp_business_messaging'},
            ]),
            f'{WABA}/phone_numbers': phones(PHONE, PHONE_2), f'{WABA}/subscribed_apps': apps(our_app()),
        })
        result = mg.verify_whatsapp_resources(token=TOKEN, waba_id=WABA, phone_number_id=PHONE, session=session)
        self.assertEqual(result.waba_phone_number_ids, tuple(sorted((PHONE, PHONE_2))))
        with self.assertRaises(mg.MetaGraphError) as ctx:
            mg.verify_whatsapp_resources(token=TOKEN, waba_id=WABA, phone_number_id=PHONE, session=session,
                                         require_explicit_scope=True)
        self.assertEqual(ctx.exception.code, mg.SCOPE_UNVERIFIED)


# ── Banderas y disponibilidad ────────────────────────────────────────────────

class FlagTests(_Base):
    @override_settings(WHATSAPP_EMBEDDED_SIGNUP_ENABLED=False)
    def test_disabled_flag_hides_every_endpoint_and_writes_nothing(self):
        attempt_id = uuid.uuid4()
        for method, url in (('get', BASE), ('post', f'{BASE}attempts/'), ('get', f'{BASE}attempts/{attempt_id}/'),
                            ('post', f'{BASE}attempts/{attempt_id}/complete/'),
                            ('post', f'{BASE}attempts/{attempt_id}/resume/')):
            self.assertEqual(getattr(self.client, method)(url, {}, format='json').status_code, 404, url)
        self.assertEqual(WhatsAppEmbeddedSignup.objects.count(), 0)
        self.assertEqual(self.session.calls, [])

    def test_flags_default_to_disabled(self):
        import os

        from config import settings as module
        self.assertNotIn('WHATSAPP_EMBEDDED_SIGNUP_ENABLED', os.environ)
        self.assertIs(module.WHATSAPP_EMBEDDED_SIGNUP_ENABLED, False)
        self.assertIs(module.WHATSAPP_COEXISTENCE_ENABLED, False)
        self.assertEqual(es.REGISTRATION_ALLOWED_STATUSES, frozenset())

    def test_post_endpoints_are_throttled_per_user(self):
        mock.patch.stopall()
        throttle = EmbeddedSignupThrottle()
        self.assertEqual(throttle.scope_attr, 'signup_throttle_scope')
        from django.conf import settings
        self.assertEqual(settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']['whatsapp_embedded_signup'], '5/minute')
        from django.core.cache import cache
        cache.clear()
        codes = [self.client.post(f'{BASE}attempts/', {}, format='json').status_code for _ in range(6)]
        self.assertEqual(codes, [201] * 5 + [429])
        self.assertEqual(self.client.get(BASE).status_code, 200)  # el GET no consume

    def test_readiness_exposes_only_public_values(self):
        response = self.client.get(BASE)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')
        body = response.json()
        self.assertTrue(body['can_connect'])
        self.assertEqual(body['meta']['app_id'], APP_ID)
        self.assertEqual(body['meta']['config_id'], CONFIG_ID)
        self.assertEqual(body['meta']['extras'], {'sessionInfoVersion': '3'})
        self.assertNoSecrets(response.content)

    @override_settings(WHATSAPP_COEXISTENCE_ENABLED=True)
    def test_readiness_offers_coexistence_only_when_enabled(self):
        extras = self.client.get(BASE).json()['meta']['extras']
        self.assertEqual(extras['featureType'], 'whatsapp_business_app_onboarding')

    def test_blockers_prevent_start(self):
        enable_reception_attention(self.business)
        body = self.client.get(BASE).json()
        self.assertEqual(body['blockers'], ['automatic_attention_must_be_paused'])
        response = self.client.post(f'{BASE}attempts/', {}, format='json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'embedded_signup_not_ready')

    @override_settings(WHATSAPP_EMBEDDED_SIGNUP_CONFIG_ID='')
    def test_missing_config_id_blocks(self):
        self.assertIn('not_configured', self.client.get(BASE).json()['blockers'])


# ── Estado para el panel del comercio (PR 2, aditivo) ────────────────────────

class ReadinessStateTests(_Base):
    def test_no_connection_and_no_active_attempt(self):
        body = self.client.get(BASE).json()
        self.assertEqual(body['connection'], {'channels': []})
        self.assertIsNone(body['active_attempt'])

    def test_completed_signup_shows_connected_number_without_ids_or_secrets(self):
        attempt = self.start()
        self.assertEqual(self.complete(attempt).status_code, 201)
        response = self.client.get(BASE)
        body = response.json()
        self.assertIsNone(body['active_attempt'])
        [channel] = body['connection']['channels']
        self.assertEqual(set(channel), {'id', 'display_phone_number', 'verified_name', 'onboarding_mode', 'source',
                                        'status'})
        self.assertEqual((channel['source'], channel['onboarding_mode'], channel['status']),
                         ('embedded_signup', 'cloud_api', 'active'))
        self.assertNotIn(WABA, response.content.decode())
        self.assertNotIn(PHONE, response.content.decode())
        self.assertNoSecrets(response.content)
        self.assertNotIn(attempt['attempt_token'], response.content.decode())

    def test_partial_signup_is_exposed_for_resume_after_reload(self):
        self.use(subscribed=[apps(), apps(), apps(), meta_error(500, 2, transient=True), apps(our_app())])
        attempt = self.start()
        self.assertEqual(self.complete(attempt).status_code, 202)
        active = self.client.get(BASE).json()['active_attempt']
        self.assertEqual((active['attempt_id'], active['status']), (attempt['attempt_id'], 'linked'))
        self.assertNotIn('attempt_token', active)
        other_admin, _ = member(self.business, 'admin')
        self.assertEqual(other_admin.get(BASE).json()['active_attempt']['attempt_id'], attempt['attempt_id'])

    def test_started_attempts_are_not_exposed(self):
        self.start()
        self.assertIsNone(self.client.get(BASE).json()['active_attempt'])

    def test_expired_resume_window_is_closed_lazily_and_hidden(self):
        self.use(state=phone_state(status='PENDING'))
        attempt = self.start()
        self.complete(attempt)
        WhatsAppEmbeddedSignup.objects.filter(pk=attempt['attempt_id']).update(
            lease_until=None, resume_deadline=timezone.now() - dt.timedelta(seconds=1))
        self.assertIsNone(self.client.get(BASE).json()['active_attempt'])
        self.assertEqual(self.signup(attempt).status, 'expired')

    def test_other_business_state_is_never_visible(self):
        attempt = self.start()
        self.complete(attempt)
        other = _business()
        _reception(other)
        other_client, _ = member(other, 'owner')
        body = other_client.get(BASE).json()
        self.assertEqual(body['connection'], {'channels': []})
        self.assertIsNone(body['active_attempt'])

    def test_start_response_does_not_carry_state(self):
        attempt = self.start()
        self.assertNotIn('connection', attempt['meta'])
        self.assertNotIn('active_attempt', attempt)


# ── Roles y aislamiento multitenant ──────────────────────────────────────────

class AccessTests(_Base):
    def test_admin_can_start_but_other_roles_cannot(self):
        admin, _ = member(self.business, 'admin')
        self.start(admin)
        for role in ('manager', 'staff', 'cashier'):
            client, _ = member(self.business, role)
            self.assertEqual(client.post(f'{BASE}attempts/', {}, format='json').status_code, 403, role)

    def test_platform_staff_without_membership_cannot_use_business_endpoints(self):
        client = APIClient()
        client.force_authenticate(user=_superadmin())
        client.credentials(HTTP_X_BUSINESS_ID=str(self.business.id))
        self.assertEqual(client.post(f'{BASE}attempts/', {}, format='json').status_code, 403)

    def test_other_business_header_is_rejected(self):
        other = _business()
        _reception(other)
        self.client.credentials(HTTP_X_BUSINESS_ID=str(other.id))
        self.assertEqual(self.client.post(f'{BASE}attempts/', {}, format='json').status_code, 403)

    def test_attempt_of_another_business_is_not_found(self):
        attempt = self.start()
        other = _business()
        _reception(other)
        other_client, _ = member(other, 'owner')
        self.assertEqual(other_client.get(f"{BASE}attempts/{attempt['attempt_id']}/").status_code, 404)
        self.assertEqual(self.complete(attempt, client=other_client).status_code, 404)
        self.assertEqual(self.session.calls, [])

    def test_attempt_token_is_required_bound_and_single_exposure(self):
        attempt = self.start()
        signup = self.signup(attempt)
        self.assertNotEqual(signup.attempt_token_digest, attempt['attempt_token'])
        self.assertNotIn(attempt['attempt_token'], str(WhatsAppEmbeddedSignup.objects.values().get()))
        status = self.client.get(f"{BASE}attempts/{attempt['attempt_id']}/").json()
        self.assertNotIn('attempt_token', status)
        forged = dict(attempt, attempt_token='x' * 43)
        response = self.complete(forged)
        self.assertEqual((response.status_code, response.json()['code']), (403, 'attempt_token_invalid'))
        self.assertEqual(self.session.calls, [])

    def test_another_owner_of_same_business_cannot_complete_my_attempt(self):
        attempt = self.start()
        other, _ = member(self.business, 'owner')
        self.assertEqual(self.complete(attempt, client=other).status_code, 403)
        self.assertEqual(self.session.calls, [])

    def test_inactive_membership_is_rejected_by_service(self):
        Membership.objects.filter(user=self.user).update(status=Membership.Status.INACTIVE)
        with self.assertRaises(es.EmbeddedSignupError) as ctx:
            es.start_attempt(business=self.business, actor=self.user)
        self.assertEqual(ctx.exception.status, 403)

    def test_body_is_strict(self):
        attempt = self.start()
        response = self.complete(attempt, business_id=999)
        self.assertEqual((response.status_code, response.json()['field']), (400, 'business_id'))
        for field, value in (('waba_id', '12ab'), ('phone_number_id', ''), ('event', 'CANCEL'), ('code', 'x')):
            response = self.complete(attempt, **{field: value}) if field != 'code' else self.complete(attempt, code=value)
            self.assertEqual(response.status_code, 400, field)
        self.assertEqual(self.session.calls, [])
        self.assertEqual(self.signup(attempt).status, 'started')


# ── Alta completa (Cloud API) ────────────────────────────────────────────────

class CompleteTests(_Base):
    def test_connected_number_completes_without_registration(self):
        attempt = self.start()
        with self.assertLogs(level='DEBUG') as logs:
            logging.getLogger('apps.leads').debug('probe')
            response = self.complete(attempt, meta_business_id='900000000000002')
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual((body['status'], body['onboarding_mode'], body['steps']['registration']),
                         ('completed', 'cloud_api', 'not_required'))
        self.assertEqual(body['steps']['webhook'], 'already_subscribed')
        signup = self.signup(attempt)
        self.assertEqual((signup.encrypted_access_token, signup.encrypted_registration_pin), ('', ''))
        self.assertEqual((signup.verified_waba_id, signup.verified_phone_number_id), (WABA, PHONE))
        channel = AgentChannel.objects.get(pk=signup.channel_id)
        self.assertEqual((channel.business_id, channel.waba_id, channel.phone_number_id), (self.business.pk, WABA, PHONE))
        self.assertEqual(channel.meta_verification['source'], 'embedded_signup')
        self.assertEqual(channel.meta_verification['onboarding_mode'], 'cloud_api')
        authorization = channel.whatsapp_authorization
        self.assertEqual((authorization.owner_business_id, authorization.get_token()), (self.business.pk, TOKEN))
        called = paths(self.session)
        self.assertEqual(called.count('oauth/access_token'), 1)
        self.assertFalse(any(p.endswith('/register') for p in called))
        self.assertFalse(any(c['method'] == 'POST' for c in self.session.calls))
        actions = set(AccessAuditLog.objects.values_list('action', flat=True))
        self.assertTrue({'WHATSAPP_CHANNEL_LINKED', 'WHATSAPP_AUTHORIZATION_CREATED', 'WHATSAPP_WEBHOOK_SUBSCRIBED',
                         'WHATSAPP_EMBEDDED_SIGNUP_COMPLETED'} <= actions)
        linked = AccessAuditLog.objects.get(action='WHATSAPP_CHANNEL_LINKED')
        self.assertEqual((linked.actor_id, linked.details['source']), (self.user.pk, 'embedded_signup'))
        self.assertNoSecretsAnywhere(response.content, logs.output)
        self.assertNotIn(attempt['attempt_token'], ''.join(logs.output))

    def test_same_code_replay_returns_state_without_meta(self):
        attempt = self.start()
        self.assertEqual(self.complete(attempt).status_code, 201)
        calls = len(self.session.calls)
        replay = self.complete(attempt)
        self.assertEqual((replay.status_code, replay.json()['status']), (200, 'completed'))
        self.assertEqual(len(self.session.calls), calls)

    def test_code_cannot_be_reused_in_another_attempt(self):
        first = self.start()
        self.complete(first)
        calls = len(self.session.calls)
        second = self.start()
        response = self.complete(second)
        self.assertEqual((response.status_code, response.json()['code']), (409, 'code_already_used'))
        self.assertEqual(len(self.session.calls), calls)

    def test_attempt_cannot_be_used_with_a_second_code(self):
        attempt = self.start()
        self.complete(attempt)
        response = self.complete(attempt, code=CODE_2)
        self.assertEqual((response.status_code, response.json()['code']), (409, 'attempt_already_used'))

    def test_expired_attempt_is_closed_without_meta(self):
        attempt = self.start()
        WhatsAppEmbeddedSignup.objects.filter(pk=attempt['attempt_id']).update(
            expires_at=timezone.now() - dt.timedelta(seconds=1))
        response = self.complete(attempt)
        self.assertEqual((response.status_code, response.json()['code']), (409, 'attempt_expired'))
        self.assertEqual(self.signup(attempt).status, 'expired')
        self.assertEqual(self.session.calls, [])

    def test_blocker_appearing_before_complete_keeps_code_unspent(self):
        attempt = self.start()
        enable_reception_attention(self.business)
        response = self.complete(attempt)
        self.assertEqual((response.status_code, response.json()['code']), (409, 'embedded_signup_not_ready'))
        self.assertEqual(self.session.calls, [])
        self.assertEqual(self.signup(attempt).status, 'started')

    def test_cancel_records_meta_step_and_closes(self):
        attempt = self.start()
        response = self.client.post(f"{BASE}attempts/{attempt['attempt_id']}/cancel/", {
            'attempt_token': attempt['attempt_token'], 'event': 'CANCEL', 'current_step': 'PHONE_NUMBER_SETUP',
        }, format='json')
        self.assertEqual(response.status_code, 200)
        signup = self.signup(attempt)
        self.assertEqual((signup.status, signup.cancel_step), ('canceled', 'PHONE_NUMBER_SETUP'))
        self.assertEqual(self.complete(attempt).status_code, 409)
        self.assertEqual(self.session.calls, [])


# ── Lo que declara el navegador se verifica en Meta ─────────────────────────

class VerificationTests(_Base):
    def assertFailed(self, response, attempt, code, *, http=422):
        self.assertEqual(response.status_code, http, response.content)
        self.assertEqual(response.json()['error']['code'], code)
        signup = self.signup(attempt)
        self.assertEqual((signup.status, signup.failure_code, signup.encrypted_access_token), ('failed', code, ''))
        self.assertFalse(AgentChannel.objects.exists())
        self.assertFalse(WhatsAppAuthorization.objects.exists())
        self.assertNoSecretsAnywhere(response.content)

    def test_rejected_code_fails_without_storing_anything(self):
        self.use(exchange=meta_error(400, 100))
        attempt = self.start()
        self.assertFailed(self.complete(attempt), attempt, mg.CODE_INVALID)
        self.assertEqual(paths(self.session), ['oauth/access_token'])

    def test_uncertain_exchange_is_not_retried(self):
        self.use(exchange=meta_error(500, 2, transient=True))
        attempt = self.start()
        self.assertFailed(self.complete(attempt), attempt, 'exchange_outcome_unknown')
        self.assertEqual(self.client.post(f"{BASE}attempts/{attempt['attempt_id']}/resume/").status_code, 422)
        self.assertEqual(paths(self.session), ['oauth/access_token'])

    def test_forged_waba_outside_token_scope_is_rejected(self):
        self.use(debug_response=debug(expires_at=0, data_access_expires_at=ts(90), granular_scopes=[
            {'scope': 'whatsapp_business_management', 'target_ids': [WABA_2]},
            {'scope': 'whatsapp_business_messaging', 'target_ids': [WABA_2]},
        ]))
        attempt = self.start()
        self.assertFailed(self.complete(attempt), attempt, mg.SCOPE_NOT_GRANTED)

    def test_universal_scope_is_not_enough(self):
        self.use(debug_response=debug(granular_scopes=[
            {'scope': 'whatsapp_business_management'}, {'scope': 'whatsapp_business_messaging'},
        ]))
        attempt = self.start()
        self.assertFailed(self.complete(attempt), attempt, mg.SCOPE_UNVERIFIED)

    def test_forged_phone_outside_waba_is_rejected(self):
        self.use(phone_list=phones(PHONE_2))
        attempt = self.start()
        self.assertFailed(self.complete(attempt), attempt, mg.PHONE_NOT_IN_WABA)

    def test_declared_event_must_match_meta_state(self):
        self.use(state=phone_state(on_biz_app=True))
        attempt = self.start()
        self.assertFailed(self.complete(attempt), attempt, 'onboarding_mode_mismatch')


# ── Registro del número: deshabilitado hasta tener evidencia ────────────────

class RegistrationTests(_Base):
    def test_unconfirmed_state_never_registers_and_waits(self):
        self.use(state=phone_state(status='PENDING'))
        attempt = self.start()
        response = self.complete(attempt)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()['error']['code'], 'registration_state_unknown')
        signup = self.signup(attempt)
        self.assertEqual(signup.status, 'exchanged')
        self.assertTrue(signup.encrypted_access_token.startswith('gAAAAA'))
        self.assertEqual(signup.encrypted_registration_pin, '')
        self.assertFalse(any(p.endswith('/register') for p in paths(self.session)))
        self.assertFalse(AgentChannel.objects.exists())

    def test_coexistence_number_is_never_registered(self):
        plan = es._registration_plan(es.Mode.COEXISTENCE, mg.PhoneNumberState(
            PHONE, 'PENDING', 'CLOUD_API', 'VERIFIED', True, None, None, None))
        self.assertEqual(plan[:2], (es.Registration.NOT_REQUIRED, es.Status.REGISTERED))
        self.assertIsNone(plan[2])

    @mock.patch.object(es, 'REGISTRATION_ALLOWED_STATUSES', frozenset({'PENDING'}))
    def test_registration_logic_when_a_state_is_confirmed(self):
        # Solo prueba la lógica: la lista real está vacía en el PR 1.
        self.use(state=[phone_state(status='PENDING'), phone_state(status='CONNECTED')],
                 register=FakeResponse(200, {'success': True}))
        attempt = self.start()
        response = self.complete(attempt)
        self.assertEqual(response.status_code, 201, response.content)
        signup = self.signup(attempt)
        self.assertEqual((signup.registration, signup.registration_attempts), ('performed', 1))
        self.assertTrue(signup.encrypted_registration_pin.startswith('gAAAAA'))
        register = [c for c in self.session.calls if c['url'].endswith('/register')]
        self.assertEqual(len(register), 1)
        self.assertRegex(register[0]['json']['pin'], r'^[0-9]{6}$')
        self.assertNoSecretsAnywhere(response.content, register[0]['json']['pin'])

    @mock.patch.object(es, 'REGISTRATION_ALLOWED_STATUSES', frozenset({'PENDING'}))
    def test_uncertain_registration_rereads_state_instead_of_calling_again(self):
        self.use(state=[phone_state(status='PENDING'), phone_state(status='CONNECTED')],
                 register=meta_error(500, 2, transient=True))
        attempt = self.start()
        self.assertEqual(self.complete(attempt).status_code, 202)
        signup = self.signup(attempt)
        self.assertEqual((signup.status, signup.registration_attempts), ('registering', 1))
        response = self.client.post(f"{BASE}attempts/{attempt['attempt_id']}/resume/")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(sum(c['url'].endswith('/register') for c in self.session.calls), 1)


# ── Coexistencia ─────────────────────────────────────────────────────────────

class CoexistenceTests(_Base):
    def test_disabled_coexistence_is_rejected_before_spending_the_code(self):
        attempt = self.start()
        response = self.complete(attempt, event=es.EVENT_FINISH_COEXISTENCE)
        self.assertEqual((response.status_code, response.json()['code']), (409, 'coexistence_disabled'))
        self.assertEqual(self.session.calls, [])
        self.assertEqual(self.signup(attempt).status, 'failed')

    @override_settings(WHATSAPP_COEXISTENCE_ENABLED=True)
    def test_enabled_coexistence_links_without_registration_and_blocks_autoreply(self):
        self.use(state=phone_state(on_biz_app=True))
        attempt = self.start()
        response = self.complete(attempt, event=es.EVENT_FINISH_COEXISTENCE)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()['onboarding_mode'], 'coexistence')
        self.assertFalse(any(p.endswith('/register') for p in paths(self.session)))
        from .test_receptionist_config_03a import complete as complete_config
        config = ReceptionistConfig.objects.create(business=self.business, **complete_config(), status='ready')
        with self.assertRaises(rc.ReceptionistConfigError) as ctx:
            rc.update_receptionist_config(
                self.business, {'automatic_attention_enabled': True, 'expected_version': config.version},
                actor=_superadmin(), source=rc.SOURCE_PLATFORM_ADMIN,
            )
        self.assertEqual(ctx.exception.code, 'coexistence_autoreply_not_supported')


# ── Aislamiento por WABA (ambos orígenes) ────────────────────────────────────

class WabaIsolationTests(_Base):
    def foreign_channel(self, *, waba=WABA, phone=PHONE_2):
        other = _business()
        _reception(other)
        return AgentChannel.objects.create(business=other, agent_instance=self.instance, phone_number_id=phone,
                                           waba_id=waba), other

    def test_signup_on_waba_of_another_client_fails(self):
        self.foreign_channel()
        attempt = self.start()
        response = self.complete(attempt)
        self.assertEqual(response.json()['error']['code'], 'waba_shared_with_other_client')
        self.assertFalse(AgentChannel.objects.filter(business=self.business).exists())

    def test_foreign_channel_of_a_waba_number_without_waba_id_also_counts(self):
        self.foreign_channel(waba='', phone=PHONE_2)
        self.use(phone_list=phones(PHONE, PHONE_2))
        attempt = self.start()
        self.assertEqual(self.complete(attempt).json()['error']['code'], 'waba_shared_with_other_client')

    def assisted(self):
        return wl.link_whatsapp_channel(business=self.business, waba_id=WABA, phone_number_id=PHONE, token=TOKEN,
                                        actor=_superadmin(), reason='Alta asistida', source=wl.SOURCE_ASSISTED,
                                        session=FakeSession(es_routes()))

    def test_assisted_link_keeps_sharing_a_platform_waba(self):
        # Semántica previa preservada: la WABA de plataforma sirve a varios comercios.
        self.foreign_channel()
        self.assertEqual(self.assisted().outcome, 'linked')
        self.assertEqual(AgentChannel.objects.filter(waba_id=WABA, is_active=True).count(), 2)

    def test_assisted_link_respects_a_waba_linked_by_embedded_signup(self):
        channel, other = self.foreign_channel()
        WhatsAppEmbeddedSignup.objects.create(business=other, attempt_token_digest='x', status='completed',
                                              verified_waba_id=WABA, verified_phone_number_id=PHONE_2,
                                              channel=channel, expires_at=timezone.now())
        with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
            self.assisted()
        self.assertEqual(ctx.exception.code, 'waba_shared_with_other_client')
        AgentChannel.objects.filter(pk=channel.pk).update(meta_verification={'source': 'embedded_signup'})
        WhatsAppEmbeddedSignup.objects.all().delete()
        with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
            self.assisted()
        self.assertEqual(ctx.exception.code, 'waba_shared_with_other_client')

    def test_assisted_link_waits_for_another_clients_signup(self):
        other = _business()
        _reception(other)
        WhatsAppEmbeddedSignup.objects.create(business=other, attempt_token_digest='x', status='exchanged',
                                              verified_waba_id=WABA, verified_phone_number_id=PHONE_2,
                                              expires_at=timezone.now())
        with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
            wl.link_whatsapp_channel(business=self.business, waba_id=WABA, phone_number_id=PHONE, token=TOKEN,
                                     actor=_superadmin(), reason='Alta asistida', source=wl.SOURCE_ASSISTED,
                                     session=FakeSession(es_routes()))
        self.assertEqual(ctx.exception.code, 'signup_in_progress')

    def test_reservations_are_unique_while_in_flight(self):
        WhatsAppEmbeddedSignup.objects.create(business=self.business, attempt_token_digest='x', status='linked',
                                              verified_waba_id=WABA, verified_phone_number_id=PHONE,
                                              expires_at=timezone.now())
        with self.assertRaises(IntegrityError), transaction.atomic():
            WhatsAppEmbeddedSignup.objects.create(business=_business(), attempt_token_digest='y', status='exchanged',
                                                  verified_waba_id=WABA_2, verified_phone_number_id=PHONE,
                                                  expires_at=timezone.now())

    def test_token_cannot_survive_a_terminal_state(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            WhatsAppEmbeddedSignup.objects.create(business=self.business, attempt_token_digest='x', status='failed',
                                                  encrypted_access_token='gAAAAAxyz', expires_at=timezone.now())


@override_settings(AGENT_SECRET_ENCRYPTION_KEY=TEST_KEY)
class WritePathIsolationTests(_Base):
    """Una WABA vinculada por Embedded Signup no se comparte por NINGUNA vía de
    escritura; la WABA de plataforma (sin Embedded Signup) sigue compartible."""

    NEW_PHONE = '5550001111'

    def setUp(self):
        super().setUp()
        self.other = _business()
        _reception(self.other)
        self.es_channel = AgentChannel.objects.create(business=self.other, agent_instance=self.instance,
                                                      phone_number_id=PHONE_2, waba_id=WABA)
        WhatsAppEmbeddedSignup.objects.create(business=self.other, attempt_token_digest='x', status='completed',
                                              verified_waba_id=WABA, verified_phone_number_id=PHONE_2,
                                              channel=self.es_channel, expires_at=timezone.now())
        self.staff = _superadmin()
        self.staff.email = f'staff-{uuid.uuid4().hex[:8]}@x.test'
        self.staff.save(update_fields=['email'])

    def own_channel(self, phone=PHONE, waba=''):
        return AgentChannel.objects.create(business=self.business, agent_instance=self.instance,
                                           phone_number_id=phone, waba_id=waba)

    def provision(self, *args, env=None):
        environ = {k: v for k, v in os.environ.items() if k not in ('WHATSAPP_PROVISION_TOKEN', 'AGENT_PROVISION_SECRET')}
        environ.update(env or {})
        with mock.patch.dict(os.environ, environ, clear=True), mock.patch('sys.stdin', io.StringIO('')):
            call_command('provision_agent', '--external-id', self.instance.external_id, *args,
                         stdout=io.StringIO(), stderr=io.StringIO())

    def test_internal_association_service_rejects_the_es_waba(self):
        channel = self.own_channel()
        platform = wa.create_whatsapp_authorization(token=TOKEN, actor=self.staff, platform=True)
        for associate in (wa.associate_channel, wa._associate_channel):
            with self.subTest(associate=associate.__name__), self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
                associate(channel_id=channel.pk, authorization_id=platform.pk, waba_id=WABA, actor=self.staff)
            self.assertEqual(ctx.exception.code, 'waba_shared_with_other_client')
        channel.refresh_from_db()
        self.assertEqual((channel.waba_id, channel.whatsapp_authorization_id), ('', None))

    def test_internal_association_waits_for_an_in_flight_signup(self):
        WhatsAppEmbeddedSignup.objects.create(business=self.other, attempt_token_digest='y', status='registered',
                                              verified_waba_id=WABA_2, verified_phone_number_id='5559998888',
                                              expires_at=timezone.now())
        channel = self.own_channel()
        platform = wa.create_whatsapp_authorization(token=TOKEN, actor=self.staff, platform=True)
        with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
            wa.associate_channel(channel_id=channel.pk, authorization_id=platform.pk, waba_id=WABA_2, actor=self.staff)
        self.assertEqual(ctx.exception.code, 'signup_in_progress')

    def test_platform_waba_without_embedded_signup_is_still_shared(self):
        WhatsAppEmbeddedSignup.objects.all().delete()  # el canal ajeno pasa a ser asistido
        channel = self.own_channel()
        platform = wa.create_whatsapp_authorization(token=TOKEN, actor=self.staff, platform=True)
        wa.associate_channel(channel_id=channel.pk, authorization_id=platform.pk, waba_id=WABA, actor=self.staff)
        self.assertEqual(AgentChannel.objects.filter(waba_id=WABA, is_active=True).values('business').distinct().count(), 2)

    def test_provision_command_link_rejects_the_es_waba(self):
        with self.assertRaises(CommandError) as ctx:
            self.provision('--business-id', str(self.business.pk), '--phone-number-id', self.NEW_PHONE,
                           '--waba-id', WABA, '--actor-email', self.staff.email,
                           '--create-whatsapp-authorization', '--platform-whatsapp-authorization',
                           env={'WHATSAPP_PROVISION_TOKEN': TOKEN})
        self.assertIn('waba_shared_with_other_client', str(ctx.exception))
        # Todo revertido: ni canal ni autorización.
        self.assertFalse(AgentChannel.objects.filter(phone_number_id=self.NEW_PHONE).exists())
        self.assertFalse(WhatsAppAuthorization.objects.exists())

    def test_provision_command_channel_rejects_a_reserved_number(self):
        WhatsAppEmbeddedSignup.objects.create(business=self.other, attempt_token_digest='y', status='exchanged',
                                              verified_waba_id=WABA_2, verified_phone_number_id=self.NEW_PHONE,
                                              expires_at=timezone.now())
        with self.assertRaises(CommandError) as ctx:
            self.provision('--business-id', str(self.business.pk), '--phone-number-id', self.NEW_PHONE)
        self.assertIn('signup_in_progress', str(ctx.exception))
        self.assertFalse(AgentChannel.objects.filter(phone_number_id=self.NEW_PHONE).exists())

    def test_model_save_is_a_safety_net_for_admin_and_shell(self):
        with self.assertRaises(ValidationError):
            self.own_channel(waba=WABA)
        channel = self.own_channel()
        channel.waba_id = WABA
        with self.assertRaises(ValidationError):
            channel.save()  # como lo guarda el admin de Django
        # Desactivar o actualizar evidencia no se bloquea.
        AgentChannel.objects.filter(pk=channel.pk).update(waba_id=WABA)
        channel.refresh_from_db()
        channel.is_active, channel.deactivated_at = False, timezone.now()
        channel.save(update_fields=['is_active', 'deactivated_at'])

class AdminWriteIsolationTests(_Base):
    """Admin de Django: el formulario lo informa y `save()` lo garantiza."""

    def setUp(self):
        super().setUp()
        self.other = _business()
        _reception(self.other)
        es_channel = AgentChannel.objects.create(business=self.other, agent_instance=self.instance,
                                                 phone_number_id=PHONE_2, waba_id=WABA)
        WhatsAppEmbeddedSignup.objects.create(business=self.other, attempt_token_digest='x', status='completed',
                                              verified_waba_id=WABA, verified_phone_number_id=PHONE_2,
                                              channel=es_channel, expires_at=timezone.now())
        admin_user = User.objects.create_superuser(username=f'admin-{uuid.uuid4().hex[:8]}', password='x',
                                                   email='admin@x.test')
        self.web = DjangoClient()
        self.web.force_login(admin_user)

    def post(self, waba, phone='5550002222'):
        return self.web.post(reverse('admin:leads_agentchannel_add'), {
            'provider': AgentChannel.Provider.WHATSAPP_CLOUD, 'phone_number_id': phone,
            'agent_instance': self.instance.pk, 'business': self.business.pk, 'waba_id': waba, 'is_active': 'on',
        })

    def test_admin_add_on_the_es_waba_is_a_form_error_and_writes_nothing(self):
        response = self.post(WABA)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Embedded Signup')
        self.assertFalse(AgentChannel.objects.filter(business=self.business).exists())

    def test_admin_add_on_a_free_or_platform_waba_still_works(self):
        WhatsAppEmbeddedSignup.objects.all().delete()  # el canal ajeno pasa a ser asistido (WABA de plataforma)
        response = self.post(WABA)
        self.assertEqual(response.status_code, 302, response.content[:500])
        self.assertTrue(AgentChannel.objects.filter(business=self.business, waba_id=WABA).exists())

    def test_admin_form_bypass_is_still_rejected_by_save(self):
        # Aunque el formulario no lo detecte (p. ej. el alta ajena aparece
        # después del clean), save() lo rechaza bajo el lock.
        with mock.patch('apps.leads.admin.embedded_signup_claim', return_value=None):
            with self.assertRaises(ValidationError):
                self.post(WABA)
        self.assertFalse(AgentChannel.objects.filter(business=self.business).exists())

# ── Recuperación y lease ─────────────────────────────────────────────────────

class RecoveryTests(_Base):
    def test_failed_subscription_is_resumed_from_the_linked_step(self):
        self.use(subscribed=[apps(), apps(), apps(), meta_error(500, 2, transient=True), apps(our_app())])
        attempt = self.start()
        response = self.complete(attempt)
        self.assertEqual(response.status_code, 202, response.content)
        signup = self.signup(attempt)
        self.assertEqual((signup.status, signup.failed_step, signup.retryable), ('linked', 'subscribe', True))
        self.assertIsNotNone(signup.channel_id)
        self.assertEqual(signup.encrypted_access_token, '')
        exchanges = paths(self.session).count('oauth/access_token')
        response = self.client.post(f"{BASE}attempts/{attempt['attempt_id']}/resume/")
        self.assertEqual((response.status_code, response.json()['status']), (201, 'completed'))
        self.assertEqual(paths(self.session).count('oauth/access_token'), exchanges)
        self.assertEqual(AgentChannel.objects.filter(business=self.business).count(), 1)

    def test_link_interrupted_after_commit_resumes_as_already_linked(self):
        attempt = self.start()
        original = es._step_subscribe
        with mock.patch.object(es, '_step_link', side_effect=self._link_then_crash):
            self.complete(attempt)
        signup = self.signup(attempt)
        self.assertEqual(signup.status, 'registered')
        self.assertEqual(AgentChannel.objects.count(), 1)
        self.assertIs(es._step_subscribe, original)
        WhatsAppEmbeddedSignup.objects.filter(pk=signup.pk).update(lease_until=None)
        response = self.client.post(f"{BASE}attempts/{attempt['attempt_id']}/resume/")
        self.assertEqual(response.json()['status'], 'completed', response.content)
        self.assertEqual(AgentChannel.objects.count(), 1)
        self.assertEqual(AccessAuditLog.objects.filter(action='WHATSAPP_CHANNEL_LINKED').count(), 2)

    def _link_then_crash(self, signup, generation, *, actor, session):
        wl.link_whatsapp_channel(
            business=signup.business, waba_id=signup.verified_waba_id, phone_number_id=signup.verified_phone_number_id,
            token=es._token(signup), actor=actor, reason=es.LINK_REASON, source=wl.SOURCE_EMBEDDED_SIGNUP,
            session=session, onboarding_mode=signup.onboarding_mode,
        )
        return False  # el proceso "muere" antes de registrar el paso

    def test_stale_worker_cannot_write_after_losing_the_lease(self):
        attempt = self.start()

        def steal(*args, **kwargs):
            WhatsAppEmbeddedSignup.objects.filter(pk=attempt['attempt_id']).update(
                lease_generation=999, lease_until=timezone.now() + dt.timedelta(minutes=2))
            return real_verify(*args, **kwargs)

        real_verify = mg.verify_whatsapp_resources
        with mock.patch.object(mg, 'verify_whatsapp_resources', side_effect=steal):
            self.complete(attempt)
        signup = self.signup(attempt)
        self.assertEqual((signup.status, signup.lease_generation, signup.verified_waba_id), ('exchanged', 999, ''))
        self.assertFalse(AgentChannel.objects.exists())

    def test_resume_is_refused_while_another_worker_holds_the_lease(self):
        self.use(state=phone_state(status='PENDING'))
        attempt = self.start()
        self.complete(attempt)
        WhatsAppEmbeddedSignup.objects.filter(pk=attempt['attempt_id']).update(
            lease_until=timezone.now() + dt.timedelta(minutes=1))
        response = self.client.post(f"{BASE}attempts/{attempt['attempt_id']}/resume/")
        self.assertEqual((response.status_code, response.json()['code']), (409, 'signup_in_progress'))

    def test_interrupted_exchange_is_closed_as_unknown(self):
        attempt = self.start()
        WhatsAppEmbeddedSignup.objects.filter(pk=attempt['attempt_id']).update(
            status='exchanging', code_digest='a' * 64, lease_until=timezone.now() - dt.timedelta(seconds=1))
        status = self.client.get(f"{BASE}attempts/{attempt['attempt_id']}/").json()
        self.assertEqual((status['status'], status['error']['code']), ('failed', 'exchange_outcome_unknown'))


# ── Limpieza de secretos ─────────────────────────────────────────────────────

class CleanupTests(_Base):
    def test_purge_closes_expired_attempts_and_clears_secrets(self):
        self.use(state=phone_state(status='PENDING'))
        waiting = self.start()
        self.complete(waiting)
        stale = self.start()
        WhatsAppEmbeddedSignup.objects.filter(pk=waiting['attempt_id']).update(
            resume_deadline=timezone.now() - dt.timedelta(seconds=1))
        WhatsAppEmbeddedSignup.objects.filter(pk=stale['attempt_id']).update(
            expires_at=timezone.now() - dt.timedelta(seconds=1))
        out = io.StringIO()
        call_command('purge_whatsapp_signup_secrets', stdout=out)
        self.assertIn('expired_resumable=1', out.getvalue())
        waiting_row, stale_row = self.signup(waiting), self.signup(stale)
        self.assertEqual((waiting_row.status, waiting_row.encrypted_access_token), ('expired', ''))
        self.assertEqual(stale_row.status, 'expired')
        self.assertEqual(es.purge_expired_signups(), {'expired_started': 0, 'failed_exchanging': 0,
                                                       'expired_resumable': 0, 'pins_cleared': 0})

    def test_purge_never_touches_a_leased_attempt(self):
        attempt = self.start()
        WhatsAppEmbeddedSignup.objects.filter(pk=attempt['attempt_id']).update(
            status='exchanging', lease_until=timezone.now() + dt.timedelta(minutes=1))
        es.purge_expired_signups()
        self.assertEqual(self.signup(attempt).status, 'exchanging')

    def test_celery_task_is_scheduled(self):
        from django.conf import settings
        from apps.leads.tasks import purge_whatsapp_signup_secrets
        names = {entry['task'] for entry in settings.CELERY_BEAT_SCHEDULE.values()}
        self.assertIn('leads.purge_whatsapp_signup_secrets', names)
        self.assertEqual(purge_whatsapp_signup_secrets.name, 'leads.purge_whatsapp_signup_secrets')


# ── Concurrencia con PostgreSQL real ─────────────────────────────────────────

@override_settings(**ES_SETTINGS)
class ConcurrencyTests(_World, TransactionTestCase):
    available_apps = list(__import__('django.conf', fromlist=['settings']).settings.INSTALLED_APPS)

    def setUp(self):
        self.make_world()

    def _parallel(self, *targets):
        barrier = threading.Barrier(len(targets))
        results, errors = [None] * len(targets), []

        def run(index, target):
            try:
                barrier.wait(timeout=10)
                results[index] = target()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=(i, t)) for i, t in enumerate(targets)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [])
        return results

    def _hold_waba(self, waba, ready, release, write):
        """Toma el lock de la WABA en otra conexión, escribe y espera para confirmar."""
        def run():
            try:
                with transaction.atomic():
                    lock_waba(waba)
                    write()
                    ready.set()
                    release.wait(10)
            finally:
                connection.close()
        thread = threading.Thread(target=run)
        thread.start()
        self.assertTrue(ready.wait(10))
        return thread

    def _save_in_thread(self, channel, outcome, done):
        def run():
            try:
                channel.save()
                outcome.append('saved')
            except ValidationError:
                outcome.append('rejected')
            finally:
                done.set()
                connection.close()
        thread = threading.Thread(target=run)
        thread.start()
        return thread

    def test_model_save_waits_for_an_in_flight_reservation_under_the_waba_lock(self):
        other = _business()
        _reception(other)
        ready, release, done, outcome = threading.Event(), threading.Event(), threading.Event(), []
        holder = self._hold_waba(WABA, ready, release, lambda: WhatsAppEmbeddedSignup.objects.create(
            business=other, attempt_token_digest='x', status='exchanged', verified_waba_id=WABA,
            verified_phone_number_id=PHONE_2, expires_at=timezone.now()))
        saver = self._save_in_thread(AgentChannel(business=self.business, agent_instance=self.instance,
                                                  phone_number_id=PHONE, waba_id=WABA), outcome, done)
        # Bloqueado por el lock de la WABA: sin el lock vería "sin reserva" y guardaría.
        self.assertFalse(done.wait(1.0))
        release.set()
        holder.join(10)
        saver.join(10)
        self.assertEqual(outcome, ['rejected'])
        self.assertFalse(AgentChannel.objects.filter(business=self.business).exists())

    def test_reservation_waits_for_an_admin_save_and_then_fails(self):
        other = _business()
        _reception(other)
        other_client, _ = member(other, 'owner')
        ready, release = threading.Event(), threading.Event()
        holder = self._hold_waba(WABA, ready, release, lambda: AgentChannel(
            business=self.business, agent_instance=self.instance, phone_number_id=PHONE, waba_id=WABA).save())
        attempt = self.start(other_client)
        self.session = FakeSession(es_routes(phone_list=phones(PHONE, PHONE_2)))
        self.session.routes[PHONE_2] = [phone_state(pid=PHONE_2)]
        results = []
        worker = threading.Thread(target=lambda: (results.append(
            self.complete(attempt, client=other_client, phone=PHONE_2).json()), connection.close()))
        worker.start()
        worker.join(1.0)
        self.assertTrue(worker.is_alive())  # la reserva espera el lock de la WABA
        release.set()
        holder.join(10)
        worker.join(30)
        self.assertEqual(WhatsAppEmbeddedSignup.objects.get().failure_code, 'waba_shared_with_other_client')
        self.assertFalse(AgentChannel.objects.filter(business=other).exists())

    def test_double_submit_of_the_same_code_exchanges_once(self):
        attempt = self.start()
        responses = self._parallel(lambda: self.complete(attempt), lambda: self.complete(attempt))
        self.assertEqual(paths(self.session).count('oauth/access_token'), 1)
        codes = sorted(r.status_code for r in responses)
        # Uno hace el alta (201); el otro ve el mismo intento en curso (202) o ya completo (200).
        self.assertEqual(codes.count(201), 1, [r.json() for r in responses])
        self.assertTrue(set(codes) - {201} <= {200, 202}, codes)
        self.assertEqual(AgentChannel.objects.count(), 1)

    def test_two_clients_racing_for_one_waba_link_only_one(self):
        other = _business()
        _reception(other)
        other_client, _ = member(other, 'owner')
        first, second = self.start(), self.start(other_client)
        # Cada intento con su propio código y su propio número de la misma WABA.
        self.session = FakeSession(es_routes(phone_list=phones(PHONE, PHONE_2)))
        self.session.routes[PHONE_2] = [phone_state(pid=PHONE_2)]
        self._parallel(lambda: self.complete(first), lambda: self.complete(second, client=other_client, code=CODE_2,
                                                                              phone=PHONE_2))
        active = AgentChannel.objects.filter(is_active=True, waba_id=WABA)
        self.assertEqual(active.values('business').distinct().count(), 1)
        codes = set(WhatsAppEmbeddedSignup.objects.values_list('failure_code', flat=True))
        self.assertTrue(codes & {'waba_shared_with_other_client', 'signup_in_progress'}, codes)

    def test_embedded_signup_and_assisted_link_racing_for_one_waba(self):
        other = _business()
        _reception(other)
        staff = _superadmin()
        attempt = self.start()
        self.session = FakeSession(es_routes(phone_list=phones(PHONE, PHONE_2)))
        assisted_session = FakeSession(es_routes(phone_list=phones(PHONE, PHONE_2)))
        assisted_session.routes[PHONE_2] = [phone_state(pid=PHONE_2)]

        def assisted():
            try:
                return wl.link_whatsapp_channel(business=other, waba_id=WABA, phone_number_id=PHONE_2, token=TOKEN,
                                                actor=staff, reason='Alta asistida', source=wl.SOURCE_ASSISTED,
                                                session=assisted_session).outcome
            except wa.WhatsAppAuthorizationError as exc:
                return exc.code

        self._parallel(lambda: self.complete(attempt), assisted)
        es_linked = AgentChannel.objects.filter(is_active=True, waba_id=WABA, embedded_signups__status='completed')
        if es_linked.exists():
            # Si Embedded Signup vinculó, nadie más quedó en la WABA.
            self.assertEqual(AgentChannel.objects.filter(is_active=True, waba_id=WABA).values('business').distinct()
                             .count(), 1)
        else:
            self.assertEqual(WhatsAppEmbeddedSignup.objects.get().failure_code, 'waba_shared_with_other_client')

# ── Migración ────────────────────────────────────────────────────────────────

class MigrationTests(TransactionTestCase):
    available_apps = ConcurrencyTests.available_apps

    def test_migration_applies_and_rolls_back(self):
        executor = MigrationExecutor(connection)
        executor.migrate([('leads', '0018_agent_instance_dedicated_business')])
        with connection.cursor() as cursor:
            tables = connection.introspection.table_names(cursor)
        self.assertNotIn('leads_whatsappembeddedsignup', tables)
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())
        with connection.cursor() as cursor:
            self.assertIn('leads_whatsappembeddedsignup', connection.introspection.table_names(cursor))
            constraints = connection.introspection.get_constraints(cursor, 'leads_agentchannel')
        # La migración no toca leads_agentchannel (WABA de plataforma compartida).
        self.assertNotIn('agent_channel_active_waba_single_business', constraints)
