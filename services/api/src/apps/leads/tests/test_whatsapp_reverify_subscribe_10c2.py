"""PROD-10C2 — Reverificación y suscripción del webhook WhatsApp.

Graph simulado (sin llamadas reales): `requests.request` del cliente de 10B1
se reemplaza por una sesión falsa que distingue GET y POST. PostgreSQL
descartable.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from unittest import mock
from urllib.parse import urlsplit

from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError, connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from apps.accounts.models import AccessAuditLog
from apps.billing.tests.test_reception_service_02b import _business, _reception, _superadmin
from apps.leads.models import AgentChannel, ReceptionistConfig, WhatsAppAuthorization
from apps.leads.services import meta_graph as mg
from apps.leads.services import receptionist_config as rc
from apps.leads.services import whatsapp_authorizations as wa
from apps.leads.services import whatsapp_link as wl
from apps.leads.services import whatsapp_verification as wv

from .factories import enable_reception_attention, make_channel, make_instance
from .test_meta_graph_10b1 import APP_ID, FakeResponse, FakeSession, apps, debug, meta_error, our_app, phones
from .test_receptionist_config_api_03b import staff_client
from .test_whatsapp_link_10b2 import INSTANCE, LINK_SETTINGS, PHONE, SECRETS, TOKEN, TOKEN_2, WABA, routes, ts

OTHER_PHONE = '555000111222'


class GraphSession(FakeSession):
    """Como la de 10B1, pero los POST se rutean como 'POST <path>'."""

    def request(self, method, url, **kwargs):
        if method == 'POST':
            self.calls.append({'method': method, 'url': url, **kwargs})
            path = urlsplit(url).path.split('/', 2)[2]
            queue = self.routes.get(f'POST {path}')
            if not queue:
                raise AssertionError(f'unexpected POST {path}')
            value = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(value, Exception):
                raise value
            return value
        return super().request(method, url, **kwargs)

    def posts(self):
        return [c for c in self.calls if c['method'] == 'POST']


def graph(*, subscribed=None, post=None, **kwargs) -> GraphSession:
    """`subscribed`: respuestas sucesivas de GET subscribed_apps."""
    data = routes(**kwargs)
    if subscribed is not None:
        data[f'{WABA}/subscribed_apps'] = subscribed
    data[f'POST {WABA}/subscribed_apps'] = post or FakeResponse(200, {'success': True})
    return GraphSession(data)


def phone_platform(value):
    response = phones(PHONE)
    body = json.loads(response._raw)
    body['data'][0]['platform_type'] = value
    response._raw = json.dumps(body).encode()
    return response


def verify_url(business, channel):
    return f'/api/v1/platform-admin/clients/{business.pk}/whatsapp-connections/{channel.pk}/verify/'


def subscribe_url(business, channel):
    return f'/api/v1/platform-admin/clients/{business.pk}/whatsapp-connections/{channel.pk}/subscribe-webhook/'


class _Mixin:
    def make_world(self):
        cache.clear()
        self.actor = _superadmin()
        self.business = _business()
        _reception(self.business)
        self.instance = make_instance(INSTANCE)
        self.admin = staff_client()
        link = wl.link_whatsapp_channel(
            business=self.business, waba_id=WABA, phone_number_id=PHONE, token=TOKEN, actor=self.actor,
            reason='Alta', source=wl.SOURCE_ASSISTED,
            session=FakeSession(routes(
                debug_response=debug(expires_at=ts(90), data_access_expires_at=ts(120)), apps_response=apps(),
            )),
        )
        self.channel = link.channel
        self.authorization_id = link.authorization_id

    @contextmanager
    def meta(self, session):
        with mock.patch.object(mg.requests, 'request', new=session.request):
            yield session

    def call(self, url, session, *, client=None, data=None):
        with self.meta(session):
            return (client or self.admin).post(url, data if data is not None else {}, format='json')

    def channel_now(self):
        return AgentChannel.objects.select_related('whatsapp_authorization').get(pk=self.channel.pk)

    def authorization(self):
        return WhatsAppAuthorization.objects.get(pk=self.authorization_id)


@override_settings(**LINK_SETTINGS)
class _Base(_Mixin, TestCase):
    def setUp(self):
        self.make_world()

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertNoSecrets(response.content.decode())
        return response.json()

    def error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(response['Cache-Control'], 'no-store')
        body = response.json()
        self.assertEqual((body['code'], body['field']), (code, None))
        self.assertNoSecrets(response.content.decode())
        return body

    def assertNoSecrets(self, *texts):
        for text in texts:
            for secret in SECRETS:
                self.assertNotIn(secret, str(text))

    def audits(self, action):
        return list(AccessAuditLog.objects.filter(action=action).order_by('created_at', 'id'))

    def row(self):
        response = self.admin.get(f'/api/v1/platform-admin/clients/{self.business.pk}/whatsapp-connections/')
        return {r['id']: r for r in response.json()['channels']}[str(self.channel.pk)]


# ── Reverificación ───────────────────────────────────────────────────────────

class ReverifyTests(_Base):
    def test_reverify_with_stored_credential(self):
        session = graph()
        body = self.ok(self.call(verify_url(self.business, self.channel), session))
        self.assertEqual(body['outcome'], 'verified')
        verification = body['channel']['meta_verification']
        self.assertEqual((verification['status'], verification['operation'], verification['source']),
                         ('valid', 'reverify', 'assisted'))
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(session.posts(), [])
        for call in session.calls:
            self.assertNotIn(TOKEN, call['url'])
        [audit] = self.audits('WHATSAPP_CHANNEL_VERIFIED')
        self.assertEqual(audit.details['outcome'], 'verified')
        self.assertIs(audit.details['external_write'], False)
        self.assertNoSecrets(audit.details)

    def test_effective_expiry_is_brought_forward_never_extended(self):
        before = self.authorization().expires_at
        self.ok(self.call(verify_url(self.business, self.channel),
                          graph(debug_response=debug(expires_at=ts(30), data_access_expires_at=ts(60)))))
        shortened = self.authorization().expires_at
        self.assertLess(shortened, before)
        self.assertEqual(shortened, dt.datetime.fromtimestamp(ts(30), tz=dt.timezone.utc))
        self.ok(self.call(verify_url(self.business, self.channel),
                          graph(debug_response=debug(expires_at=ts(300), data_access_expires_at=ts(300)))))
        self.assertEqual(self.authorization().expires_at, shortened)
        self.ok(self.call(verify_url(self.business, self.channel),
                          graph(debug_response=debug(expires_at=0, data_access_expires_at=0))))
        self.assertEqual(self.authorization().expires_at, shortened)
        self.assertEqual(self.row()['meta_verification']['status'], 'valid')  # evidencia ligada a la versión nueva

    def test_revoked_expired_or_invalid_authorization_never_calls_meta(self):
        cases = [
            ('whatsapp_authorization_expired', dict(expires_at=timezone.now() - dt.timedelta(minutes=1)), 422),
            ('whatsapp_authorization_invalid', dict(status='invalid'), 409),
            ('whatsapp_authorization_revoked', dict(status='revoked', revoked_at=timezone.now()), 409),
        ]
        for code, update, status in cases:
            WhatsAppAuthorization.objects.filter(pk=self.authorization_id).update(**update)
            session = graph()
            self.error(self.call(verify_url(self.business, self.channel), session), status, code)
            self.assertEqual(session.calls, [])
        self.assertEqual(self.authorization().status, 'revoked')  # nunca se reactiva

    def test_body_confirmed_invalid_token_marks_authorization_invalid(self):
        self.error(self.call(verify_url(self.business, self.channel), graph(debug_response=debug(is_valid=False))),
                   422, 'token_invalid')
        self.assertEqual(self.authorization().status, 'invalid')
        row = self.row()
        self.assertEqual(row['local_status'], 'whatsapp_authorization_invalid')
        self.assertEqual(row['meta_verification']['status'], 'rejected')
        self.assertEqual(row['meta_verification']['code'], 'token_invalid')
        [audit] = self.audits('WHATSAPP_CHANNEL_VERIFICATION_REJECTED')
        self.assertEqual(audit.details['local_effect'], 'authorization_invalid')

    def test_other_app_token_marks_invalid(self):
        self.error(self.call(verify_url(self.business, self.channel), graph(debug_response=debug(app_id='999'))),
                   422, 'token_app_mismatch')
        self.assertEqual(self.authorization().status, 'invalid')

    def test_body_confirmed_expiry_brings_expires_at_to_now(self):
        self.error(self.call(verify_url(self.business, self.channel),
                             graph(debug_response=debug(is_valid=False, expires_at=ts(-1)))), 422, 'token_expired')
        authorization = self.authorization()
        self.assertEqual(authorization.status, 'active')
        self.assertLessEqual(authorization.expires_at, timezone.now())
        self.assertEqual(self.row()['local_status'], 'whatsapp_authorization_expired')

    def test_http_token_error_does_not_invalidate_the_credential(self):
        """Un 190 por HTTP también podría venir del app token: solo retira la evidencia."""
        self.error(self.call(verify_url(self.business, self.channel),
                             graph(phone_response=meta_error(401, 190))), 422, 'token_invalid')
        self.assertEqual(self.authorization().status, 'active')
        row = self.row()
        self.assertEqual((row['local_status'], row['meta_verification']['status']), ('credential_ready', 'rejected'))

    def test_lost_permissions_reject_evidence_only(self):
        self.error(self.call(verify_url(self.business, self.channel), graph(
            debug_response=debug(expires_at=ts(30), scopes=['whatsapp_business_management']),
        )), 422, 'permissions_missing')
        self.assertEqual(self.authorization().status, 'active')
        self.assertEqual(self.row()['meta_verification'], {
            'status': 'rejected', 'checked_at': mock.ANY, 'code': 'permissions_missing',
        })

    def test_phone_left_the_waba_or_platform_changed(self):
        self.error(self.call(verify_url(self.business, self.channel), graph(phone_response=phones('111'))),
                   422, 'phone_number_not_in_waba')
        self.assertEqual(self.row()['meta_verification']['status'], 'rejected')
        self.ok(self.call(verify_url(self.business, self.channel), graph()))  # se recupera con una válida
        self.error(self.call(verify_url(self.business, self.channel),
                             graph(phone_response=phone_platform('ON_PREMISE'))), 422, 'phone_platform_not_supported')
        self.assertEqual(self.row()['meta_verification']['code'], 'phone_platform_not_supported')

    def test_transient_errors_write_nothing(self):
        before = self.channel_now().meta_verification
        for response in (meta_error(503, 2), meta_error(429, 4, transient=True)):
            body = self.error(self.call(verify_url(self.business, self.channel), graph(phone_response=response)),
                              503, 'meta_unavailable' if response.status_code == 503 else 'meta_rate_limited')
            self.assertIs(body['retryable'], True)
        self.assertEqual(self.channel_now().meta_verification, before)
        self.assertEqual(self.row()['meta_verification']['status'], 'valid')
        self.assertEqual(self.audits('WHATSAPP_CHANNEL_VERIFICATION_REJECTED'), [])
        self.assertEqual(self.authorization().status, 'active')

    def test_ambiguous_scope_or_invalid_response_writes_nothing(self):
        before = self.channel_now().meta_verification
        self.error(self.call(verify_url(self.business, self.channel),
                             graph(debug_response=debug(expires_at=ts(30), granular_scopes=None))),
                   422, 'resource_scope_unverified')
        self.error(self.call(verify_url(self.business, self.channel),
                             graph(phone_response=FakeResponse(200, raw=b'not json'))), 502, 'meta_invalid_response')
        self.assertEqual(self.channel_now().meta_verification, before)

    def test_isolation_between_clients(self):
        other = _business()
        _reception(other)
        session = graph()
        self.error(self.call(verify_url(other, self.channel), session), 404, 'channel_not_found')
        self.error(self.call(subscribe_url(other, self.channel), session), 404, 'channel_not_found')
        self.assertEqual(session.calls, [])
        missing = AgentChannel(pk=uuid.uuid4())
        self.error(self.call(verify_url(self.business, missing), session), 404, 'channel_not_found')

    def test_platform_authorization_is_not_supported(self):
        channel = make_channel(self.instance, self.business, phone_number_id=OTHER_PHONE)
        platform = wa.create_whatsapp_authorization(token=TOKEN_2, actor=self.actor, platform=True)
        wa.associate_channel(channel_id=channel.pk, authorization_id=platform.pk, waba_id=WABA, actor=self.actor)
        session = graph()
        self.error(self.call(verify_url(self.business, channel), session), 409, 'platform_authorization_not_supported')
        self.assertEqual(session.calls, [])

    def test_permissions_and_body(self):
        for role in ('operations', 'support'):
            response = self.call(verify_url(self.business, self.channel), graph(), client=staff_client(role))
            self.assertEqual(response.status_code, 403)
        response = self.call(verify_url(self.business, self.channel), graph(), data={'access_token': TOKEN})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['code'], 'unexpected_fields')
        self.assertNotIn(TOKEN, response.content.decode())

    def test_no_secrets_in_logs(self):
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger('apps.leads').debug('marker')
            self.call(verify_url(self.business, self.channel), graph())
            self.call(verify_url(self.business, self.channel), graph(debug_response=debug(is_valid=False)))
            self.call(subscribe_url(self.business, self.channel), graph())
        self.assertNoSecrets(*logs.output)
        for row in AccessAuditLog.objects.all():
            self.assertNoSecrets(row.details)


# ── Suscripción del webhook ──────────────────────────────────────────────────

class SubscribeTests(_Base):
    def test_already_subscribed_makes_no_external_write_and_needs_no_pause(self):
        enable_reception_attention(self.business)
        session = graph(subscribed=apps(our_app()))
        body = self.ok(self.call(subscribe_url(self.business, self.channel), session))
        self.assertEqual(body['outcome'], 'already_subscribed')
        self.assertEqual(session.posts(), [])
        self.assertIs(body['channel']['meta_verification']['app_subscribed_observed'], True)
        [audit] = self.audits('WHATSAPP_WEBHOOK_SUBSCRIBED')
        self.assertIs(audit.details['external_write'], False)

    def test_new_subscription_is_confirmed_by_a_later_read(self):
        session = graph(subscribed=[apps(), apps(our_app())])
        body = self.ok(self.call(subscribe_url(self.business, self.channel), session))
        self.assertEqual(body['outcome'], 'subscribed')
        [post] = session.posts()
        self.assertIsNone(post.get('params'))  # sin override_callback_uri ni otros parámetros
        self.assertEqual(post['headers']['Authorization'], f'Bearer {TOKEN}')
        self.assertTrue(post['url'].endswith(f'/{WABA}/subscribed_apps'))
        verification = body['channel']['meta_verification']
        self.assertEqual((verification['operation'], verification['app_subscribed_observed'],
                          verification['override_callback_observed']), ('subscribe_webhook', True, False))
        [audit] = self.audits('WHATSAPP_WEBHOOK_SUBSCRIBED')
        self.assertIs(audit.details['external_write'], True)
        self.assertEqual(ReceptionistConfig.objects.filter(business=self.business).count(), 0)  # atención intacta

    def test_success_response_without_confirmation_is_not_enough(self):
        before = self.channel_now().meta_verification
        for post, reads in ((FakeResponse(200, {'success': True}), [apps(), apps()]),
                            (FakeResponse(200, {'success': False}), [apps(), apps(our_app())]),
                            (FakeResponse(200, {'success': True}), [apps(), apps(our_app('https://x.example'))])):
            body = self.error(self.call(subscribe_url(self.business, self.channel), graph(subscribed=reads, post=post)),
                              502, 'webhook_subscription_unconfirmed')
            self.assertIs(body['retryable'], True)
        self.assertEqual(self.channel_now().meta_verification, before)
        self.assertEqual(len(self.audits('WHATSAPP_WEBHOOK_SUBSCRIBE_UNCONFIRMED')), 3)
        self.assertNotIn('x.example', str([a.details for a in AccessAuditLog.objects.all()]))

    def test_enabled_attention_blocks_a_new_subscription(self):
        config = enable_reception_attention(self.business)
        session = graph(subscribed=[apps(), apps(our_app())])
        self.error(self.call(subscribe_url(self.business, self.channel), session), 409,
                   'automatic_attention_must_be_paused')
        self.assertEqual(session.posts(), [])
        config.refresh_from_db()
        self.assertTrue(config.automatic_attention_enabled)  # nunca se pausa sola

    def test_existing_override_is_not_overwritten(self):
        session = graph(subscribed=apps(our_app('https://someone-else.example/hook')))
        body = self.error(self.call(subscribe_url(self.business, self.channel), session), 409,
                          'webhook_override_configured')
        self.assertEqual(session.posts(), [])
        self.assertNotIn('someone-else', str(body))

    def test_waba_with_several_channels_of_the_same_client(self):
        make_channel(self.instance, self.business, phone_number_id=OTHER_PHONE, waba_id=WABA)
        self.ok(self.call(subscribe_url(self.business, self.channel), graph(
            subscribed=[apps(), apps(our_app())], phone_response=phones(PHONE, OTHER_PHONE),
        )))

    def test_waba_reaching_another_client_is_rejected_without_revealing_it(self):
        other = _business()
        _reception(other)
        foreign = make_channel(self.instance, other, phone_number_id=OTHER_PHONE, waba_id=WABA)
        session = graph(subscribed=[apps(), apps(our_app())])
        body = self.error(self.call(subscribe_url(self.business, self.channel), session), 409,
                          'waba_shared_with_other_client')
        self.assertEqual(session.posts(), [])
        self.assertNotIn(str(other.pk), str(body))
        # También por número de la WABA aunque el canal ajeno no tenga WABA registrada.
        AgentChannel.objects.filter(pk=foreign.pk).update(waba_id='')
        session = graph(subscribed=[apps(), apps(our_app())], phone_response=phones(PHONE, OTHER_PHONE))
        self.error(self.call(subscribe_url(self.business, self.channel), session), 409, 'waba_shared_with_other_client')
        self.assertEqual(session.posts(), [])

    def test_disabled_instance_blocks_subscription(self):
        self.instance.is_enabled = False
        self.instance.save(update_fields=['is_enabled'])
        session = graph()
        self.error(self.call(subscribe_url(self.business, self.channel), session), 409, 'agent_instance_disabled')
        self.assertEqual(session.calls, [])

    def test_verification_failure_prevents_subscription(self):
        session = graph(debug_response=debug(is_valid=False), subscribed=[apps(), apps(our_app())])
        self.error(self.call(subscribe_url(self.business, self.channel), session), 422, 'token_invalid')
        self.assertEqual(session.posts(), [])

    def test_partial_failure_meta_subscribed_local_write_failed(self):
        before = self.channel_now().meta_verification
        with mock.patch.object(wv, 'record_platform_action', side_effect=DatabaseError('audit down')):
            body = self.error(self.call(subscribe_url(self.business, self.channel),
                                        graph(subscribed=[apps(), apps(our_app())])),
                              502, 'webhook_subscribed_not_recorded')
        self.assertIs(body['retryable'], True)
        self.assertEqual(self.channel_now().meta_verification, before)  # no afirma lo que no registró
        # Meta ya la tiene: reintentar no duplica (ninguna escritura externa) y el registro converge.
        session = graph(subscribed=apps(our_app()))
        self.assertEqual(self.ok(self.call(subscribe_url(self.business, self.channel), session))['outcome'],
                         'already_subscribed')
        self.assertEqual(session.posts(), [])
        self.assertIs(self.row()['meta_verification']['app_subscribed_observed'], True)

    def test_transient_error_on_the_post_is_retryable_and_writes_nothing(self):
        before = self.channel_now().meta_verification
        body = self.error(self.call(subscribe_url(self.business, self.channel),
                                    graph(subscribed=[apps(), apps()], post=meta_error(503, 2))), 503, 'meta_unavailable')
        self.assertIs(body['retryable'], True)
        self.assertEqual(self.channel_now().meta_verification, before)

    def test_attention_enabled_during_the_external_write_is_recorded(self):
        """Ventana residual: la habilitación entre la comprobación y el POST queda auditada."""
        config = enable_reception_attention(self.business)
        ReceptionistConfig.objects.filter(pk=config.pk).update(automatic_attention_enabled=False)
        session = graph(subscribed=[apps(), apps(our_app())])
        real = session.request

        def enable_then_post(method, url, **kwargs):
            if method == 'POST':
                ReceptionistConfig.objects.filter(pk=config.pk).update(automatic_attention_enabled=True)
            return real(method, url, **kwargs)

        session.request = enable_then_post
        body = self.ok(self.call(subscribe_url(self.business, self.channel), session))
        self.assertEqual(body['outcome'], 'subscribed')
        self.assertIs(body['automatic_attention_enabled'], True)
        self.assertIs(self.audits('WHATSAPP_WEBHOOK_SUBSCRIBED')[0].details['automatic_attention_enabled'], True)


# ── Concurrencia con credenciales ────────────────────────────────────────────

class CredentialRaceTests(_Base):
    def test_rotation_during_reverification_never_overwrites_new_evidence(self):
        real = mg.verify_whatsapp_resources

        def verify_then_rotate(**kwargs):
            result = real(**kwargs)
            wa.rotate_whatsapp_authorization(authorization_id=self.authorization_id, token=TOKEN_2, actor=self.actor)
            return result

        with mock.patch.object(mg, 'verify_whatsapp_resources', side_effect=verify_then_rotate):
            self.error(self.call(verify_url(self.business, self.channel), graph()), 409, 'channel_changed_concurrently')
        self.assertEqual(self.authorization().get_token(), TOKEN_2)
        self.assertEqual(self.row()['meta_verification']['status'], 'invalidated')  # la rotación la invalidó
        self.assertEqual(self.audits('WHATSAPP_CHANNEL_VERIFIED'), [])

    def test_rejection_observed_with_an_old_credential_is_discarded(self):
        real = mg.verify_whatsapp_resources

        def rotate_then_fail(**kwargs):
            wa.rotate_whatsapp_authorization(authorization_id=self.authorization_id, token=TOKEN_2, actor=self.actor)
            return real(**kwargs)

        with mock.patch.object(mg, 'verify_whatsapp_resources', side_effect=rotate_then_fail):
            self.error(self.call(verify_url(self.business, self.channel), graph(debug_response=debug(is_valid=False))),
                       422, 'token_invalid')
        self.assertEqual(self.authorization().status, 'active')  # la nueva credencial no se invalida
        self.assertEqual(self.audits('WHATSAPP_CHANNEL_VERIFICATION_REJECTED'), [])


# ── Graph client ─────────────────────────────────────────────────────────────

@override_settings(**LINK_SETTINGS)
class GraphClientTests(TestCase):
    def test_subscribe_app_posts_without_parameters(self):
        session = graph()
        with self.assertNumQueries(0):
            self.assertIs(mg.MetaGraphClient(session=session).subscribe_app(WABA, TOKEN), True)
        [call] = session.posts()
        self.assertEqual((call['params'], call['allow_redirects']), (None, False))
        self.assertNotIn('override', str(call))

    def test_subscribe_app_requires_success_true(self):
        for body in ({'success': False}, {}, {'success': 'true'}):
            session = graph(post=FakeResponse(200, body))
            self.assertIs(mg.MetaGraphClient(session=session).subscribe_app(WABA, TOKEN), False)

    def test_subscribe_app_validates_input(self):
        with self.assertRaises(mg.MetaGraphError):
            mg.MetaGraphClient(session=graph()).subscribe_app('abc', TOKEN)


# ── Concurrencia real (PostgreSQL) ───────────────────────────────────────────

@override_settings(**LINK_SETTINGS)
class OperationConcurrencyTests(_Mixin, TransactionTestCase):
    available_apps = list(settings.INSTALLED_APPS)

    def setUp(self):
        self.make_world()
        config = enable_reception_attention(self.business)
        ReceptionistConfig.objects.filter(pk=config.pk).update(automatic_attention_enabled=False)
        self.config = ReceptionistConfig.objects.get(pk=config.pk)

    def enable(self):
        rc.update_receptionist_config(
            self.business, {'expected_version': self.config.version, 'automatic_attention_enabled': True},
            actor=self.actor, source=rc.SOURCE_PLATFORM_ADMIN,
        )
        return 'enabled'

    def reverify(self):
        return wv.reverify_whatsapp_channel(
            business=self.business, channel_id=self.channel.pk, actor=self.actor, session=graph(),
        ).outcome

    def race(self, first, second, *, slow_target, slow_attr):
        results, holding = {}, threading.Event()
        real = getattr(slow_target, slow_attr)

        def slow(*args, **kwargs):
            holding.set()
            time.sleep(0.5)
            return real(*args, **kwargs)

        def worker(name, call):
            try:
                results[name] = call()
            except wa.WhatsAppAuthorizationError as exc:
                results[name] = exc.code
            except Exception as exc:
                results[name] = f'{type(exc).__name__}: {str(exc).splitlines()[0]}'
            finally:
                connection.close()

        with mock.patch.object(slow_target, slow_attr, side_effect=slow):
            a = threading.Thread(target=worker, args=('first', first))
            b = threading.Thread(target=worker, args=('second', second))
            a.start()
            self.assertTrue(holding.wait(10))
            b.start()
            a.join(20)
            b.join(20)
        return results

    def test_meta_is_never_called_inside_a_transaction(self):
        states = []
        session = graph(subscribed=[apps(), apps(our_app())])
        real = session.request

        def probe(method, url, **kwargs):
            states.append(connection.in_atomic_block)
            return real(method, url, **kwargs)

        session.request = probe
        wv.subscribe_whatsapp_webhook(business=self.business, channel_id=self.channel.pk, actor=self.actor,
                                      session=session)
        self.assertEqual(len(states), 6)  # verificar (3) + números + POST + confirmación
        self.assertNotIn(True, states)

    def test_enable_holding_the_config_and_reverify_record(self):
        results = self.race(self.enable, self.reverify, slow_target=rc, slow_attr='_audit')
        self.assertEqual(results, {'first': 'enabled', 'second': 'verified'})

    def test_reverify_holding_locks_and_enable(self):
        results = self.race(self.reverify, self.enable, slow_target=wv, slow_attr='record_platform_action')
        self.assertEqual(results, {'first': 'verified', 'second': 'enabled'})
        self.assertTrue(ReceptionistConfig.objects.get(pk=self.config.pk).automatic_attention_enabled)

    def test_rotation_racing_the_record(self):
        rotate = lambda: (wa.rotate_whatsapp_authorization(  # noqa: E731
            authorization_id=self.authorization_id, token=TOKEN_2, actor=self.actor), 'rotated')[1]
        results = self.race(self.reverify, rotate, slow_target=wv, slow_attr='record_platform_action')
        self.assertEqual(results, {'first': 'verified', 'second': 'rotated'})
        channel = AgentChannel.objects.select_related('whatsapp_authorization').get(pk=self.channel.pk)
        self.assertIsNone(wv.wa.channel_meta_verification(channel))  # la rotación posterior la invalida
