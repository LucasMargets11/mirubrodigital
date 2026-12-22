"""YC-1 — soporte YCloud en Mi Rubro (backend, sin bot compatible todavía).

Todo ficticio: ningún id, número, API key ni secreto reales; ninguna llamada a
YCloud ni a Meta. PostgreSQL real del runner (los triggers de 0024 son
DEFERRABLE y solo se evalúan al confirmar: esas pruebas usan
TransactionTestCase).

Cubre: alta administrativa y sus reglas de identidad (pnid, número visible
54/549, canales no identificables, historia, WABA dedicada, Embedded Signup en
curso), cifrado y no exposición de secretos, contratos v2/v3, endpoint del
secreto del webhook (autenticación, autorización, aislamiento, no-store),
exclusión mutua con Meta (servicios y PostgreSQL), concurrencia, protección de
coexistencia apagada por defecto, aprobación ligada a la generación,
atestación de capacidad, eventos de cuenta/número con su alcance,
migración 0024 (preflight, aplicación, rollback), mensajes humanos y el
receiver sin regresiones, privacidad y el comando de administración.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import logging
import os
import threading
import uuid
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.utils import DatabaseError
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import AccessAuditLog
from apps.billing.tests.test_reception_service_02b import _business, _reception, _superadmin
from apps.leads.models import (
    AgentCapabilityAttestation, AgentChannel, AgentCredential, Lead, LeadStaffMessage, ReceptionistConfig,
    WhatsAppEmbeddedSignup, YCloudConnection, YCloudConnectionEvent, phone_identity_key,
)
from apps.leads.services import agent_instance_scope as scope
from apps.leads.services import human_messages as hm
from apps.leads.services import receptionist_config as rc
from apps.leads.services import whatsapp_authorizations as wa
from apps.leads.services import ycloud_connections as yc
from apps.leads.services.privacy_requests import NOT_COVERED
from apps.leads.ycloud_preflight import migration_preflight

from .agent_client import sign_headers, signed_put
from .agent_client import make_payload
from .factories import SECRET, TEST_KEY, make_channel, make_credential, make_instance, make_state
from .test_receptionist_config_03a import complete
from .test_whatsapp_authorizations_04b import TOKEN, WABA

User = get_user_model()

API_KEY = 'yc-test-apikey-NOT-REAL-' + 'a' * 24
API_KEY_2 = 'yc-test-apikey-NOT-REAL-' + 'c' * 24
WH_SECRET = 'whsec-test-NOT-REAL-' + 'b' * 24
WH_SECRET_2 = 'whsec-test-NOT-REAL-' + 'd' * 24
SECRETS = (API_KEY, API_KEY_2, WH_SECRET, WH_SECRET_2)
YC_PNID, YC_WABA, YC_DISPLAY = '880000000001', '770000000001', '+5493764000001'
YC_PNID_2, YC_WABA_2, YC_DISPLAY_2 = '880000000002', '770000000002', '+5493764000002'
ENDPOINT_ID = 'wh_ep_test_0001'
AUTH_REF = 'AUT-TEST-0001 acta ficticia'
ENABLED = dict(
    AGENT_INTEGRATION_ENABLED=True, AGENT_SECRET_ENCRYPTION_KEY=TEST_KEY, WHATSAPP_YCLOUD_ENABLED=True,
    AGENT_WHATSAPP_CREDENTIAL_V3_ENABLED=True,
)
PILOT = dict(WHATSAPP_YCLOUD_AUTOREPLY_PILOT_ENABLED=True, WHATSAPP_YCLOUD_ECHO_CONTRACTS=frozenset({1}))
V3_KEYS = {
    'ok', 'contract_version', 'provider', 'business_id', 'phone_number_id', 'waba_id', 'from_e164', 'api_key',
    'connection_ref', 'connection_origin', 'endpoint_ref', 'coexistence',
}
SECRET_KEYS = {
    'ok', 'contract_version', 'provider', 'business_id', 'phone_number_id', 'waba_id', 'display_phone_e164',
    'endpoint_ref', 'webhook_endpoint_id', 'webhook_secret', 'connection_ref', 'restricted',
}


def _sfx() -> str:
    return uuid.uuid4().hex[:8]


def v3_path(pnid) -> str:
    return f'/api/v1/integrations/agent/channels/{pnid}/whatsapp-credential/v3/'


def v2_path(pnid) -> str:
    return f'/api/v1/integrations/agent/channels/{pnid}/whatsapp-credential/'


def secret_path(endpoint_ref) -> str:
    return f'/api/v1/integrations/agent/ycloud/connections/{endpoint_ref}/webhook-secret/'


EVENTS_PATH = '/api/v1/integrations/agent/whatsapp/ycloud-account-events/'


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(self.format(record) + repr(getattr(record, 'args', '')))


class _World:
    """Comercio de Recepcionista con la atención pausada + instancia + superadmin."""

    def make_world(self):
        self.business = _business()
        _reception(self.business)
        self.config = ReceptionistConfig.objects.create(
            business=self.business, **complete(), status='ready', automatic_attention_enabled=False,
        )
        self.instance = make_instance(f'yc-agent-{_sfx()}')
        self.credential = make_credential(self.instance, key_id=f'yck-{_sfx()}')
        self.actor = _superadmin()
        self.api = APIClient()

    def link(self, business=None, **overrides):
        data = dict(
            business=business or self.business, agent_instance=self.instance, phone_number_id=YC_PNID,
            waba_id=YC_WABA, display_phone_e164=YC_DISPLAY, webhook_endpoint_id=ENDPOINT_ID, api_key=API_KEY,
            webhook_secret=WH_SECRET, data_processing_authorization_ref=AUTH_REF, data_processing_reviewed=True,
            actor=self.actor, reason='Alta piloto YCloud (ficticia)',
        )
        data.update(overrides)
        return yc.link_ycloud_connection(**data)

    def other_business(self):
        other = _business()
        _reception(other)
        ReceptionistConfig.objects.create(business=other, **complete(), status='ready',
                                          automatic_attention_enabled=False)
        return other

    def meta_channel(self, business=None, pnid='5550000001', waba='', display=None, **kwargs):
        return make_channel(self.instance, business or self.business, phone_number_id=pnid, waba_id=waba,
                            display_phone_e164=display, **kwargs)

    def assertCode(self, code, fn, *args, **kwargs):
        with self.assertRaises(yc.YCloudError) as ctx:
            fn(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code, str(ctx.exception))
        for secret in SECRETS:
            self.assertNotIn(secret, str(ctx.exception))
        return ctx.exception

    def signed_get(self, path, credential=None, secret=SECRET, **kwargs):
        headers = sign_headers(path=path, body=b'', key_id=(credential or self.credential).key_id, secret=secret,
                               method='GET', **kwargs)
        return self.api.get(path, **headers)

    def signed_post(self, path, payload, credential=None):
        body = json.dumps(payload).encode()
        headers = sign_headers(path=path, body=body, key_id=(credential or self.credential).key_id, secret=SECRET,
                               method='POST')
        return self.api.post(path, data=body, content_type='application/json', **headers)

    def assertNoSecretsIn(self, *texts):
        for text in texts:
            for secret in SECRETS:
                self.assertNotIn(secret, str(text))


class _Base(_World, TestCase):
    def setUp(self):
        self.make_world()


# ── Banderas y valores por defecto ───────────────────────────────────────────

@override_settings(AGENT_SECRET_ENCRYPTION_KEY=TEST_KEY)
class DefaultsTests(_World, TestCase):
    def setUp(self):
        self.make_world()

    def test_all_flags_are_off_by_default(self):
        from django.conf import settings

        self.assertFalse(settings.WHATSAPP_YCLOUD_ENABLED)
        self.assertFalse(settings.AGENT_WHATSAPP_CREDENTIAL_V3_ENABLED)
        self.assertFalse(settings.WHATSAPP_YCLOUD_AUTOREPLY_PILOT_ENABLED)
        self.assertEqual(settings.WHATSAPP_YCLOUD_ECHO_CONTRACTS, frozenset())

    @override_settings(AGENT_SECRET_ENCRYPTION_KEY=TEST_KEY)
    def test_link_refused_with_flag_off(self):
        self.assertCode('ycloud_disabled', self.link)
        self.assertFalse(AgentChannel.objects.filter(provider='ycloud').exists())

    @override_settings(AGENT_INTEGRATION_ENABLED=True, AGENT_SECRET_ENCRYPTION_KEY=TEST_KEY)
    def test_v3_routes_do_not_exist_with_flag_off(self):
        for path in (v3_path(YC_PNID), secret_path('a' * 64)):
            self.assertEqual(self.signed_get(path).status_code, 503)
        self.assertEqual(self.signed_post(EVENTS_PATH, {'contract_version': 1, 'events': []}).status_code, 503)


# ── Alta administrativa ──────────────────────────────────────────────────────

@override_settings(**ENABLED)
class LinkTests(_Base):
    def test_link_creates_channel_and_connection(self):
        result = self.link()
        channel, conn = result.channel, result.connection
        channel.refresh_from_db()
        conn.refresh_from_db()
        self.assertEqual((channel.provider, channel.phone_number_id, channel.waba_id, channel.display_phone_e164),
                         ('ycloud', YC_PNID, YC_WABA, YC_DISPLAY))
        self.assertIsNone(channel.whatsapp_authorization_id)
        self.assertIsNone(channel.meta_verification)
        self.assertTrue(channel.is_active)
        self.assertEqual((conn.business_id, conn.agent_instance_id, conn.channel_id),
                         (self.business.pk, self.instance.pk, channel.pk))
        self.assertRegex(conn.endpoint_ref, r'^[0-9a-f]{64}$')
        self.assertEqual((conn.status, conn.credential_generation, conn.history_import),
                         ('active', 1, 'disabled'))
        self.assertIsNone(conn.autoreply_approved_at)
        self.assertEqual(conn.get_api_key(), API_KEY)
        self.assertEqual(conn.get_webhook_secret(), WH_SECRET)
        self.config.refresh_from_db()
        self.assertFalse(self.config.automatic_attention_enabled)
        audit = AccessAuditLog.objects.get(action='YCLOUD_CONNECTION_LINKED')
        self.assertEqual(audit.details['history_import'], 'disabled')
        self.assertNoSecretsIn(audit.details)

    def test_only_superadmin(self):
        support = _superadmin()
        support.account_profile.internal_role = 'support'
        support.account_profile.save(update_fields=['internal_role'])
        self.assertCode('actor_not_authorized', self.link, actor=support)
        self.assertCode('actor_not_authorized', self.link, actor=None)

    def test_requires_data_processing_review_and_authorization_ref(self):
        self.assertCode('data_processing_review_required', self.link, data_processing_reviewed=False)
        self.assertCode('data_processing_review_required', self.link, data_processing_reviewed='yes')
        self.assertCode('data_processing_authorization_required', self.link, data_processing_authorization_ref='')
        self.assertCode('reason_required', self.link, reason='  ')

    def test_requires_attention_paused(self):
        ReceptionistConfig.objects.filter(pk=self.config.pk).update(automatic_attention_enabled=True)
        self.assertCode('automatic_attention_must_be_paused', self.link)

    def test_requires_reception_business_and_enabled_instance(self):
        plain = _business()
        self.assertCode('business_not_eligible', self.link, business=plain)
        self.instance.is_enabled = False
        self.instance.save(update_fields=['is_enabled'])
        self.assertCode('agent_instance_unavailable', self.link)

    def test_instance_dedicated_to_another_business(self):
        scope.set_instance_scope(instance_id=self.instance.pk, business=self.other_business())
        self.assertCode(scope.BUSINESS_MISMATCH, self.link)

    def test_invalid_inputs_never_echo_secrets(self):
        self.assertCode('invalid_phone_number_id', self.link, phone_number_id='abc')
        self.assertCode('invalid_waba_id', self.link, waba_id='')
        self.assertCode('invalid_display_phone', self.link, display_phone_e164='+54 9 3764 000001')
        self.assertCode('invalid_webhook_endpoint_id', self.link, webhook_endpoint_id='has space')
        self.assertCode('invalid_api_key', self.link, api_key='short')
        self.assertCode('invalid_webhook_secret', self.link, webhook_secret=WH_SECRET + ' x')

    def test_one_open_connection_per_business(self):
        self.link()
        self.assertCode('ycloud_connection_exists', self.link, phone_number_id=YC_PNID_2, waba_id=YC_WABA_2,
                        display_phone_e164=YC_DISPLAY_2, webhook_endpoint_id='wh_ep_test_0002')

    def test_reconnection_after_revocation_creates_a_new_connection(self):
        first = self.link().connection
        yc.revoke_ycloud_connection(connection_id=first.pk, actor=self.actor, reason='Baja')
        second = self.link().connection
        self.assertNotEqual(first.pk, second.pk)
        self.assertNotEqual(first.channel_id, second.channel_id)
        self.assertNotEqual(first.endpoint_ref, second.endpoint_ref)
        self.assertEqual(YCloudConnection.objects.get(pk=first.pk).status, 'revoked')


@override_settings(**ENABLED)
class IdentityTests(_Base):
    def test_pnid_of_an_active_meta_channel(self):
        self.meta_channel(pnid=YC_PNID, display='+5491100000001')
        self.assertCode('phone_number_unavailable', self.link)

    def test_same_visible_number_with_54_or_549(self):
        self.assertEqual(phone_identity_key('+5493764000001'), phone_identity_key('+543764000001'))
        self.assertNotEqual(phone_identity_key('+543764000001'), phone_identity_key('+5403764000001'))
        self.meta_channel(pnid='5550000009', display='+543764000001')
        self.assertCode('phone_number_unavailable', self.link)

    def test_unidentifiable_active_channel_blocks_until_backfilled(self):
        legacy = self.meta_channel(pnid='5550000010')  # sin número visible
        self.assertCode('channel_identity_unverifiable', self.link)
        preflight = yc.identity_preflight()
        self.assertEqual([row['id'] for row in preflight['unidentifiable_active_channels']], [str(legacy.pk)])
        yc.set_channel_display_phone(channel_id=legacy.pk, display_phone_e164='+5491100000010', actor=self.actor,
                                     reason='Backfill del número visible')
        self.link()

    def test_backfill_refuses_overwrite_mismatch_and_ycloud(self):
        legacy = self.meta_channel(pnid='5550000011', meta_verification={
            'phone': {'display_phone_number': '+54 9 11 0000-0011'},
        })
        self.assertCode('display_phone_evidence_mismatch', yc.set_channel_display_phone, channel_id=legacy.pk,
                        display_phone_e164='+5491100009999', actor=self.actor, reason='x')
        yc.set_channel_display_phone(channel_id=legacy.pk, display_phone_e164='+5491100000011', actor=self.actor,
                                     reason='ok')
        self.assertCode('display_phone_already_set', yc.set_channel_display_phone, channel_id=legacy.pk,
                        display_phone_e164='+5491100000012', actor=self.actor, reason='x')
        channel = self.link().channel
        self.assertCode('channel_provider_mismatch', yc.set_channel_display_phone, channel_id=channel.pk,
                        display_phone_e164='+5491100000013', actor=self.actor, reason='x')

    def test_inactive_channel_without_number_does_not_block(self):
        self.meta_channel(pnid='5550000012', is_active=False, deactivated_at=timezone.now())
        self.link()

    def test_history_in_another_business_blocks_own_history_does_not(self):
        other = self.other_business()
        old = self.meta_channel(business=other, pnid=YC_PNID, display='+5491100000020')
        AgentChannel.objects.filter(pk=old.pk).update(is_active=False, deactivated_at=timezone.now())
        self.assertCode('phone_number_unavailable', self.link)
        AgentChannel.objects.filter(pk=old.pk).update(business=self.business)
        self.link()

    def test_history_by_visible_number_in_another_business(self):
        other = self.other_business()
        self.meta_channel(business=other, pnid='5550000021', display='+543764000001', is_active=False,
                          deactivated_at=timezone.now())
        self.assertCode('phone_number_unavailable', self.link)

    def test_waba_in_use_by_another_active_channel_even_same_business(self):
        self.meta_channel(pnid='5550000030', waba=YC_WABA, display='+5491100000030')
        self.assertCode('ycloud_waba_in_use', self.link)

    def test_embedded_signup_in_progress(self):
        WhatsAppEmbeddedSignup.objects.create(
            business=self.other_business(), attempt_token_digest='x' * 64, status='exchanged',
            verified_waba_id=YC_WABA, verified_phone_number_id='5550000040', expires_at=timezone.now(),
        )
        self.assertCode('ycloud_signup_in_progress', self.link)

    def test_terminal_embedded_signup_does_not_block(self):
        WhatsAppEmbeddedSignup.objects.create(
            business=self.other_business(), attempt_token_digest='x' * 64, status='failed',
            verified_waba_id=YC_WABA, expires_at=timezone.now(),
        )
        self.link()

    def test_shared_platform_waba_for_meta_is_preserved(self):
        other = self.other_business()
        self.meta_channel(pnid='5550000050', waba='1999999999', display='+5491100000050')
        self.meta_channel(business=other, pnid='5550000051', waba='1999999999', display='+5491100000051')
        self.assertEqual(AgentChannel.objects.filter(waba_id='1999999999', is_active=True).count(), 2)
        self.link()  # otra WABA: no la afecta


# ── Secretos ─────────────────────────────────────────────────────────────────

@override_settings(**ENABLED)
class SecretExposureTests(_Base):
    def test_encrypted_at_rest_and_not_in_str_or_rows(self):
        conn = self.link().connection
        row = YCloudConnection.objects.filter(pk=conn.pk).values().get()
        self.assertTrue(row['encrypted_api_key'].startswith('gAAAAA'))
        self.assertTrue(row['encrypted_webhook_secret'].startswith('gAAAAA'))
        self.assertNoSecretsIn(row, str(conn), repr(conn))

    def test_logs_audits_and_admin_payload_never_contain_secrets(self):
        handler = _Capture()
        root = logging.getLogger()
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)
        conn = self.link().connection
        yc.rotate_ycloud_credentials(connection_id=conn.pk, actor=self.actor, reason='Rotación', api_key=API_KEY_2,
                                     webhook_secret=WH_SECRET_2)
        self.assertCode('invalid_api_key', yc.rotate_ycloud_credentials, connection_id=conn.pk, actor=self.actor,
                        reason='x', api_key=API_KEY + '\n')
        yc.revoke_ycloud_connection(connection_id=conn.pk, actor=self.actor, reason='Baja')
        channel = AgentChannel.objects.get(pk=conn.channel_id)
        self.assertNoSecretsIn(
            handler.records, list(AccessAuditLog.objects.values_list('details', flat=True)),
            yc.admin_block(channel), wa.admin_whatsapp_channel(channel, timezone.now()),
        )

    def test_django_admin_is_read_only_and_shows_no_secret(self):
        conn = self.link().connection
        admin_user = User.objects.create_superuser(username=f'root-{_sfx()}', email=f'{_sfx()}@x.test',
                                                   password='x-not-real')
        client = self.client
        client.force_login(admin_user)
        for url in (reverse('admin:leads_ycloudconnection_changelist'),
                    reverse('admin:leads_ycloudconnection_change', args=[conn.pk]),
                    reverse('admin:leads_agentchannel_change', args=[conn.channel_id])):
            response = client.get(url)
            self.assertEqual(response.status_code, 200, url)
            html = response.content.decode()
            self.assertNoSecretsIn(html)
            self.assertNotIn(YCloudConnection.objects.get(pk=conn.pk).encrypted_api_key, html)
        self.assertEqual(client.get(reverse('admin:leads_ycloudconnection_add')).status_code, 403)
        response = client.post(reverse('admin:leads_ycloudconnection_delete', args=[conn.pk]), {'post': 'yes'})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(YCloudConnection.objects.filter(pk=conn.pk).exists())


# ── Contratos v2 / v3 ────────────────────────────────────────────────────────

@override_settings(**ENABLED)
class CredentialContractTests(_Base):
    def setUp(self):
        super().setUp()
        self.conn = self.link().connection

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(response['Pragma'], 'no-cache')
        return response.json()

    def test_v3_ycloud_payload(self):
        body = self.ok(self.signed_get(v3_path(YC_PNID)))
        self.assertEqual(set(body), V3_KEYS)
        self.assertEqual(body, {
            'ok': True, 'contract_version': 3, 'provider': 'ycloud', 'business_id': self.business.pk,
            'phone_number_id': YC_PNID, 'waba_id': YC_WABA, 'from_e164': YC_DISPLAY, 'api_key': API_KEY,
            'connection_ref': yc.connection_ref(self.conn.channel), 'connection_origin': 'ycloud_coexistence',
            'endpoint_ref': self.conn.endpoint_ref, 'coexistence': True,
        })

    def test_v2_refuses_ycloud_channels(self):
        response = self.signed_get(v2_path(YC_PNID))
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.json()['error']['code'], 'credential_contract_unsupported')
        self.assertNoSecretsIn(response.content.decode())

    def test_v2_and_v3_for_meta(self):
        meta = self.meta_channel(pnid='5550000100', display='+5491100000100')
        authorization = wa.create_whatsapp_authorization(token=TOKEN, actor=self.actor, owner_business=self.business)
        wa.associate_channel(channel_id=meta.pk, authorization_id=authorization.pk, waba_id=WABA, actor=self.actor)
        v2 = self.signed_get(v2_path('5550000100'))
        self.assertEqual(v2.status_code, 200, v2.content)
        v2_body = v2.json()
        self.assertEqual(v2_body['contract_version'], 2)
        self.assertNotIn('provider', v2_body)
        v3_body = self.ok(self.signed_get(v3_path('5550000100')))
        self.assertEqual(v3_body, {**v2_body, 'contract_version': 3, 'provider': 'meta'})

    def test_connection_ref_changes_with_rotation(self):
        first = self.ok(self.signed_get(v3_path(YC_PNID)))['connection_ref']
        yc.rotate_ycloud_credentials(connection_id=self.conn.pk, actor=self.actor, reason='Rotación',
                                     api_key=API_KEY_2)
        body = self.ok(self.signed_get(v3_path(YC_PNID)))
        self.assertNotEqual(body['connection_ref'], first)
        self.assertEqual(body['api_key'], API_KEY_2)

    def test_restricted_and_revoked(self):
        YCloudConnection.objects.filter(pk=self.conn.pk).update(
            status='restricted', restriction_scope='waba', restriction_code='waba_restricted',
            restricted_at=timezone.now(),
        )
        response = self.signed_get(v3_path(YC_PNID))
        self.assertEqual((response.status_code, response.json()['error']['code']),
                         (403, 'ycloud_connection_restricted'))
        self.assertNoSecretsIn(response.content.decode())
        YCloudConnection.objects.filter(pk=self.conn.pk).update(
            status='active', restriction_scope='', restriction_code='', restricted_at=None,
        )
        yc.revoke_ycloud_connection(connection_id=self.conn.pk, actor=self.actor, reason='Baja')
        response = self.signed_get(v3_path(YC_PNID))
        self.assertIn(response.status_code, (403, 404))
        self.assertNoSecretsIn(response.content.decode())

    def test_other_instance_cannot_read_the_api_key(self):
        foreign = make_instance(f'yc-foreign-{_sfx()}')
        foreign_credential = make_credential(foreign, key_id=f'yck-f-{_sfx()}')
        response = self.signed_get(v3_path(YC_PNID), credential=foreign_credential)
        self.assertIn(response.status_code, (403, 404))
        self.assertNoSecretsIn(response.content.decode())

    def test_ycloud_flag_off_after_linking(self):
        with override_settings(WHATSAPP_YCLOUD_ENABLED=False):
            response = self.signed_get(v3_path(YC_PNID))
        self.assertEqual((response.status_code, response.json()['error']['code']), (403, 'ycloud_disabled'))

    def test_bad_signature(self):
        response = self.signed_get(v3_path(YC_PNID), secret='wrong-secret-0123456789abcdef')
        self.assertEqual(response.status_code, 401)
        self.assertNoSecretsIn(response.content.decode())


@override_settings(**ENABLED)
class WebhookSecretEndpointTests(_Base):
    def setUp(self):
        super().setUp()
        self.conn = self.link().connection
        self.path = secret_path(self.conn.endpoint_ref)

    def unavailable(self, response):
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(response.json()['error']['code'], 'ycloud_connection_unavailable')
        self.assertNoSecretsIn(response.content.decode())
        return response.json()

    def test_returns_the_secret_to_the_owner_instance(self):
        response = self.signed_get(self.path)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response['Cache-Control'], response['Pragma']), ('no-store', 'no-cache'))
        body = response.json()
        self.assertEqual(set(body), SECRET_KEYS)
        self.assertEqual((body['webhook_secret'], body['business_id'], body['webhook_endpoint_id'],
                          body['restricted'], body['provider']),
                         (WH_SECRET, self.business.pk, ENDPOINT_ID, False, 'ycloud'))

    def test_requires_valid_hmac(self):
        self.assertEqual(self.api.get(self.path).status_code, 401)
        self.assertEqual(self.signed_get(self.path, secret='wrong-secret-0123456789abcdef').status_code, 401)
        # La firma cubre la ruta: una firma de otra ruta no sirve.
        headers = sign_headers(path=secret_path('f' * 64), body=b'', key_id=self.credential.key_id, secret=SECRET,
                               method='GET')
        self.assertEqual(self.api.get(self.path, **headers).status_code, 401)

    def test_endpoint_ref_is_not_authentication(self):
        foreign = make_instance(f'yc-foreign-{_sfx()}')
        foreign_credential = make_credential(foreign, key_id=f'yck-f-{_sfx()}')
        a = self.unavailable(self.signed_get(self.path, credential=foreign_credential))
        b = self.unavailable(self.signed_get(secret_path('e' * 64)))
        a.pop('request_id', None)
        b.pop('request_id', None)
        self.assertEqual(a, b)  # sin enumeración

    def test_revoked_or_inactive_business(self):
        self.business.status = 'suspended'
        self.business.save(update_fields=['status'])
        self.unavailable(self.signed_get(self.path))
        self.business.status = 'active'
        self.business.save(update_fields=['status'])
        yc.revoke_ycloud_connection(connection_id=self.conn.pk, actor=self.actor, reason='Baja')
        self.unavailable(self.signed_get(self.path))

    def test_no_fallback_after_rotation(self):
        yc.rotate_ycloud_credentials(connection_id=self.conn.pk, actor=self.actor, reason='Rotación',
                                     webhook_secret=WH_SECRET_2)
        body = self.signed_get(self.path).json()
        self.assertEqual(body['webhook_secret'], WH_SECRET_2)
        self.assertNotIn(WH_SECRET, json.dumps(body))

    def test_restricted_connection_still_verifies_webhooks(self):
        YCloudConnection.objects.filter(pk=self.conn.pk).update(
            status='restricted', restriction_scope='waba', restriction_code='waba_restricted',
            restricted_at=timezone.now(),
        )
        self.assertTrue(self.signed_get(self.path).json()['restricted'])

    def test_malformed_endpoint_ref_is_not_routed(self):
        self.assertEqual(self.signed_get(secret_path('XYZ')).status_code, 404)


# ── Coexistencia y respuestas automáticas ────────────────────────────────────

@override_settings(**ENABLED)
class CoexistenceTests(_Base):
    def setUp(self):
        super().setUp()
        self.result = self.link()
        self.conn, self.channel = self.result.connection, self.result.channel

    def block(self, credential=None):
        channel = AgentChannel.objects.get(pk=self.channel.pk)
        return yc.autoreply_block(channel, credential=credential)

    def attest(self, credential=None):
        return yc.attest_echo_capability(credential_key_id=(credential or self.credential).key_id,
                                         contract_version=1, build_ref='sha256:' + 'a' * 16, actor=self.actor,
                                         reason='Atestación ficticia')

    def test_blocked_by_default_even_with_approval(self):
        yc.approve_autoreply(connection_id=self.conn.pk, actor=self.actor, reason='Aprobado')
        self.assertEqual(self.block(), 'ycloud_autoreply_pilot_disabled')
        self.assertCode('echo_contract_not_supported', self.attest)

    def test_yc1_has_no_compatible_bot(self):
        # Sin versiones admitidas del contrato de echoes no hay atestación posible.
        with override_settings(WHATSAPP_YCLOUD_AUTOREPLY_PILOT_ENABLED=True):
            yc.approve_autoreply(connection_id=self.conn.pk, actor=self.actor, reason='Aprobado')
            self.assertEqual(self.block(), 'agent_echo_capability_unverified')
            with self.assertRaises(rc.ReceptionistConfigError) as ctx:
                rc.update_receptionist_config(self.business, {
                    'automatic_attention_enabled': True, 'expected_version': self.config.version,
                }, actor=self.actor, source=rc.SOURCE_PLATFORM_ADMIN)
        self.assertEqual(ctx.exception.code, 'coexistence_autoreply_not_supported')
        self.assertEqual(ctx.exception.extra['reason'], 'agent_echo_capability_unverified')

    @override_settings(**PILOT)
    def test_every_condition_is_required(self):
        self.assertEqual(self.block(), 'ycloud_autoreply_not_approved')
        yc.approve_autoreply(connection_id=self.conn.pk, actor=self.actor, reason='Aprobado')
        self.assertEqual(self.block(), 'agent_echo_capability_unverified')
        attestation = self.attest()
        self.assertIsNone(self.block())
        self.assertIsNone(self.block(credential=self.credential))
        other_credential = make_credential(self.instance, key_id=f'yck-2-{_sfx()}')
        self.assertEqual(self.block(credential=other_credential), 'agent_echo_capability_unverified')
        with override_settings(WHATSAPP_YCLOUD_ECHO_CONTRACTS=frozenset({2})):
            self.assertEqual(self.block(), 'agent_echo_capability_unverified')
        yc.revoke_echo_capability(attestation_id=attestation.pk, actor=self.actor, reason='Revocada')
        self.assertEqual(self.block(), 'agent_echo_capability_unverified')

    @override_settings(**PILOT)
    def test_attestation_requires_active_credential_and_valid_build(self):
        self.credential.status = AgentCredential.Status.REVOKED
        self.credential.revoked_at = timezone.now()
        self.credential.save(update_fields=['status', 'revoked_at'])
        self.assertCode('agent_credential_not_active', self.attest)
        active = make_credential(self.instance, key_id=f'yck-3-{_sfx()}')
        self.assertCode('invalid_build_ref', yc.attest_echo_capability, credential_key_id=active.key_id,
                        contract_version=1, build_ref='x', actor=self.actor, reason='x')
        self.attest(active)
        self.assertCode('capability_already_attested', self.attest, active)

    @override_settings(**PILOT)
    def test_enable_attention_when_everything_holds_then_rotation_pauses(self):
        yc.approve_autoreply(connection_id=self.conn.pk, actor=self.actor, reason='Aprobado')
        self.attest()
        config = rc.update_receptionist_config(self.business, {
            'automatic_attention_enabled': True, 'expected_version': self.config.version,
        }, actor=self.actor, source=rc.SOURCE_PLATFORM_ADMIN)
        self.assertTrue(config.automatic_attention_enabled)
        yc.rotate_ycloud_credentials(connection_id=self.conn.pk, actor=self.actor, reason='Rotación',
                                     api_key=API_KEY_2)
        config.refresh_from_db()
        conn = YCloudConnection.objects.get(pk=self.conn.pk)
        self.assertFalse(config.automatic_attention_enabled)
        self.assertEqual((conn.credential_generation, conn.autoreply_approved_generation), (2, None))
        self.assertEqual(self.block(), 'ycloud_autoreply_not_approved')

    @override_settings(**PILOT)
    def test_agent_config_revalidates_on_every_delivery(self):
        yc.approve_autoreply(connection_id=self.conn.pk, actor=self.actor, reason='Aprobado')
        ReceptionistConfig.objects.filter(pk=self.config.pk).update(automatic_attention_enabled=True)
        body = rc.agent_receptionist_config(self.instance, phone_number_id=YC_PNID, business_id=self.business.pk,
                                            credential=self.credential)
        self.assertIs(body['channel']['coexistence'], True)
        self.assertIs(body['config']['automatic_attention_enabled'], False)
        self.assertEqual(body['config']['automatic_attention_block'], 'agent_echo_capability_unverified')
        self.attest()
        body = rc.agent_receptionist_config(self.instance, phone_number_id=YC_PNID, business_id=self.business.pk,
                                            credential=self.credential)
        self.assertIs(body['config']['automatic_attention_enabled'], True)
        self.assertIsNone(body['config']['automatic_attention_block'])

    def test_meta_agent_config_is_unchanged(self):
        meta = self.meta_channel(pnid='5550000200', display='+5491100000200')
        body = rc.agent_receptionist_config(self.instance, phone_number_id=meta.phone_number_id,
                                            business_id=self.business.pk)
        self.assertEqual(set(body['channel']), {'provider', 'phone_number_id'})
        self.assertNotIn('automatic_attention_block', body['config'])

    def test_approval_requires_active_connection_and_is_per_generation(self):
        yc.approve_autoreply(connection_id=self.conn.pk, actor=self.actor, reason='Aprobado')
        conn = YCloudConnection.objects.get(pk=self.conn.pk)
        self.assertTrue(conn.autoreply_approval_current)
        yc.withdraw_autoreply(connection_id=self.conn.pk, actor=self.actor, reason='Retirada')
        self.assertFalse(YCloudConnection.objects.get(pk=self.conn.pk).autoreply_approval_current)
        yc.revoke_ycloud_connection(connection_id=self.conn.pk, actor=self.actor, reason='Baja')
        self.assertCode('ycloud_connection_not_active', yc.approve_autoreply, connection_id=self.conn.pk,
                        actor=self.actor, reason='x')
        self.assertCode('ycloud_connection_revoked', yc.rotate_ycloud_credentials, connection_id=self.conn.pk,
                        actor=self.actor, reason='x', api_key=API_KEY_2)

    def test_revocation_is_idempotent_and_pauses_attention(self):
        ReceptionistConfig.objects.filter(pk=self.config.pk).update(automatic_attention_enabled=True)
        yc.revoke_ycloud_connection(connection_id=self.conn.pk, actor=self.actor, reason='Baja')
        yc.revoke_ycloud_connection(connection_id=self.conn.pk, actor=self.actor, reason='Baja otra vez')
        self.assertFalse(ReceptionistConfig.objects.get(pk=self.config.pk).automatic_attention_enabled)
        self.assertFalse(AgentChannel.objects.get(pk=self.channel.pk).is_active)
        self.assertEqual(AccessAuditLog.objects.filter(action='YCLOUD_CONNECTION_REVOKED').count(), 1)
        audit = AccessAuditLog.objects.get(action='YCLOUD_CONNECTION_REVOKED')
        self.assertIs(audit.details['provider_data_deleted'], False)

    def test_revocation_works_with_flag_off(self):
        with override_settings(WHATSAPP_YCLOUD_ENABLED=False):
            yc.revoke_ycloud_connection(connection_id=self.conn.pk, actor=self.actor, reason='Emergencia')
        self.assertEqual(YCloudConnection.objects.get(pk=self.conn.pk).status, 'revoked')


# ── Exclusión mutua y caminos de alta de Meta ───────────────────────────────

@override_settings(**ENABLED)
class MutualExclusionTests(_Base):
    def setUp(self):
        super().setUp()
        self.result = self.link()

    def test_meta_channel_on_the_ycloud_waba_or_number(self):
        with self.assertRaises(ValidationError):
            AgentChannel.objects.create(agent_instance=self.instance, business=self.other_business(),
                                        phone_number_id='5550000300', waba_id=YC_WABA)
        with self.assertRaises((ValidationError, IntegrityError)), transaction.atomic():
            AgentChannel.objects.create(agent_instance=self.instance, business=self.business,
                                        phone_number_id=YC_PNID, waba_id='')

    def test_require_waba_isolation_covers_all_meta_paths(self):
        with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx, transaction.atomic():
            wa.require_waba_isolation(self.other_business(), YC_WABA, {'5550000301'}, strict=False)
        self.assertEqual(ctx.exception.code, 'ycloud_connection_active')

    def test_associate_meta_channel_to_the_ycloud_waba(self):
        meta = self.meta_channel(pnid='5550000302', display='+5491100000302')
        authorization = wa.create_whatsapp_authorization(token=TOKEN, actor=self.actor, owner_business=self.business)
        with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
            wa.associate_channel(channel_id=meta.pk, authorization_id=authorization.pk, waba_id=YC_WABA,
                                 actor=self.actor)
        self.assertEqual(ctx.exception.code, 'ycloud_connection_active')

    def test_ycloud_channel_cannot_be_reassigned_or_provisioned(self):
        with self.assertRaises(scope.AgentInstanceScopeError) as ctx:
            scope.reassign_channel(channel_id=self.result.channel.pk,
                                   target_instance_id=make_instance(f'o-{_sfx()}').pk, actor=self.actor,
                                   reason='Reasignar')
        self.assertEqual(ctx.exception.code, scope.YCLOUD_CHANNEL_IMMUTABLE)
        with self.assertRaises(CommandError):
            call_command('provision_agent', '--provider', 'ycloud', stdout=io.StringIO(), stderr=io.StringIO())


# Embedded Signup (Meta) contra una WABA YCloud: reutiliza el mundo del PR 1.
from .test_whatsapp_embedded_signup_14 import PHONE as ES_PHONE, WABA as ES_WABA, _Base as _ESBase  # noqa: E402


@override_settings(WHATSAPP_YCLOUD_ENABLED=True)
class EmbeddedSignupVsYCloudTests(_ESBase):
    def _ycloud_on(self, *, waba, phone):
        other = _business()
        _reception(other)
        ReceptionistConfig.objects.create(business=other, **complete(), status='ready',
                                          automatic_attention_enabled=False)
        return yc.link_ycloud_connection(
            business=other, agent_instance=self.instance, phone_number_id=phone, waba_id=waba,
            display_phone_e164='+5493764999999', webhook_endpoint_id='wh_ep_es', api_key=API_KEY,
            webhook_secret=WH_SECRET, data_processing_authorization_ref=AUTH_REF, data_processing_reviewed=True,
            actor=_superadmin(), reason='YCloud previo',
        )

    def test_signup_on_a_ycloud_waba_fails(self):
        self._ycloud_on(waba=ES_WABA, phone='880000000099')
        response = self.complete(self.start())
        self.assertIn(response.json()['error']['code'], ('ycloud_connection_active', 'waba_shared_with_other_client'))
        self.assertFalse(AgentChannel.objects.filter(business=self.business).exists())

    def test_assisted_link_on_a_ycloud_number_fails(self):
        from apps.leads.services import whatsapp_link as wl
        from .test_meta_graph_10b1 import TOKEN as META_TOKEN, FakeSession
        from .test_whatsapp_embedded_signup_14 import es_routes

        self._ycloud_on(waba='770000000098', phone=ES_PHONE)
        with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
            wl.link_whatsapp_channel(business=self.business, waba_id=ES_WABA, phone_number_id=ES_PHONE,
                                     token=META_TOKEN, actor=_superadmin(), reason='Alta asistida',
                                     source=wl.SOURCE_ASSISTED, session=FakeSession(es_routes()))
        self.assertIn(ctx.exception.code, ('ycloud_connection_active', 'phone_number_unavailable',
                                           'phone_number_in_use'))


# ── Eventos de cuenta y número ───────────────────────────────────────────────

@override_settings(**ENABLED)
class AccountEventsTests(_Base):
    def setUp(self):
        super().setUp()
        self.result = self.link()
        self.conn = self.result.connection

    def event(self, kind, **overrides):
        data = {
            'event_id': f'evt_{_sfx()}{_sfx()}', 'endpoint_ref': self.conn.endpoint_ref, 'kind': kind,
            'waba_id': YC_WABA, 'occurred_at': timezone.now().isoformat(),
        }
        data.update(overrides)
        return data

    def send(self, *events, instance=None):
        return yc.receive_ycloud_account_events(instance or self.instance,
                                                {'contract_version': 1, 'events': list(events)})

    def current(self):
        return YCloudConnection.objects.select_related('channel').get(pk=self.conn.pk)

    def test_waba_restriction_applies_pauses_and_invalidates_approval(self):
        yc.approve_autoreply(connection_id=self.conn.pk, actor=self.actor, reason='Aprobado')
        ReceptionistConfig.objects.filter(pk=self.config.pk).update(automatic_attention_enabled=True)
        first = self.event('waba_restricted', detail_code='RESTRICTED_BIZ_INITIATED_MESSAGING')
        self.assertEqual(self.send(first)['results'], {'applied': 1})
        conn = self.current()
        self.assertEqual((conn.status, conn.restriction_scope, conn.restriction_code),
                         ('restricted', 'waba', 'waba_restricted'))
        self.assertIsNone(conn.autoreply_approved_at)
        self.assertTrue(conn.channel.is_active)  # restringir no desconecta
        self.assertFalse(ReceptionistConfig.objects.get(pk=self.config.pk).automatic_attention_enabled)
        self.assertEqual(self.send(first)['results'], {'duplicate': 1})
        self.assertEqual(self.send(self.event('waba_disabled'))['results'], {'recorded': 1})

    def test_recovery_is_recorded_never_applied(self):
        self.send(self.event('waba_restricted'))
        for kind in ('waba_reinstated', 'waba_review_approved'):
            self.assertEqual(self.send(self.event(kind))['results'], {'recorded': 1})
        self.assertEqual(self.current().status, 'restricted')
        self.assertEqual(
            set(YCloudConnectionEvent.objects.filter(kind='waba_reinstated').values_list('effect', flat=True)),
            {'recovery_not_applied'},
        )

    def test_late_event_before_manual_clear_is_stale(self):
        before = timezone.now()
        self.send(self.event('waba_restricted', occurred_at=before.isoformat()))
        yc.clear_restriction(connection_id=self.conn.pk, actor=self.actor, reason='Revisado')
        late = self.event('waba_violation', occurred_at=before.isoformat())
        self.assertEqual(self.send(late)['results'], {'stale': 1})
        self.assertEqual(self.current().status, 'active')

    def test_phone_event_for_another_number_is_a_mismatch(self):
        other = self.event('phone_deleted', phone_number_id='880000009999')
        self.assertEqual(self.send(other)['results'], {'mismatch': 1})
        self.assertEqual(self.current().status, 'active')
        by_display = self.event('phone_restricted', display_phone_e164='+543764000001')
        self.assertEqual(self.send(by_display)['results'], {'applied': 1})
        self.assertEqual(self.current().restriction_scope, 'phone')

    def test_phone_deletion_revokes_this_connection_only(self):
        meta = self.meta_channel(pnid='5550000400', waba='1999999999', display='+5491100000400')
        self.assertEqual(self.send(self.event('phone_deleted', phone_number_id=YC_PNID))['results'], {'applied': 1})
        conn = self.current()
        self.assertEqual((conn.status, conn.revoked_code, conn.channel.is_active), ('revoked', 'phone_deleted', False))
        self.assertTrue(AgentChannel.objects.get(pk=meta.pk).is_active)
        self.assertEqual(self.send(self.event('waba_restricted'))['results'], {'stale': 1})

    def test_waba_deleted_and_access_removed_revoke(self):
        self.assertEqual(self.send(self.event('access_removed', detail_code='ACCOUNT_DISCONNECTED'))['results'],
                         {'applied': 1})
        self.assertEqual(self.current().status, 'revoked')

    def test_waba_mismatch_previous_connection_and_foreign_instance(self):
        self.assertEqual(self.send(self.event('waba_deleted', waba_id='770000009999'))['results'], {'mismatch': 1})
        old = self.event('waba_restricted', occurred_at=(self.conn.created_at - dt.timedelta(minutes=5)).isoformat())
        self.assertEqual(self.send(old)['results'], {'stale': 1})
        future = self.event('waba_restricted', occurred_at=(timezone.now() + dt.timedelta(hours=1)).isoformat())
        self.assertEqual(self.send(future)['results'], {'stale': 1})
        foreign = make_instance(f'yc-foreign-{_sfx()}')
        self.assertEqual(self.send(self.event('waba_deleted'), instance=foreign)['results'],
                         {'unknown_connection': 1})
        self.assertEqual(self.send(self.event('waba_deleted', endpoint_ref='0' * 64))['results'],
                         {'unknown_connection': 1})
        self.assertEqual(self.current().status, 'active')

    def test_unknown_and_quality_are_recorded(self):
        self.assertEqual(self.send(self.event('unknown', detail_code='SOMETHING_NEW'),
                                   self.event('phone_quality_changed', phone_number_id=YC_PNID,
                                              detail_code='YELLOW'))['results'], {'recorded': 2})
        self.assertEqual(self.current().status, 'active')

    def test_invalid_payloads(self):
        from apps.leads.errors import AgentApiError

        bad = [
            None, {'contract_version': 2, 'events': [self.event('unknown')]},
            {'contract_version': 1, 'events': []}, {'contract_version': 1, 'events': [self.event('nope')]},
            {'contract_version': 1, 'events': [self.event('unknown', occurred_at='2026-12-22T10:00:00')]},
            {'contract_version': 1, 'events': [self.event('phone_deleted')]},
            {'contract_version': 1, 'events': [{**self.event('unknown'), 'raw': {'x': 1}}]},
            {'contract_version': 1, 'events': [self.event('unknown')] * 51},
            {'contract_version': 1, 'events': [self.event('unknown')], 'extra': 1},
        ]
        for payload in bad:
            with self.assertRaises(AgentApiError):
                yc.receive_ycloud_account_events(self.instance, payload)
        self.assertFalse(YCloudConnectionEvent.objects.exists())

    def test_http_endpoint(self):
        response = self.signed_post(EVENTS_PATH, {'contract_version': 1, 'events': [self.event('waba_restricted')]})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {'ok': True, 'contract_version': 1, 'results': {'applied': 1}})
        unsigned = self.api.post(EVENTS_PATH, data='{}', content_type='application/json')
        self.assertEqual(unsigned.status_code, 401)


# ── Mensajes humanos y receiver ──────────────────────────────────────────────

@override_settings(**ENABLED)
class HumanMessagesAndReceiverTests(_Base):
    def setUp(self):
        super().setUp()
        self.result = self.link()
        self.lead = Lead.objects.create(business=self.business)
        make_state(self.lead, self.result.channel)

    def test_message_bound_to_the_connection_generation(self):
        message = hm.enqueue_staff_message(self.lead, 'Hola, te escribe la clínica.', user=self.actor)
        self.assertEqual(message.connection_ref, yc.connection_ref(self.result.channel))
        self.assertIsNone(hm._stale_connection(message, timezone.now()))
        yc.rotate_ycloud_credentials(connection_id=self.result.connection.pk, actor=self.actor, reason='Rotación',
                                     api_key=API_KEY_2)
        message.refresh_from_db()
        self.assertEqual(hm._stale_connection(message, timezone.now()), hm.CONNECTION_CHANGED_CODE)

    def test_revocation_cancels_pending_and_blocks_new_messages(self):
        message = hm.enqueue_staff_message(self.lead, 'Hola.', user=self.actor)
        yc.revoke_ycloud_connection(connection_id=self.result.connection.pk, actor=self.actor, reason='Baja')
        message.refresh_from_db()
        self.assertEqual((message.status, message.last_error),
                         (LeadStaffMessage.Status.FAILED, hm.CONNECTION_CLOSED_CODE))
        with self.assertRaises(hm.TakeoverUnavailable):
            hm.enqueue_staff_message(self.lead, 'Otro.', user=self.actor)

    def test_receiver_accepts_lead_sync_on_a_ycloud_channel(self):
        payload = make_payload(agent_instance_id=self.instance.external_id, business_id=self.business.pk,
                               phone_number_id=YC_PNID)
        response = signed_put(self.api, payload, key_id=self.credential.key_id)
        self.assertIn(response.status_code, (200, 201), response.content)


class PrivacyTests(TestCase):
    def test_ycloud_is_listed_as_not_covered(self):
        self.assertIn('ycloud', NOT_COVERED)


# ── Comando de administración ────────────────────────────────────────────────

@override_settings(**ENABLED)
class CommandTests(_Base):
    def run_command(self, *args, env=None, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env or {}, clear=False), \
                mock.patch('sys.stdin', io.StringIO(stdin or '')):
            call_command('ycloud_connection', *args, stdout=out, stderr=err)
        return out.getvalue() + err.getvalue()

    def test_preflight_link_status_revoke_without_printing_secrets(self):
        self.actor.email = f'sa-{_sfx()}@x.test'
        self.actor.save(update_fields=['email'])
        output = self.run_command('--preflight')
        self.assertTrue(json.loads(output)['migration']['compatible'])
        output = self.run_command(
            '--link', '--actor-email', self.actor.email, '--business-id', str(self.business.pk),
            '--agent-instance', self.instance.external_id, '--phone-number-id', YC_PNID, '--waba-id', YC_WABA,
            '--display-phone', YC_DISPLAY, '--webhook-endpoint-id', ENDPOINT_ID, '--data-authorization-ref',
            AUTH_REF, '--confirm-data-processing-reviewed', '--reason', 'Alta por comando', '--secrets-stdin',
            stdin=f'{API_KEY}\n{WH_SECRET}\n',
        )
        conn = YCloudConnection.objects.get()
        self.assertIn(str(conn.pk), output)
        output += self.run_command('--status', '--business-id', str(self.business.pk))
        output += self.run_command('--revoke', '--actor-email', self.actor.email, '--connection-id', str(conn.pk),
                                   '--reason', 'Baja')
        self.assertNoSecretsIn(output)
        self.assertEqual(YCloudConnection.objects.get().status, 'revoked')

    def test_link_without_review_confirmation_fails(self):
        with self.assertRaises(CommandError) as ctx:
            self.run_command(
                '--link', '--actor-email', self.actor.email or 'x@x.test', '--business-id', str(self.business.pk),
                '--agent-instance', self.instance.external_id, '--phone-number-id', YC_PNID, '--waba-id', YC_WABA,
                '--display-phone', YC_DISPLAY, '--webhook-endpoint-id', ENDPOINT_ID, '--data-authorization-ref',
                AUTH_REF, '--reason', 'x', env={'YCLOUD_API_KEY': API_KEY, 'YCLOUD_WEBHOOK_SECRET': WH_SECRET},
            )
        self.assertNoSecretsIn(str(ctx.exception))


# ── PostgreSQL: triggers, unicidad y concurrencia ────────────────────────────

class _TxBase(_World, TransactionTestCase):
    available_apps = list(__import__('django.conf', fromlist=['settings']).settings.INSTALLED_APPS)

    def setUp(self):
        self.make_world()

    def assertDbRefuses(self, reason, fn):
        with self.assertRaises((IntegrityError, DatabaseError)) as ctx:
            with transaction.atomic():
                fn()
        if reason:
            self.assertIn(reason, str(ctx.exception))
        return ctx.exception

    def raw(self, sql, params=()):
        with connection.cursor() as cursor:
            cursor.execute(sql, params)


@override_settings(**ENABLED)
class DatabaseGuardTests(_TxBase):
    def setUp(self):
        super().setUp()
        self.result = self.link()
        self.conn, self.channel = self.result.connection, self.result.channel

    def test_ycloud_channel_without_connection(self):
        def create():
            AgentChannel.objects.bulk_create([AgentChannel(
                agent_instance=self.instance, business=self.other_business(), provider='ycloud',
                phone_number_id='880000000500', waba_id='770000000500', display_phone_e164='+5493764000500',
            )])
        self.assertDbRefuses('ycloud_channel_without_connection', create)

    def test_meta_channel_on_ycloud_waba_or_number_via_bulk_and_sql(self):
        other = self.other_business()
        self.assertDbRefuses('ycloud_connection_active', lambda: AgentChannel.objects.bulk_create([AgentChannel(
            agent_instance=self.instance, business=other, phone_number_id='5550000501', waba_id=YC_WABA,
        )]))
        self.assertDbRefuses(None, lambda: AgentChannel.objects.bulk_create([AgentChannel(
            agent_instance=self.instance, business=other, phone_number_id=YC_PNID,
        )]))
        meta = self.meta_channel(business=other, pnid='5550000502', display='+5491100000502')
        self.assertDbRefuses('ycloud_connection_active', lambda: self.raw(
            'UPDATE leads_agentchannel SET waba_id = %s WHERE id = %s', [YC_WABA, meta.pk]))

    def test_same_visible_number_54_549_unique_among_active(self):
        other = self.other_business()
        self.assertDbRefuses(None, lambda: AgentChannel.objects.bulk_create([AgentChannel(
            agent_instance=self.instance, business=other, phone_number_id='5550000503',
            display_phone_e164='+543764000001',
        )]))

    def test_provider_and_identity_are_immutable(self):
        self.assertDbRefuses('agent_channel_provider_immutable', lambda: self.raw(
            "UPDATE leads_agentchannel SET provider = 'whatsapp_cloud' WHERE id = %s", [self.channel.pk]))
        self.assertDbRefuses('ycloud_channel_identity_immutable', lambda: self.raw(
            "UPDATE leads_agentchannel SET phone_number_id = '880000000777' WHERE id = %s", [self.channel.pk]))
        self.assertDbRefuses('ycloud_channel_identity_immutable', lambda: AgentChannel.objects.filter(
            pk=self.channel.pk).update(business=self.other_business()))
        meta = self.meta_channel(pnid='5550000504', display='+5491100000504')
        self.assertDbRefuses('agent_channel_provider_immutable', lambda: AgentChannel.objects.filter(
            pk=meta.pk).update(provider='ycloud'))

    def test_connection_guards(self):
        other = self.other_business()
        self.assertDbRefuses('ycloud_connection_identity_immutable', lambda: YCloudConnection.objects.filter(
            pk=self.conn.pk).update(business=other))
        self.assertDbRefuses('ycloud_rotation_requires_new_generation', lambda: YCloudConnection.objects.filter(
            pk=self.conn.pk).update(encrypted_api_key='gAAAAA' + 'x' * 40))
        # Aprobación de una generación que no es la actual.
        self.assertDbRefuses(None, lambda: YCloudConnection.objects.filter(pk=self.conn.pk).update(
            autoreply_approved_at=timezone.now(), autoreply_approved_generation=2))
        self.assertDbRefuses('ycloud_generation_decrease', lambda: self.raw(
            'UPDATE leads_ycloudconnection SET credential_generation = 0 WHERE id = %s', [self.conn.pk]))

    def test_revocation_is_terminal_and_channel_cannot_be_reactivated(self):
        yc.revoke_ycloud_connection(connection_id=self.conn.pk, actor=self.actor, reason='Baja')
        self.assertDbRefuses('ycloud_connection_revoked_terminal', lambda: YCloudConnection.objects.filter(
            pk=self.conn.pk).update(status='active', revoked_at=None, revoked_code='', revoked_by=None))
        self.assertDbRefuses('ycloud_channel_reactivation_forbidden', lambda: AgentChannel.objects.filter(
            pk=self.channel.pk).update(is_active=True, deactivated_at=None))

    def test_revoked_connection_with_active_channel_is_refused(self):
        def revoke_only_connection():
            self.raw("UPDATE leads_ycloudconnection SET status = 'revoked', revoked_at = now(), "
                     "revoked_code = 'x_test', autoreply_approved_at = NULL WHERE id = %s", [self.conn.pk])
        self.assertDbRefuses('ycloud_revoked_connection_channel_active', revoke_only_connection)

    def test_connection_insert_must_match_its_channel(self):
        meta = self.meta_channel(pnid='5550000505', display='+5491100000505')

        def insert():
            bad = YCloudConnection(channel=meta, business=self.business, agent_instance=self.instance,
                                   endpoint_ref='1' * 64, webhook_endpoint_id='wh_ep_bad',
                                   data_processing_authorization_ref=AUTH_REF,
                                   data_processing_reviewed_at=timezone.now())
            bad.set_api_key(API_KEY)
            bad.set_webhook_secret(WH_SECRET)
            bad.save()
        self.assertDbRefuses('ycloud_connection_channel_mismatch', insert)

    def test_reserving_signup_on_a_ycloud_waba(self):
        # Mismo comercio (0022 lo admitiría): la exclusividad YCloud lo niega.
        self.assertDbRefuses('ycloud_connection_active', lambda: WhatsAppEmbeddedSignup.objects.create(
            business=self.business, attempt_token_digest='z' * 64, status='registered',
            verified_waba_id=YC_WABA, verified_phone_number_id='5550000506', expires_at=timezone.now(),
        ))

    def test_meta_shared_platform_waba_still_works_at_db_level(self):
        other = self.other_business()
        with transaction.atomic():
            AgentChannel.objects.bulk_create([
                AgentChannel(agent_instance=self.instance, business=self.business, phone_number_id='5550000507',
                             waba_id='1999999999'),
                AgentChannel(agent_instance=self.instance, business=other, phone_number_id='5550000508',
                             waba_id='1999999999'),
            ])
        self.assertEqual(AgentChannel.objects.filter(waba_id='1999999999', is_active=True).count(), 2)


def _parallel(*fns):
    barrier = threading.Barrier(len(fns), timeout=30)
    results = [None] * len(fns)

    def run(i, fn):
        try:
            barrier.wait()
            results[i] = ('ok', fn())
        except Exception as exc:  # noqa: BLE001
            results[i] = ('error', getattr(exc, 'code', None) or exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(fns)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    return results


@override_settings(**ENABLED)
class ConcurrencyTests(_TxBase):
    def test_two_businesses_link_the_same_number(self):
        other = self.other_business()
        results = _parallel(
            lambda: self.link().connection.pk,
            lambda: self.link(business=other, webhook_endpoint_id='wh_ep_test_0009').connection.pk,
        )
        self.assertEqual(sorted(r[0] for r in results), ['error', 'ok'], results)
        self.assertEqual(AgentChannel.objects.filter(provider='ycloud', is_active=True).count(), 1)
        self.assertEqual(YCloudConnection.objects.count(), 1)

    def test_same_business_double_submit(self):
        results = _parallel(
            lambda: self.link().connection.pk,
            lambda: self.link(phone_number_id=YC_PNID_2, waba_id=YC_WABA_2, display_phone_e164=YC_DISPLAY_2,
                              webhook_endpoint_id='wh_ep_test_0008').connection.pk,
        )
        self.assertEqual(sorted(r[0] for r in results), ['error', 'ok'], results)
        self.assertEqual(YCloudConnection.objects.count(), 1)

    def test_ycloud_link_vs_meta_channel_on_the_same_waba(self):
        other = self.other_business()

        def meta():
            with transaction.atomic():
                AgentChannel.objects.bulk_create([AgentChannel(
                    agent_instance=self.instance, business=other, phone_number_id='5550000600', waba_id=YC_WABA,
                    display_phone_e164='+5491100000600',
                )])
            return 'meta'

        results = _parallel(lambda: self.link().connection.pk, meta)
        active = AgentChannel.objects.filter(waba_id=YC_WABA, is_active=True)
        providers = set(active.values_list('provider', flat=True))
        self.assertEqual(len(providers), 1, results)
        if providers == {'ycloud'}:
            self.assertEqual(active.count(), 1)

    def test_concurrent_reactivation_of_two_channels_with_the_same_pnid(self):
        a = self.meta_channel(pnid='5550000700', display='+5491100000700', is_active=False,
                              deactivated_at=timezone.now())
        b = self.meta_channel(business=self.other_business(), pnid='5550000700', display='+5491100000701',
                              is_active=False, deactivated_at=timezone.now())

        def reactivate(pk):
            def go():
                with transaction.atomic():
                    AgentChannel.objects.filter(pk=pk).update(is_active=True, deactivated_at=None)
                return pk
            return go

        results = _parallel(reactivate(a.pk), reactivate(b.pk))
        self.assertEqual(sorted(r[0] for r in results), ['error', 'ok'], results)
        self.assertEqual(AgentChannel.objects.filter(phone_number_id='5550000700', is_active=True).count(), 1)


# ── Migración 0024: preflight, aplicación y rollback ─────────────────────────

PREVIOUS = [('leads', '0023_pr4_2_privacy_requests')]


@override_settings(**ENABLED)
class MigrationTests(_TxBase):
    def _migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(target or executor.loader.graph.leaf_nodes())

    def _objects(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM pg_trigger WHERE tgname LIKE 'leads_%%ycloud%%'")
            triggers = cursor.fetchone()[0]
            cursor.execute("SELECT count(*) FROM information_schema.columns WHERE table_name = 'leads_agentchannel' "
                           "AND column_name = 'display_phone_e164'")
            column = cursor.fetchone()[0]
            cursor.execute("SELECT to_regclass('leads_ycloudconnection') IS NOT NULL")
            table = cursor.fetchone()[0]
        return triggers, column, table

    def _insert_legacy_channel(self, pnid, business, provider='whatsapp_cloud'):
        """Alta con el esquema de 0023 (sin la columna nueva): SQL directo."""
        self.raw(
            'INSERT INTO leads_agentchannel (id, provider, phone_number_id, waba_id, is_active, created_at, '
            'business_id, agent_instance_id) VALUES (gen_random_uuid(), %s, %s, %s, true, now(), %s, %s)',
            [provider, pnid, '', business.pk, self.instance.pk],
        )

    def test_preflight_on_a_compatible_database(self):
        report = migration_preflight()
        self.assertTrue(report['compatible'])
        self.assertTrue(report['display_phone_column_present'])
        self.assertEqual(report['blocking'], {'duplicate_active_pnid': [], 'unknown_provider': [],
                                              'duplicate_active_display_phone': []})

    def test_apply_and_reverse_without_ycloud_data(self):
        self.meta_channel(pnid='5550000800')  # canal histórico sin número visible: compatible
        self.assertEqual(self._objects()[1:], (1, True))
        try:
            self._migrate(PREVIOUS)
            self.assertEqual(self._objects(), (0, 0, False))
            report = migration_preflight()
            self.assertEqual((report['compatible'], report['display_phone_column_present']), (True, False))
        finally:
            self._migrate(None)
        triggers, column, table = self._objects()
        self.assertGreaterEqual(triggers, 4)
        self.assertEqual((column, table), (1, True))
        self.assertTrue(AgentChannel.objects.filter(phone_number_id='5550000800').exists())

    def test_rollback_refused_when_it_would_delete_ycloud_data(self):
        conn = self.link().connection
        with self.assertRaises(Exception) as ctx:
            self._migrate(PREVIOUS)
        self.assertIn('la reversión eliminaría datos YCloud', str(ctx.exception))
        self.assertTrue(YCloudConnection.objects.filter(pk=conn.pk).exists())
        self.assertGreaterEqual(self._objects()[0], 4)
        self.assertNoSecretsIn(str(ctx.exception))

    def test_rollback_refused_with_backfilled_display_phones(self):
        self.meta_channel(pnid='5550000801', display='+5491100000801')
        with self.assertRaises(Exception) as ctx:
            self._migrate(PREVIOUS)
        self.assertIn('display_phones=1', str(ctx.exception))
        self.assertEqual(self._objects()[1:], (1, True))

    def test_incompatible_duplicate_pnid_aborts_without_touching_data(self):
        other = self.other_business()
        try:
            self._migrate(PREVIOUS)
            # Estado imposible con 0023 intacta: se simula retirando su índice.
            self.raw('DROP INDEX agent_channel_active_phone_number_unique')
            self._insert_legacy_channel('5550000900', self.business)
            self._insert_legacy_channel('5550000900', other)
            report = migration_preflight()
            self.assertFalse(report['compatible'])
            self.assertEqual(len(report['blocking']['duplicate_active_pnid']), 1)
            with self.assertRaises(DatabaseError) as ctx:
                self._migrate(None)
            self.assertIn('ycloud_preflight', str(ctx.exception))
            self.assertEqual(self._objects(), (0, 0, False))
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM leads_agentchannel WHERE phone_number_id = '5550000900' "
                               'AND is_active')
                self.assertEqual(cursor.fetchone()[0], 2)  # nada se tocó
            # Resuelto a mano (decisión humana), aplica.
            self.raw("UPDATE leads_agentchannel SET is_active = false, deactivated_at = now() "
                     "WHERE phone_number_id = '5550000900' AND business_id = %s", [other.pk])
            self.raw('CREATE UNIQUE INDEX agent_channel_active_phone_number_unique ON leads_agentchannel '
                     '(provider, phone_number_id) WHERE is_active')
        finally:
            self._migrate(None)
        self.assertTrue(migration_preflight()['compatible'])

    def test_incompatible_unknown_provider_aborts(self):
        try:
            self._migrate(PREVIOUS)
            self.raw('ALTER TABLE leads_agentchannel DROP CONSTRAINT agent_channel_provider_valid')
            self._insert_legacy_channel('5550000901', self.business, provider='legacy_x')
            self.assertEqual(len(migration_preflight()['blocking']['unknown_provider']), 1)
            with self.assertRaises(DatabaseError) as ctx:
                self._migrate(None)
            self.assertIn('proveedor desconocido', str(ctx.exception))
            self.raw("DELETE FROM leads_agentchannel WHERE provider = 'legacy_x'")
            self.raw("ALTER TABLE leads_agentchannel ADD CONSTRAINT agent_channel_provider_valid "
                     "CHECK (provider IN ('whatsapp_cloud'))")
        finally:
            self._migrate(None)
        self.assertTrue(migration_preflight()['compatible'])
