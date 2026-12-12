"""PROD-10C3A — Rotación verificada de credenciales WhatsApp.

Graph simulado (sin llamadas reales) y PostgreSQL descartable.
"""
from __future__ import annotations

import datetime as dt
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from apps.accounts.models import AccessAuditLog
from apps.billing.tests.test_reception_service_02b import _business, _reception, _superadmin
from apps.leads.models import AgentChannel, ReceptionistConfig, WhatsAppAuthorization
from apps.leads.services import meta_graph as mg
from apps.leads.services import whatsapp_authorizations as wa
from apps.leads.services import whatsapp_link as wl
from apps.leads.services import whatsapp_verification as wv

from .agent_client import sign_headers
from .factories import SECRET, enable_reception_attention, make_channel, make_credential, make_instance
from .test_meta_graph_10b1 import FakeSession, apps, debug, meta_error, phones
from .test_receptionist_config_api_03b import staff_client
from .test_whatsapp_link_10b2 import INSTANCE, LINK_SETTINGS, PHONE, TOKEN, TOKEN_2, WABA, routes, ts

TOKEN_3 = 'EAAG-tercer-token-NOT-REAL-' + 'z' * 40
SECRETS = (TOKEN, TOKEN_2, TOKEN_3)
WABA_2 = '908070605040'
PHONE_2 = '555000111222'
REASON = 'Token nuevo emitido por el comercio'


def granular(*wabas):
    return [
        {'scope': 'whatsapp_business_management', 'target_ids': list(wabas)},
        {'scope': 'whatsapp_business_messaging', 'target_ids': list(wabas)},
    ]


def two_wabas(*, debug_response=None, phones_2=None, apps_2=None):
    data = routes(debug_response=debug_response or debug(
        expires_at=ts(60), data_access_expires_at=ts(90), granular_scopes=granular(WABA, WABA_2),
    ))
    data[f'{WABA_2}/phone_numbers'] = phones_2 or phones(PHONE_2)
    data[f'{WABA_2}/subscribed_apps'] = apps_2 or apps()
    return FakeSession(data)


def rotate_url(business, authorization_id):
    return (f'/api/v1/platform-admin/clients/{getattr(business, "pk", business)}'
            f'/whatsapp-connections/authorizations/{authorization_id}/rotate/')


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
            session=FakeSession(routes(debug_response=debug(expires_at=ts(10), data_access_expires_at=ts(20)))),
        )
        self.channel = link.channel
        self.authorization_id = link.authorization_id

    def share_with_second_channel(self, waba=WABA_2):
        second = make_channel(self.instance, self.business, phone_number_id=PHONE_2)
        wa.associate_channel(channel_id=second.pk, authorization_id=self.authorization_id, waba_id=waba,
                             actor=self.actor)
        return second

    def authorization(self):
        return WhatsAppAuthorization.objects.get(pk=self.authorization_id)

    def rotate(self, token=TOKEN_2, session=None):
        return wv.rotate_verified_whatsapp_authorization(
            business=self.business, authorization_id=self.authorization_id, token=token, actor=self.actor,
            reason=REASON, session=session or FakeSession(routes()),
        )

    @contextmanager
    def meta(self, session):
        with mock.patch.object(mg.requests, 'request', new=session.request):
            yield session

    def post(self, session=None, *, data=None, business=None, authorization_id=None, client=None):
        session = session or FakeSession(routes(debug_response=debug(expires_at=ts(60), data_access_expires_at=ts(90))))
        with self.meta(session):
            return (client or self.admin).post(
                rotate_url(business or self.business, authorization_id or self.authorization_id),
                data if data is not None else {'access_token': TOKEN_2, 'reason': REASON}, format='json',
            )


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
        self.assertEqual(body['code'], code)
        self.assertNoSecrets(response.content.decode())
        return body

    def assertNoSecrets(self, *texts):
        for text in texts:
            for secret in SECRETS:
                self.assertNotIn(secret, str(text))

    def assertUnchanged(self, before):
        after = self.authorization()
        self.assertEqual((after.get_token(), after.status, after.expires_at, after.updated_at),
                         (TOKEN, before.status, before.expires_at, before.updated_at))

    def evidence(self, channel):
        channel = AgentChannel.objects.select_related('whatsapp_authorization').get(pk=channel.pk)
        return wa.channel_meta_verification(channel)


class RotationTests(_Base):
    def test_valid_rotation_keeps_the_same_authorization_and_channel(self):
        before = self.authorization()
        body = self.ok(self.post())
        self.assertEqual((body['outcome'], body['authorization_id']), ('rotated', self.authorization_id))
        [row] = body['channels']
        self.assertEqual((row['id'], row['local_status']), (str(self.channel.pk), 'credential_ready'))
        self.assertEqual((row['meta_verification']['status'], row['meta_verification']['operation']),
                         ('valid', 'rotate'))
        self.assertEqual(row['meta_verification']['source'], 'assisted')
        after = self.authorization()
        self.assertEqual(after.get_token(), TOKEN_2)
        self.assertEqual(after.expires_at, dt.datetime.fromtimestamp(ts(60), tz=dt.timezone.utc))
        self.assertNotEqual(after.updated_at, before.updated_at)
        self.assertEqual(WhatsAppAuthorization.objects.count(), 1)
        self.assertEqual(AgentChannel.objects.get(pk=self.channel.pk).whatsapp_authorization_id,
                         uuid.UUID(self.authorization_id))
        actions = list(AccessAuditLog.objects.filter(action__in=[
            'WHATSAPP_AUTHORIZATION_ROTATED', 'WHATSAPP_AUTHORIZATION_ROTATION_VERIFIED',
        ]).values_list('action', flat=True))
        self.assertEqual(sorted(actions), ['WHATSAPP_AUTHORIZATION_ROTATED', 'WHATSAPP_AUTHORIZATION_ROTATION_VERIFIED'])
        audit = AccessAuditLog.objects.get(action='WHATSAPP_AUTHORIZATION_ROTATION_VERIFIED')
        self.assertEqual((audit.details['reason'], audit.details['verified_channels']), (REASON, 1))
        for row in AccessAuditLog.objects.all():
            self.assertNoSecrets(row.details)

    def test_recovers_invalid_or_expired_authorizations(self):
        for update in (dict(status='invalid'), dict(expires_at=timezone.now() - dt.timedelta(minutes=1))):
            WhatsAppAuthorization.objects.filter(pk=self.authorization_id).update(**update)
            self.ok(self.post())
            authorization = self.authorization()
            self.assertEqual(authorization.status, 'active')
            self.assertGreater(authorization.expires_at, timezone.now())
            WhatsAppAuthorization.objects.filter(pk=self.authorization_id).update(status='active')
            authorization.set_token(TOKEN)
            WhatsAppAuthorization.objects.filter(pk=self.authorization_id).update(
                encrypted_access_token=authorization.encrypted_access_token,
            )

    def test_revoked_is_rejected_without_meta(self):
        wa.revoke_whatsapp_authorization(authorization_id=self.authorization_id, actor=self.actor)
        session = FakeSession(routes())
        self.error(self.post(session), 409, 'whatsapp_authorization_revoked')
        self.assertEqual(session.calls, [])
        self.assertEqual(self.authorization().status, 'revoked')

    def test_shared_authorization_is_verified_for_every_channel(self):
        second = self.share_with_second_channel()
        session = two_wabas()
        body = self.ok(self.post(session))
        self.assertEqual({r['id'] for r in body['channels']}, {str(self.channel.pk), str(second.pk)})
        self.assertEqual(len(session.calls), 6)  # 3 lecturas por canal
        for channel in (self.channel, second):
            evidence = self.evidence(channel)
            self.assertEqual((evidence['operation'], evidence['authorization_id']), ('rotate', self.authorization_id))

    def test_token_valid_for_one_channel_but_not_another_keeps_everything(self):
        second = self.share_with_second_channel()
        before = self.authorization()
        evidence_before = self.evidence(self.channel)
        self.error(self.post(two_wabas(phones_2=phones('999'))), 422, 'phone_number_not_in_waba')
        self.error(self.post(two_wabas(debug_response=debug(expires_at=ts(60), granular_scopes=granular(WABA)))),
                   422, 'resource_scope_not_granted')
        self.assertUnchanged(before)
        self.assertEqual(self.evidence(self.channel), evidence_before)
        self.assertIsNone(self.evidence(second))  # nunca verificado: sigue sin evidencia

    def test_negative_transient_and_platform_failures_keep_the_old_credential(self):
        before = self.authorization()
        cases = [
            (FakeSession(routes(debug_response=debug(is_valid=False))), 422, 'token_invalid'),
            (FakeSession(routes(debug_response=debug(app_id='999'))), 422, 'token_app_mismatch'),
            (FakeSession(routes(debug_response=debug(expires_at=ts(30), scopes=['whatsapp_business_management']))),
             422, 'permissions_missing'),
            (FakeSession(routes(phone_response=meta_error(503, 2))), 503, 'meta_unavailable'),
        ]
        for session, status, code in cases:
            self.error(self.post(session), status, code)
        self.assertUnchanged(before)
        self.assertEqual(AccessAuditLog.objects.filter(action__startswith='WHATSAPP_AUTHORIZATION_ROT').count(), 0)

    def test_isolation_and_platform_authorizations(self):
        other = _business()
        _reception(other)
        session = FakeSession(routes())
        self.error(self.post(session, business=other), 404, 'authorization_not_found')
        platform = wa.create_whatsapp_authorization(token=TOKEN_3, actor=self.actor, platform=True)
        self.error(self.post(session, authorization_id=platform.pk), 404, 'authorization_not_found')
        self.error(self.post(session, authorization_id=uuid.uuid4()), 404, 'authorization_not_found')
        self.assertEqual(session.calls, [])
        self.assertEqual(platform.get_token(), TOKEN_3)

    def test_enabled_attention_blocks_rotation_even_for_recovery(self):
        config = enable_reception_attention(self.business)
        WhatsAppAuthorization.objects.filter(pk=self.authorization_id).update(status='invalid')
        session = FakeSession(routes())
        self.error(self.post(session), 409, 'automatic_attention_must_be_paused')
        self.assertEqual(session.calls, [])
        self.assertEqual(self.authorization().status, 'invalid')
        config.refresh_from_db()
        self.assertTrue(config.automatic_attention_enabled)

    def test_authorization_without_active_channels(self):
        AgentChannel.objects.filter(pk=self.channel.pk).update(is_active=False, deactivated_at=timezone.now())
        self.error(self.post(FakeSession(routes())), 409, 'authorization_without_active_channels')

    def test_permissions_and_strict_body(self):
        for role in ('operations', 'support'):
            self.assertEqual(self.post(client=staff_client(role)).status_code, 403)
        for data in ({'access_token': TOKEN_2}, {'access_token': TOKEN_2, 'reason': REASON, 'expires_at': 'x'},
                     {'access_token': TOKEN_2, 'reason': REASON, 'channel_id': str(self.channel.pk)}):
            response = self.post(data=data)
            self.assertEqual(response.status_code, 400)
            self.assertNotIn(TOKEN_2, response.content.decode())
        self.error(self.post(data={'access_token': 'bad token ' + TOKEN_2, 'reason': REASON}), 400, 'invalid_token')
        self.assertEqual(self.authorization().get_token(), TOKEN)

    def test_no_secrets_in_logs(self):
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger('apps.leads').debug('marker')
            self.post()
            self.post(FakeSession(routes(debug_response=debug(is_valid=False))))
        self.assertNoSecrets(*logs.output)

    def test_new_credential_is_delivered_through_the_hmac_endpoint(self):
        credential = make_credential(self.instance, key_id=f'key-{uuid.uuid4().hex[:8]}')
        self.ok(self.post())
        path = f'/api/v1/integrations/agent/channels/{PHONE}/whatsapp-credential/'
        response = self.client.get(path, **sign_headers(path=path, body=b'', key_id=credential.key_id,
                                                        secret=SECRET, method='GET'))
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual((body['access_token'], body['waba_id']), (TOKEN_2, WABA))
        self.assertEqual(dt.datetime.fromisoformat(body['expires_at']), self.authorization().expires_at)


class AtomicityAndEvidenceTests(_Base):
    def test_audit_failure_rolls_back_the_rotation(self):
        before = self.authorization()
        with mock.patch.object(wv, 'record_platform_action', side_effect=RuntimeError('audit down')):
            with self.assertRaises(RuntimeError):
                self.rotate(session=FakeSession(routes()))
        self.assertUnchanged(before)
        self.assertFalse(AccessAuditLog.objects.filter(action='WHATSAPP_AUTHORIZATION_ROTATED').exists())
        self.assertIsNotNone(self.evidence(self.channel))  # la evidencia anterior sigue ligada y vigente

    def test_channel_change_during_verification_aborts(self):
        real = mg.verify_whatsapp_resources

        def verify_then_add_channel(**kwargs):
            result = real(**kwargs)
            if not AgentChannel.objects.filter(phone_number_id=PHONE_2).exists():
                self.share_with_second_channel(waba=WABA)
            return result

        before = self.authorization()
        with mock.patch.object(mg, 'verify_whatsapp_resources', side_effect=verify_then_add_channel):
            with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
                self.rotate(session=FakeSession(routes()))
        self.assertEqual(ctx.exception.code, 'channel_changed_concurrently')
        self.assertEqual(self.authorization().get_token(), before.get_token())

    def test_authorization_change_during_verification_aborts(self):
        real = mg.verify_whatsapp_resources

        def verify_then_rotate(**kwargs):
            result = real(**kwargs)
            wa.rotate_whatsapp_authorization(authorization_id=self.authorization_id, token=TOKEN_3, actor=self.actor)
            return result

        with mock.patch.object(mg, 'verify_whatsapp_resources', side_effect=verify_then_rotate):
            with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
                self.rotate(session=FakeSession(routes()))
        self.assertEqual(ctx.exception.code, 'channel_changed_concurrently')
        self.assertEqual(self.authorization().get_token(), TOKEN_3)  # gana la que se hizo primero

    def test_inactive_channel_evidence_is_invalidated_by_the_new_version(self):
        second = self.share_with_second_channel(waba=WABA)
        wv.reverify_whatsapp_channel(business=self.business, channel_id=second.pk, actor=self.actor,
                                     session=FakeSession(routes(phone_response=phones(PHONE_2))))
        AgentChannel.objects.filter(pk=second.pk).update(is_active=False, deactivated_at=timezone.now())
        self.rotate(session=FakeSession(routes(debug_response=debug(expires_at=ts(60), data_access_expires_at=ts(90)))))
        stale = AgentChannel.objects.select_related('whatsapp_authorization').get(pk=second.pk)
        self.assertIsNone(wa.channel_meta_verification(stale))
        self.assertEqual(self.evidence(self.channel)['operation'], 'rotate')


@override_settings(**LINK_SETTINGS)
class RotationConcurrencyTests(_Mixin, TransactionTestCase):
    available_apps = list(settings.INSTALLED_APPS)

    def setUp(self):
        self.make_world()

    def test_concurrent_rotations_one_wins(self):
        results, holding = {}, threading.Event()
        real = wv.record_platform_action

        def slow(*args, **kwargs):
            holding.set()
            time.sleep(0.5)
            return real(*args, **kwargs)

        def worker(name, token):
            try:
                results[name] = self.rotate(token=token).outcome
            except wa.WhatsAppAuthorizationError as exc:
                results[name] = exc.code
            except Exception as exc:
                results[name] = f'{type(exc).__name__}: {str(exc).splitlines()[0]}'
            finally:
                connection.close()

        with mock.patch.object(wv, 'record_platform_action', side_effect=slow):
            a = threading.Thread(target=worker, args=('first', TOKEN_2))
            b = threading.Thread(target=worker, args=('second', TOKEN_3))
            a.start()
            self.assertTrue(holding.wait(10))
            b.start()
            a.join(20)
            b.join(20)
        self.assertEqual(results, {'first': 'rotated', 'second': 'channel_changed_concurrently'})
        self.assertEqual(self.authorization().get_token(), TOKEN_2)
        self.assertEqual(AccessAuditLog.objects.filter(action='WHATSAPP_AUTHORIZATION_ROTATION_VERIFIED').count(), 1)
