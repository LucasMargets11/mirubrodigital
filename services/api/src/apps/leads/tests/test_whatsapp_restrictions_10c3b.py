"""PROD-10C3B — Revocación local de autorizaciones y desactivación de canales.

Sin llamadas a Meta en las operaciones restrictivas; las de 10C2/10C3A que
se usan para las carreras van con Graph simulado. PostgreSQL descartable.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings

from apps.accounts.models import AccessAuditLog
from apps.billing.models import SubscriptionV2
from apps.billing.tests.test_reception_service_02b import _business, _reception, _superadmin
from apps.leads.models import AgentChannel, ReceptionistConfig, WhatsAppAuthorization
from apps.leads.services import meta_graph as mg
from apps.leads.services import whatsapp_authorizations as wa
from apps.leads.services import whatsapp_link as wl
from apps.leads.services import whatsapp_restrictions as wr
from apps.leads.services import whatsapp_verification as wv

from .agent_client import sign_headers
from .factories import SECRET, enable_reception_attention, make_channel, make_credential, make_instance
from .test_meta_graph_10b1 import FakeSession, phones
from .test_receptionist_config_api_03b import member_client, staff_client
from .test_whatsapp_link_10b2 import INSTANCE, LINK_SETTINGS, PHONE, SECRETS, TOKEN, TOKEN_2, WABA, routes

PHONE_2 = '555000111222'
REASON = 'Pedido del comercio: número comprometido'


def revoke_url(business, authorization_id):
    return (f'/api/v1/platform-admin/clients/{getattr(business, "pk", business)}'
            f'/whatsapp-connections/authorizations/{authorization_id}/revoke/')


def deactivate_url(business, channel_id):
    return f'/api/v1/platform-admin/clients/{getattr(business, "pk", business)}/whatsapp-connections/{channel_id}/deactivate/'


class _Mixin:
    def make_world(self):
        cache.clear()
        self.actor = _superadmin()
        self.business = _business()
        self.subscription = _reception(self.business)
        self.instance = make_instance(INSTANCE)
        self.credential = make_credential(self.instance, key_id=f'key-{uuid.uuid4().hex[:8]}')
        self.admin = staff_client()
        link = wl.link_whatsapp_channel(
            business=self.business, waba_id=WABA, phone_number_id=PHONE, token=TOKEN, actor=self.actor,
            reason='Alta', source=wl.SOURCE_ASSISTED, session=FakeSession(routes()),
        )
        self.channel = link.channel
        self.authorization_id = link.authorization_id
        self.second = make_channel(self.instance, self.business, phone_number_id=PHONE_2)
        wa.associate_channel(channel_id=self.second.pk, authorization_id=self.authorization_id, waba_id=WABA,
                             actor=self.actor)

    def authorization(self):
        return WhatsAppAuthorization.objects.get(pk=self.authorization_id)

    def fresh(self, channel):
        return AgentChannel.objects.select_related('whatsapp_authorization').get(pk=channel.pk)

    def deliver(self, phone):
        path = f'/api/v1/integrations/agent/channels/{phone}/whatsapp-credential/'
        return self.client.get(path, **sign_headers(path=path, body=b'', key_id=self.credential.key_id,
                                                    secret=SECRET, method='GET'))

    def revoke(self, *, business=None, authorization_id=None, client=None, data=None):
        return (client or self.admin).post(
            revoke_url(business or self.business, authorization_id or self.authorization_id),
            data if data is not None else {'reason': REASON}, format='json',
        )

    def deactivate(self, channel=None, *, business=None, client=None, data=None):
        return (client or self.admin).post(
            deactivate_url(business or self.business, (channel or self.channel).pk),
            data if data is not None else {'reason': REASON}, format='json',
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
        self.assertEqual(response.json()['code'], code)
        self.assertNoSecrets(response.content.decode())

    def assertNoSecrets(self, *texts):
        for text in texts:
            for secret in SECRETS:
                self.assertNotIn(secret, str(text))
            self.assertNotIn('gAAAAA', str(text))

    def audits(self, action):
        return list(AccessAuditLog.objects.filter(action=action))


# ── Revocación ───────────────────────────────────────────────────────────────

class RevokeTests(_Base):
    def test_revocation_is_local_blocks_every_channel_and_keeps_history(self):
        self.assertEqual(self.deliver(PHONE).status_code, 200)
        body = self.ok(self.revoke())
        self.assertEqual((body['outcome'], body['changed'], body['authorization_id']),
                         ('revoked', True, self.authorization_id))
        self.assertEqual(body['revocation'], {'scope': 'local', 'meta_revocation': 'not_performed'})
        rows = {r['id']: r for r in body['channels']}
        self.assertEqual(set(rows), {str(self.channel.pk), str(self.second.pk)})
        for row in rows.values():
            self.assertEqual(row['local_status'], 'whatsapp_authorization_revoked')
            self.assertTrue(row['is_active'])  # el canal se conserva
        for phone in (PHONE, PHONE_2):
            response = self.deliver(phone)
            self.assertEqual((response.status_code, response.json()['error']['code']),
                             (403, 'whatsapp_authorization_revoked'))
        authorization = self.authorization()
        self.assertEqual(authorization.get_token(), TOKEN)  # cifrado conservado, nada se borra
        self.assertIsNotNone(authorization.revoked_at)
        self.assertEqual(AgentChannel.objects.filter(whatsapp_authorization=authorization).count(), 2)
        [audit] = self.audits('WHATSAPP_AUTHORIZATION_REVOKED')
        self.assertEqual((audit.details['reason'], audit.details['meta_revocation']), (REASON, 'not_performed'))
        self.assertIsNone(wa.channel_meta_verification(self.fresh(self.channel)))

    def test_idempotent_and_terminal(self):
        self.ok(self.revoke())
        revoked_at = self.authorization().revoked_at
        body = self.ok(self.revoke())
        self.assertEqual((body['outcome'], body['changed']), ('already_revoked', False))
        self.assertEqual(self.authorization().revoked_at, revoked_at)
        self.assertEqual(len(self.audits('WHATSAPP_AUTHORIZATION_REVOKED')), 1)
        # Nada la reactiva: ni rotar ni revincular el mismo número con otro token.
        rotate = self.admin.post(
            f'/api/v1/platform-admin/clients/{self.business.pk}/whatsapp-connections/authorizations/'
            f'{self.authorization_id}/rotate/', {'access_token': TOKEN_2, 'reason': 'x'}, format='json',
        )
        self.assertEqual((rotate.status_code, rotate.json()['code']), (409, 'whatsapp_authorization_revoked'))
        with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
            wl.link_whatsapp_channel(business=self.business, waba_id=WABA, phone_number_id=PHONE, token=TOKEN_2,
                                     actor=self.actor, reason='x', source='assisted', session=FakeSession(routes()))
        self.assertEqual(ctx.exception.code, 'channel_credential_conflict')
        self.assertEqual(self.authorization().status, 'revoked')

    def test_isolation_platform_and_missing(self):
        other = _business()
        _reception(other)
        self.error(self.revoke(business=other), 404, 'authorization_not_found')
        platform = wa.create_whatsapp_authorization(token=TOKEN_2, actor=self.actor, platform=True)
        self.error(self.revoke(authorization_id=platform.pk), 404, 'authorization_not_found')
        self.error(self.revoke(authorization_id=uuid.uuid4()), 404, 'authorization_not_found')
        self.assertEqual(WhatsAppAuthorization.objects.get(pk=platform.pk).status, 'active')
        self.assertEqual(self.authorization().status, 'active')


# ── Desactivación ────────────────────────────────────────────────────────────

class DeactivateTests(_Base):
    def test_deactivation_blocks_only_that_channel(self):
        body = self.ok(self.deactivate())
        self.assertEqual((body['outcome'], body['changed'], body['channel_id']),
                         ('deactivated', True, str(self.channel.pk)))
        self.assertEqual(body['effects'], {
            'credential_delivery': 'blocked', 'authorization_revoked': False, 'meta_webhook_unsubscribed': False,
        })
        [row] = body['channels']
        self.assertEqual((row['is_active'], row['local_status'], row['waba_id'], row['phone_number_id']),
                         (False, 'channel_not_active', WABA, PHONE))
        self.assertIsNotNone(row['deactivated_at'])
        response = self.deliver(PHONE)
        self.assertEqual((response.status_code, response.json()['error']['code']), (403, 'channel_disabled'))
        self.assertEqual(self.deliver(PHONE_2).status_code, 200)  # el otro canal de la autorización sigue
        self.assertEqual(self.authorization().status, 'active')
        stored = self.fresh(self.channel)
        self.assertEqual((stored.whatsapp_authorization_id, stored.agent_instance_id),
                         (uuid.UUID(self.authorization_id), self.instance.pk))
        self.assertIsNone(wa.channel_meta_verification(stored))
        [audit] = self.audits('WHATSAPP_CHANNEL_DEACTIVATED')
        self.assertEqual((audit.details['reason'], audit.details['other_active_channels_on_authorization']), (REASON, 1))

    def test_idempotent(self):
        self.ok(self.deactivate())
        deactivated_at = self.fresh(self.channel).deactivated_at
        body = self.ok(self.deactivate())
        self.assertEqual((body['outcome'], body['changed']), ('already_inactive', False))
        self.assertEqual(self.fresh(self.channel).deactivated_at, deactivated_at)
        self.assertEqual(len(self.audits('WHATSAPP_CHANNEL_DEACTIVATED')), 1)

    def test_isolation_between_clients(self):
        other = _business()
        _reception(other)
        self.error(self.deactivate(business=other), 404, 'channel_not_found')
        self.assertTrue(self.fresh(self.channel).is_active)

    def test_deactivated_channel_cannot_be_reverified_or_rotated_alone(self):
        self.ok(self.deactivate())
        with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
            wv.reverify_whatsapp_channel(business=self.business, channel_id=self.channel.pk, actor=self.actor,
                                         session=FakeSession(routes()))
        self.assertEqual(ctx.exception.code, 'channel_not_active')


# ── Seguridad operativa ──────────────────────────────────────────────────────

class OperationalTests(_Base):
    def test_works_with_attention_enabled_and_never_touches_it(self):
        config = enable_reception_attention(self.business)
        before = ReceptionistConfig.objects.filter(pk=config.pk).values().get()
        self.ok(self.deactivate())
        self.ok(self.revoke())
        self.assertEqual(ReceptionistConfig.objects.filter(pk=config.pk).values().get(), before)

    def test_works_with_suspended_or_canceled_reception(self):
        SubscriptionV2.objects.filter(pk=self.subscription.pk).update(status=SubscriptionV2.Status.SUSPENDED)
        self.ok(self.deactivate())
        SubscriptionV2.objects.filter(pk=self.subscription.pk).update(status=SubscriptionV2.Status.CANCELED)
        self.ok(self.revoke())
        # PROD-10D3: superadmin lee las conexiones en modo restrictivo; operations y
        # el resto de operaciones (vincular incluido) siguen con el gate normal.
        response = self.admin.get(f'/api/v1/platform-admin/clients/{self.business.pk}/whatsapp-connections/')
        self.assertEqual((response.status_code, response.json()['access_scope']), (200, 'restrictive_only'))
        operations = staff_client('operations').get(
            f'/api/v1/platform-admin/clients/{self.business.pk}/whatsapp-connections/')
        self.assertEqual(operations.status_code, 404)
        link = self.admin.post(f'/api/v1/platform-admin/clients/{self.business.pk}/whatsapp-connections/',
                               {'waba_id': WABA, 'phone_number_id': '5491100999', 'access_token': TOKEN_2, 'reason': 'x'},
                               format='json')
        self.assertEqual(link.status_code, 404)

    def test_branch_or_missing_business(self):
        branch = _business()
        branch.parent = self.business
        branch.save(update_fields=['parent'])
        self.error(self.revoke(business=branch), 404, 'client_not_found')
        self.error(self.deactivate(business=999999), 404, 'client_not_found')

    def test_permissions(self):
        for client in (staff_client('operations'), staff_client('support'), member_client(self.business)[0]):
            self.assertEqual(self.revoke(client=client).status_code, 403)
            self.assertEqual(self.deactivate(client=client).status_code, 403)
        self.assertEqual(self.authorization().status, 'active')
        self.assertTrue(self.fresh(self.channel).is_active)

    def test_strict_body(self):
        for data in ({}, {'reason': '   '}, {'reason': REASON, 'force': True}, {'reason': REASON, 'access_token': TOKEN}):
            for response in (self.revoke(data=data), self.deactivate(data=data)):
                self.assertEqual(response.status_code, 400, response.content)
                self.assertNoSecrets(response.content.decode())
        self.assertEqual(self.authorization().status, 'active')

    def test_no_secrets_in_logs_and_audits(self):
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger('apps.leads').debug('marker')
            self.deactivate()
            self.revoke()
        self.assertNoSecrets(*logs.output)
        for row in AccessAuditLog.objects.all():
            self.assertNoSecrets(row.details)


# ── Números históricos ───────────────────────────────────────────────────────

class HistoricalNumberTests(_Base):
    def link(self, business, phone=PHONE):
        return wl.link_whatsapp_channel(business=business, waba_id=WABA, phone_number_id=phone, token=TOKEN_2,
                                        actor=self.actor, reason='x', source='assisted',
                                        session=FakeSession(routes(phone_response=phones(phone))))

    def test_deactivated_number_is_not_reassigned_or_relinked(self):
        self.ok(self.deactivate())
        other = _business()
        _reception(other)
        for business in (other, self.business):
            with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
                self.link(business)
            self.assertEqual(ctx.exception.code, 'phone_number_unavailable')
        self.assertEqual(AgentChannel.objects.filter(phone_number_id=PHONE).count(), 1)
        self.assertEqual(WhatsAppAuthorization.objects.count(), 1)

    def test_endpoint_reports_without_revealing_history(self):
        self.ok(self.deactivate())
        other = _business()
        _reception(other)
        with mock.patch.object(mg.requests, 'request', new=FakeSession(routes()).request):
            response = self.admin.post(
                f'/api/v1/platform-admin/clients/{other.pk}/whatsapp-connections/',
                {'waba_id': WABA, 'phone_number_id': PHONE, 'access_token': TOKEN_2, 'reason': 'x'}, format='json',
            )
        self.assertEqual((response.status_code, response.json()['code']), (409, 'phone_number_unavailable'))
        self.assertNotIn(str(self.business.pk), response.content.decode())

    def test_history_detected_under_lock_after_meta(self):
        """El número no existía al empezar; durante Meta otro comercio lo vincula y lo desactiva."""
        other = _business()
        _reception(other)
        phone_3 = '777000333444'
        real = mg.verify_whatsapp_resources

        def verify_then_history(**kwargs):
            result = real(**kwargs)
            channel = make_channel(self.instance, self.business, phone_number_id=phone_3)
            wr.deactivate_whatsapp_channel(business=self.business, channel_id=channel.pk, actor=self.actor,
                                           reason=REASON)
            return result

        with mock.patch.object(wl, 'verify_whatsapp_resources', side_effect=verify_then_history):
            with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
                self.link(other, phone=phone_3)
        self.assertEqual(ctx.exception.code, 'phone_number_unavailable')
        self.assertFalse(AgentChannel.objects.filter(phone_number_id=phone_3, business=other).exists())


# ── Carreras y atomicidad ────────────────────────────────────────────────────

class RaceAndRollbackTests(_Base):
    def test_reverification_in_flight_cannot_restore_evidence_after_revocation(self):
        real = mg.verify_whatsapp_resources

        def verify_then_revoke(**kwargs):
            result = real(**kwargs)
            wr.revoke_business_whatsapp_authorization(business=self.business, authorization_id=self.authorization_id,
                                                      actor=self.actor, reason=REASON)
            return result

        with mock.patch.object(mg, 'verify_whatsapp_resources', side_effect=verify_then_revoke):
            with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
                wv.reverify_whatsapp_channel(business=self.business, channel_id=self.channel.pk, actor=self.actor,
                                             session=FakeSession(routes()))
        self.assertEqual(ctx.exception.code, 'channel_changed_concurrently')
        self.assertIsNone(wa.channel_meta_verification(self.fresh(self.channel)))
        self.assertEqual(self.authorization().status, 'revoked')
        self.assertEqual(self.audits('WHATSAPP_CHANNEL_VERIFIED'), [])

    def test_reverification_in_flight_after_deactivation(self):
        real = mg.verify_whatsapp_resources

        def verify_then_deactivate(**kwargs):
            result = real(**kwargs)
            wr.deactivate_whatsapp_channel(business=self.business, channel_id=self.channel.pk, actor=self.actor,
                                           reason=REASON)
            return result

        with mock.patch.object(mg, 'verify_whatsapp_resources', side_effect=verify_then_deactivate):
            with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
                wv.reverify_whatsapp_channel(business=self.business, channel_id=self.channel.pk, actor=self.actor,
                                             session=FakeSession(routes()))
        self.assertEqual(ctx.exception.code, 'channel_changed_concurrently')
        self.assertFalse(self.fresh(self.channel).is_active)

    def test_rotation_in_flight_after_deactivation_or_revocation(self):
        for restrict in (
            lambda: wr.deactivate_whatsapp_channel(business=self.business, channel_id=self.second.pk,
                                                   actor=self.actor, reason=REASON),
            lambda: wr.revoke_business_whatsapp_authorization(business=self.business,
                                                              authorization_id=self.authorization_id,
                                                              actor=self.actor, reason=REASON),
        ):
            real = mg.verify_whatsapp_resources
            done = []

            def verify_then_restrict(**kwargs):
                result = real(**kwargs)
                if not done:
                    done.append(restrict())
                return result

            with mock.patch.object(mg, 'verify_whatsapp_resources', side_effect=verify_then_restrict):
                with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
                    wv.rotate_verified_whatsapp_authorization(
                        business=self.business, authorization_id=self.authorization_id, token=TOKEN_2,
                        actor=self.actor, reason='x',
                        session=FakeSession(routes(phone_response=phones(PHONE, PHONE_2))),
                    )
            self.assertIn(ctx.exception.code, ('channel_changed_concurrently', 'authorization_without_active_channels'))
            self.assertEqual(self.authorization().get_token(), TOKEN)

    def test_audit_failure_rolls_back_deactivation(self):
        with mock.patch.object(wr, 'record_platform_action', side_effect=RuntimeError('audit down')):
            with self.assertRaises(RuntimeError):
                wr.deactivate_whatsapp_channel(business=self.business, channel_id=self.channel.pk, actor=self.actor,
                                               reason=REASON)
        channel = self.fresh(self.channel)
        self.assertEqual((channel.is_active, channel.deactivated_at), (True, None))

    def test_audit_failure_rolls_back_revocation(self):
        with mock.patch.object(wa, 'record_platform_action', side_effect=RuntimeError('audit down')):
            with self.assertRaises(RuntimeError):
                wr.revoke_business_whatsapp_authorization(business=self.business,
                                                          authorization_id=self.authorization_id,
                                                          actor=self.actor, reason=REASON)
        authorization = self.authorization()
        self.assertEqual((authorization.status, authorization.revoked_at), ('active', None))


# ── Concurrencia real (PostgreSQL) ───────────────────────────────────────────

@override_settings(**LINK_SETTINGS)
class RestrictionConcurrencyTests(_Mixin, TransactionTestCase):
    available_apps = list(settings.INSTALLED_APPS)

    def setUp(self):
        self.make_world()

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

    def reverify(self):
        return wv.reverify_whatsapp_channel(business=self.business, channel_id=self.channel.pk, actor=self.actor,
                                            session=FakeSession(routes())).outcome

    def revoke_now(self):
        return wr.revoke_business_whatsapp_authorization(business=self.business, authorization_id=self.authorization_id,
                                                         actor=self.actor, reason=REASON).outcome

    def deactivate_now(self):
        return wr.deactivate_whatsapp_channel(business=self.business, channel_id=self.channel.pk, actor=self.actor,
                                              reason=REASON).outcome

    def test_revocation_holding_locks_then_reverification(self):
        results = self.race(self.revoke_now, self.reverify, slow_target=wa, slow_attr='record_platform_action')
        self.assertEqual(results['first'], 'revoked')
        self.assertIn(results['second'], ('channel_changed_concurrently', 'whatsapp_authorization_revoked'))
        self.assertIsNone(wa.channel_meta_verification(self.fresh(self.channel)))

    def test_reverification_holding_locks_then_revocation(self):
        results = self.race(self.reverify, self.revoke_now, slow_target=wv, slow_attr='record_platform_action')
        self.assertEqual(results, {'first': 'verified', 'second': 'revoked'})
        self.assertIsNone(wa.channel_meta_verification(self.fresh(self.channel)))  # la revocación posterior la anula

    def test_deactivation_holding_locks_then_reverification(self):
        results = self.race(self.deactivate_now, self.reverify, slow_target=wr, slow_attr='record_platform_action')
        self.assertEqual(results['first'], 'deactivated')
        self.assertIn(results['second'], ('channel_changed_concurrently', 'channel_not_active'))
        self.assertFalse(self.fresh(self.channel).is_active)
