"""PROD-14 PR 3 — Desconexión, desautorización y eliminación de datos de WhatsApp.

Todo con Graph simulado (ninguna llamada real a Meta) y PostgreSQL descartable.
Cubre: desconexión por owner/admin, permisos, aislamiento multitenant,
confirmación, idempotencia, fallos de Meta y recuperación, concurrencia, WABA
compartida, vía asistida intacta, bloqueo de la credencial del agente,
reconexión, `account_update`, `signed_request` válidos e inválidos y ausencia
de secretos en respuestas y auditoría.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import threading
import uuid
from unittest import mock

from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import AccessAuditLog
from apps.leads.models import (
    AgentChannel, MetaDataDeletionRequest, ReceptionistConfig, WhatsAppAuthorization, WhatsAppDisconnection,
    WhatsAppEmbeddedSignup,
)
from apps.leads.services import meta_callbacks as mc
from apps.leads.services import meta_graph as mg
from apps.leads.services import whatsapp_account_events as wae
from apps.leads.services import whatsapp_authorizations as wa
from apps.leads.services import whatsapp_disconnection as wd
from apps.leads.services import whatsapp_embedded_signup as es

from .agent_client import sign_headers
from .factories import make_business, make_channel, make_credential, make_instance
from .test_meta_graph_10b1 import APP_ID, APP_SECRET, TOKEN, WABA, FakeResponse, FakeSession, meta_error
from .test_whatsapp_authorizations_04b import TOKEN_2, staff
from apps.billing.tests.test_reception_service_02b import _business, _reception, _superadmin

from .factories import enable_reception_attention
from .test_whatsapp_embedded_signup_14 import BASE, CODE_2, ES_SETTINGS, PHONE, PHONE_2, _World, member


def error_code(response) -> str:
    body = response.json()
    return (body.get('error') or {}).get('code') or body.get('code')


def other_business():
    business = _business()
    _reception(business)
    return business

ASID = '10203040506070'


def disconnect_path(channel_id) -> str:
    return f'{BASE}channels/{channel_id}/disconnect/'


def unsubscribed(success=True):
    return FakeResponse(200, {'success': success})


class _Linked(_World):
    """Comercio con un número vinculado por Embedded Signup real (flujo simulado)."""

    def link(self):
        attempt = self.start()
        response = self.complete(attempt)
        self.assertEqual(response.status_code, 201, response.content)
        self.channel = AgentChannel.objects.get(phone_number_id=PHONE, is_active=True)
        self.authorization = self.channel.whatsapp_authorization
        return self.channel

    def meta(self, *responses):
        """Sesión de Graph para la limpieza remota: solo `subscribed_apps`."""
        self.session = FakeSession({f'{WABA}/subscribed_apps': list(responses)})
        return self.session

    def disconnect(self, client=None, channel=None, body=None):
        channel = channel or self.channel
        return (client or self.client).post(
            disconnect_path(channel.pk), {'confirm': True} if body is None else body, format='json',
        )

    def deletes(self):
        return [c for c in self.session.calls if c['method'] == 'DELETE']


@override_settings(**ES_SETTINGS)
class DisconnectTests(_Linked, TestCase):
    def setUp(self):
        self.make_world()
        self.link()

    def test_owner_disconnects_locally_and_unsubscribes_webhook(self):
        self.meta(unsubscribed())
        response = self.disconnect()
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual((body['status'], body['webhook'], body['error']), ('completed', 'unsubscribed', None))
        self.assertEqual(body['display_phone_number'], '+54 9 11 5555-0000')
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.channel.refresh_from_db()
        self.authorization.refresh_from_db()
        self.assertFalse(self.channel.is_active)
        self.assertIsNotNone(self.channel.deactivated_at)
        self.assertEqual(self.authorization.status, WhatsAppAuthorization.Status.REVOKED)
        # El token cifrado se descartó: Mi Rubro no conserva una credencial que ya no usa.
        self.assertEqual(self.authorization.get_token(), wd.TOKEN_TOMBSTONE)
        [call] = self.deletes()
        self.assertTrue(call['url'].endswith(f'/{WABA}/subscribed_apps'))
        self.assertEqual(call['headers']['Authorization'], f'Bearer {TOKEN}')
        actions = set(AccessAuditLog.objects.values_list('action', flat=True))
        self.assertTrue({'WHATSAPP_CHANNEL_DISCONNECTED', 'WHATSAPP_DISCONNECTION_COMPLETED',
                         'WHATSAPP_AUTHORIZATION_REVOKED'} <= actions)
        audit = AccessAuditLog.objects.get(action='WHATSAPP_CHANNEL_DISCONNECTED')
        self.assertEqual(audit.actor, self.user)
        self.assertEqual(audit.business, self.business)
        self.assertEqual(audit.details['meta_token_revocation'], 'not_available')
        self.assertFalse(audit.details['phone_deregistered'])
        self.assertNoSecrets(response.content, list(AccessAuditLog.objects.values_list('details', flat=True)),
                             list(WhatsAppDisconnection.objects.values()))

    def test_disconnection_blocks_the_agent_credential(self):
        self.meta(unsubscribed())
        wa.resolve_channel_access_token(self.channel.pk)  # antes: entrega
        self.disconnect()
        with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
            wa.resolve_channel_access_token(self.channel.pk)
        self.assertEqual(ctx.exception.code, 'channel_not_active')

    def test_agent_is_blocked_even_while_remote_cleanup_is_pending(self):
        self.meta(meta_error(500, 2, transient=True))
        response = self.disconnect()
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(response.json()['status'], 'action_required')
        self.assertEqual(response.json()['error'], {'code': mg.UNAVAILABLE, 'retryable': True})
        with self.assertRaises(wa.WhatsAppAuthorizationError):
            wa.resolve_channel_access_token(self.channel.pk)
        # Mientras la limpieza está pendiente, el token se conserva cifrado (hace falta para desuscribir).
        self.authorization.refresh_from_db()
        self.assertEqual(self.authorization.get_token(), TOKEN)

    def test_admin_can_disconnect_other_roles_cannot(self):
        for role in ('manager', 'staff', 'cashier'):
            client, _ = member(self.business, role)
            self.assertEqual(self.disconnect(client).status_code, 403, role)
        self.assertTrue(AgentChannel.objects.get(pk=self.channel.pk).is_active)
        admin, _ = member(self.business, 'admin')
        self.meta(unsubscribed())
        self.assertEqual(self.disconnect(admin).status_code, 200)

    def test_requires_explicit_confirmation(self):
        for body in ({}, {'confirm': False}, {'confirm': 'true'}, {'confirm': 1}):
            response = self.disconnect(body=body)
            self.assertEqual(response.status_code, 400, body)
            self.assertEqual(response.json()['code'], 'confirmation_required')
        response = self.disconnect(body={'confirm': True, 'extra': 1})
        self.assertEqual((response.status_code, response.json()['field']), (400, 'extra'))
        self.assertTrue(AgentChannel.objects.get(pk=self.channel.pk).is_active)
        self.assertFalse(WhatsAppDisconnection.objects.exists())

    def test_another_business_cannot_disconnect_or_see_the_channel(self):
        other = other_business()
        client, _ = member(other, 'owner')
        response = self.disconnect(client)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()['code'], 'channel_not_found')
        # Header de otro negocio con la sesión del dueño: rechazado sin fallback.
        self.client.credentials(HTTP_X_BUSINESS_ID=str(other.pk))
        self.assertIn(self.disconnect().status_code, (403, 404))
        self.assertTrue(AgentChannel.objects.get(pk=self.channel.pk).is_active)

    def test_repeat_is_idempotent(self):
        self.meta(unsubscribed())
        first = self.disconnect().json()
        second = self.disconnect()
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()['disconnection_id'], first['disconnection_id'])
        self.assertEqual(len(self.deletes()), 1)
        self.assertEqual(AccessAuditLog.objects.filter(action='WHATSAPP_CHANNEL_DISCONNECTED').count(), 1)
        self.assertEqual(AccessAuditLog.objects.filter(action='WHATSAPP_AUTHORIZATION_REVOKED').count(), 1)

    def test_transient_failure_is_retried_by_repeat_and_by_the_sweep(self):
        self.meta(meta_error(500, 2, transient=True), meta_error(429, 4), unsubscribed())
        self.assertEqual(self.disconnect().status_code, 202)
        disconnection = WhatsAppDisconnection.objects.get()
        self.assertEqual((disconnection.attempts, disconnection.webhook), (1, 'pending'))
        self.assertIsNotNone(disconnection.next_retry_at)
        # Antes de tiempo el barrido no hace nada.
        self.assertEqual(wd.retry_pending_disconnections()['retried'], 0)
        # Repetir desde el panel reintenta ya.
        retry = self.disconnect()
        self.assertEqual((retry.status_code, retry.json()['error']['code']), (202, mg.RATE_LIMITED))
        later = timezone.now() + dt.timedelta(hours=7)
        self.assertEqual(wd.retry_pending_disconnections(later), {'retried': 1, 'completed': 1, 'expired': 0})
        disconnection.refresh_from_db()
        self.assertEqual((disconnection.status, disconnection.webhook), ('completed', 'unsubscribed'))
        self.assertEqual(len(self.deletes()), 3)

    def test_unconfirmed_unsubscribe_is_not_success(self):
        self.meta(unsubscribed(False))
        response = self.disconnect()
        self.assertEqual((response.status_code, response.json()['error']['code']),
                         (202, 'webhook_unsubscribe_unconfirmed'))

    def test_access_already_removed_in_meta_completes_without_webhook(self):
        self.meta(meta_error(401, 190))
        response = self.disconnect()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['webhook'], 'access_lost')

    def test_automatic_retries_stop_and_leave_it_to_the_team(self):
        self.meta(meta_error(500, 2, transient=True))
        self.disconnect()
        disconnection = WhatsAppDisconnection.objects.get()
        for _ in range(wd.MAX_AUTOMATIC_ATTEMPTS - 1):
            wd.retry_pending_disconnections(timezone.now() + dt.timedelta(days=1))
        # Agotados los automáticos, el barrido ya no lo toma.
        # (dentro del tope de conservación del token: PR 3.1 lo cierra al vencer)
        self.assertEqual(wd.retry_pending_disconnections(timezone.now() + dt.timedelta(days=6))['retried'], 0)
        disconnection.refresh_from_db()
        self.assertEqual(disconnection.status, 'action_required')
        self.assertIsNone(disconnection.next_retry_at)
        self.assertEqual(disconnection.attempts, wd.MAX_AUTOMATIC_ATTEMPTS)

    def test_pauses_attention_when_it_was_the_only_operable_number(self):
        enable_reception_attention(self.business)
        ReceptionistConfig.objects.filter(business=self.business).update(automatic_attention_enabled=True)
        self.meta(unsubscribed())
        body = self.disconnect().json()
        self.assertTrue(body['attention_paused'])
        config = ReceptionistConfig.objects.get(business=self.business)
        self.assertFalse(config.automatic_attention_enabled)
        audit = AccessAuditLog.objects.filter(action='RECEPTIONIST_CONFIG_UPDATED').latest('id')
        self.assertEqual(audit.details['automatic_attention'], 'paused_by_whatsapp_disconnection')

    def test_keeps_webhook_when_another_active_channel_uses_the_waba(self):
        AgentChannel.objects.create(
            phone_number_id=PHONE_2, agent_instance=self.instance, business=self.business, waba_id=WABA,
        )
        enable_reception_attention(self.business)
        ReceptionistConfig.objects.filter(business=self.business).update(automatic_attention_enabled=True)
        self.meta(unsubscribed())
        body = self.disconnect().json()
        self.assertEqual((body['status'], body['webhook']), ('completed', 'kept_in_use'))
        # El otro canal no tiene credencial: no es operativo, así que se pausa.
        self.assertTrue(body['attention_paused'])
        self.assertEqual(self.deletes(), [])

    def test_closes_open_signups_on_the_channel(self):
        signup = WhatsAppEmbeddedSignup.objects.get(channel=self.channel)
        WhatsAppEmbeddedSignup.objects.filter(pk=signup.pk).update(
            status='linked', completed_at=None, resume_deadline=timezone.now() + dt.timedelta(hours=1),
        )
        self.meta(unsubscribed())
        self.disconnect()
        signup.refresh_from_db()
        self.assertEqual((signup.status, signup.failure_code), ('canceled', 'channel_disconnected'))

    def test_readiness_shows_disconnection_and_hides_the_channel(self):
        self.meta(meta_error(500, 2, transient=True))
        self.disconnect()
        body = self.client.get(BASE).json()
        self.assertEqual(body['connection']['channels'], [])
        self.assertEqual(body['disconnection']['status'], 'action_required')
        self.assertNoSecrets(json.dumps(body))
        self.assertNotIn(WABA, json.dumps(body))

    def test_reconnect_same_number_after_voluntary_disconnection(self):
        self.meta(unsubscribed())
        self.disconnect()
        self.use()
        attempt = self.start()
        response = self.complete(attempt, code=CODE_2)
        self.assertEqual(response.status_code, 201, response.content)
        new = AgentChannel.objects.get(phone_number_id=PHONE, is_active=True)
        self.assertNotEqual(new.pk, self.channel.pk)
        self.assertEqual(new.whatsapp_authorization.status, 'active')
        # La desconexión anterior ya no se muestra.
        self.assertIsNone(self.client.get(BASE).json()['disconnection'])

    def test_other_business_still_cannot_take_a_disconnected_number(self):
        self.meta(unsubscribed())
        self.disconnect()
        other = other_business()
        client, _ = member(other, 'owner')
        self.use()
        response = self.complete(self.start(client), client=client, code=CODE_2)
        self.assertIn(response.status_code, (409, 422), response.content)
        self.assertEqual(error_code(response), 'phone_number_unavailable')

    def test_team_deactivation_still_blocks_reconnection(self):
        # Una desactivación por el equipo (restricción) no es voluntaria: sigue bloqueando.
        from apps.leads.services import whatsapp_restrictions as wr

        wr.deactivate_whatsapp_channel(business=self.business, channel_id=self.channel.pk, actor=_superadmin(),
                                       reason='prueba')
        response = self.disconnect()
        self.assertEqual((response.status_code, response.json()['code']), (409, 'channel_not_active'))
        self.use()
        response = self.complete(self.start(), code=CODE_2)
        self.assertEqual(error_code(response), 'phone_number_unavailable')

    @override_settings(WHATSAPP_EMBEDDED_SIGNUP_ENABLED=False)
    def test_flag_off_hides_the_endpoint(self):
        self.assertEqual(self.disconnect().status_code, 404)


@override_settings(**ES_SETTINGS)
class AssistedChannelTests(_Linked, TestCase):
    """Vía asistida y WABA de plataforma compartida: el comercio no la desconecta."""

    def setUp(self):
        self.make_world()
        self.actor = staff()
        self.platform = wa.create_whatsapp_authorization(token=TOKEN_2, actor=self.actor, platform=True)
        self.other = make_business(f'otro-{uuid.uuid4().hex[:6]}')
        self.assisted = make_channel(self.instance, self.business, phone_number_id='5550001')
        self.foreign = make_channel(self.instance, self.other, phone_number_id='5550002')
        for channel in (self.assisted, self.foreign):
            wa.associate_channel(channel_id=channel.pk, authorization_id=self.platform.pk, waba_id=WABA_SHARED,
                                 actor=self.actor)

    def test_merchant_cannot_disconnect_an_assisted_channel(self):
        self.session = FakeSession({})
        response = self.disconnect(channel=self.assisted)
        self.assertEqual((response.status_code, response.json()['code']), (409, 'channel_managed_by_team'))
        self.platform.refresh_from_db()
        self.assertEqual(self.platform.status, 'active')
        self.assertTrue(AgentChannel.objects.get(pk=self.foreign.pk).is_active)
        self.assertEqual(self.session.calls, [])

    def test_account_update_never_touches_a_platform_authorization(self):
        result = wae.receive_account_updates(self.instance, {'contract_version': 1, 'events': [
            {'event': 'PARTNER_REMOVED', 'waba_id': WABA_SHARED, 'partner_app_id': None},
        ]})
        self.assertEqual(result['authorizations_invalidated'], 0)
        self.platform.refresh_from_db()
        self.assertEqual(self.platform.status, 'active')
        audit = AccessAuditLog.objects.filter(action='WHATSAPP_ACCOUNT_UPDATE_RECEIVED').first()
        self.assertEqual(audit.details['local_effect'], 'platform_authorization_untouched')


WABA_SHARED = '777000111222'


@override_settings(**ES_SETTINGS)
class AccountUpdateTests(_Linked, TestCase):
    def setUp(self):
        self.make_world()
        self.link()

    def send(self, *events, instance=None):
        return wae.receive_account_updates(instance or self.instance, {'contract_version': 1, 'events': list(events)})

    def test_partner_removed_invalidates_own_authorization_and_blocks_agent(self):
        result = self.send({'event': 'PARTNER_REMOVED', 'waba_id': WABA, 'partner_app_id': None})
        self.assertEqual(result['authorizations_invalidated'], 1)
        self.authorization.refresh_from_db()
        self.assertEqual(self.authorization.status, 'invalid')
        with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
            wa.resolve_channel_access_token(self.channel.pk)
        self.assertEqual(ctx.exception.code, 'whatsapp_authorization_invalid')
        channel = self.client.get(BASE).json()['connection']['channels'][0]
        self.assertEqual(channel['status'], 'authorization_revoked')
        # Repetido: sin cambios ni errores.
        self.assertEqual(self.send({'event': 'PARTNER_REMOVED', 'waba_id': WABA})['authorizations_invalidated'], 0)

    def test_app_uninstalled_only_for_our_app(self):
        self.assertEqual(self.send({'event': 'PARTNER_APP_UNINSTALLED', 'waba_id': WABA,
                                    'partner_app_id': '999'})['ignored'], 1)
        self.assertEqual(WhatsAppAuthorization.objects.get(pk=self.authorization.pk).status, 'active')
        self.assertEqual(self.send({'event': 'PARTNER_APP_UNINSTALLED', 'waba_id': WABA,
                                    'partner_app_id': APP_ID})['authorizations_invalidated'], 1)

    def test_non_revoking_events_are_ignored_and_nothing_reactivates(self):
        self.send({'event': 'ACCOUNT_DELETED', 'waba_id': WABA})
        result = self.send(*({'event': e, 'waba_id': WABA} for e in (
            'PARTNER_ADDED', 'PARTNER_APP_INSTALLED', 'ACCOUNT_RECONNECTED', 'ACCOUNT_VIOLATION')))
        self.assertEqual(result['ignored'], 4)
        self.assertEqual(WhatsAppAuthorization.objects.get(pk=self.authorization.pk).status, 'invalid')

    def test_other_agent_instance_cannot_touch_the_channel(self):
        other_instance = make_instance(f'otro-{uuid.uuid4().hex[:6]}')
        self.assertEqual(self.send({'event': 'PARTNER_REMOVED', 'waba_id': WABA},
                                   instance=other_instance)['authorizations_invalidated'], 0)
        self.assertEqual(WhatsAppAuthorization.objects.get(pk=self.authorization.pk).status, 'active')

    def test_rejects_malformed_payloads(self):
        from apps.leads import errors

        for payload in (None, [], {'contract_version': 2, 'events': []}, {'contract_version': 1, 'events': []},
                        {'contract_version': 1, 'events': [{'event': 'x', 'waba_id': WABA}]},
                        {'contract_version': 1, 'events': [{'event': 'PARTNER_REMOVED', 'waba_id': 'abc'}]},
                        {'contract_version': 1, 'events': [{'event': 'PARTNER_REMOVED', 'waba_id': WABA, 'x': 1}]},
                        {'contract_version': 1, 'events': [], 'extra': 1}):
            with self.assertRaises(errors.AgentApiError):
                wae.receive_account_updates(self.instance, payload)

    def test_disconnecting_a_revoked_account_completes_without_webhook(self):
        self.send({'event': 'PARTNER_REMOVED', 'waba_id': WABA})
        self.meta(meta_error(401, 190))
        response = self.disconnect()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['webhook'], 'access_lost')

    def test_signed_http_endpoint(self):
        credential = make_credential(self.instance, key_id=f'key-{uuid.uuid4().hex[:6]}')
        path = '/api/v1/integrations/agent/whatsapp/account-updates/'
        body = json.dumps({'contract_version': 1, 'events': [{'event': 'PARTNER_REMOVED', 'waba_id': WABA}]}).encode()
        client = APIClient()
        response = client.post(path, body, content_type='application/json',
                               **sign_headers(path=path, body=body, key_id=credential.key_id, method='POST'))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['authorizations_invalidated'], 1)
        unsigned = client.post(path, body, content_type='application/json')
        self.assertEqual(unsigned.status_code, 401)


# ── Callbacks firmados de Meta ──────────────────────────────────────────────

def signed_request(payload: dict, secret: str = APP_SECRET) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip('=')
    signature = hmac.new(secret.encode(), encoded.encode(), hashlib.sha256).digest()
    return f"{base64.urlsafe_b64encode(signature).decode().rstrip('=')}.{encoded}"


VALID = {'algorithm': 'HMAC-SHA256', 'issued_at': 1766300000, 'user_id': ASID, 'expires': 1766303600}


@override_settings(**ES_SETTINGS, META_DATA_CALLBACKS_ENABLED=True, FRONTEND_URL='https://mirubro.test')
class MetaCallbackTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        throttle = mock.patch('rest_framework.throttling.ScopedRateThrottle.allow_request', return_value=True)
        throttle.start()
        self.addCleanup(throttle.stop)

    def post(self, path, value):
        return self.client.post(path, {'signed_request': value}, format='multipart')

    def test_parse_rejects_bad_signatures_and_shapes(self):
        self.assertEqual(mc.parse_signed_request(signed_request(VALID))['user_id'], ASID)
        bad = [
            signed_request(VALID, secret='otro-secreto'), signed_request({**VALID, 'algorithm': 'HMAC-SHA1'}),
            signed_request({**VALID, 'user_id': 'abc'}), signed_request({k: v for k, v in VALID.items() if k != 'user_id'}),
            'sinpunto', 'a.b.c', '', None, 'x' * 9000, '!!!.@@@',
        ]
        for value in bad:
            with self.assertRaises(mc.SignedRequestError):
                mc.parse_signed_request(value)
        with self.assertRaises(mc.SignedRequestError):
            mc.parse_signed_request(signed_request(VALID), app_secret='')

    def test_data_deletion_returns_meta_contract_and_is_idempotent(self):
        response = self.post('/api/v1/meta/data-deletion/', signed_request(VALID))
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(set(body), {'url', 'confirmation_code'})
        code = body['confirmation_code']
        self.assertEqual(body['url'], f'https://mirubro.test/privacidad/eliminacion-de-datos?codigo={code}')
        again = self.post('/api/v1/meta/data-deletion/', signed_request({**VALID, 'issued_at': 1766300100})).json()
        self.assertEqual(again['confirmation_code'], code)
        request = MetaDataDeletionRequest.objects.get()
        # PR 3.1: no identificable automáticamente ≠ sin datos: queda a revisión.
        self.assertEqual((request.status, request.identification, request.requests_count),
                         ('review_pending', 'unidentifiable', 2))
        status = self.client.get(f'/api/v1/meta/data-deletion/{code}/')
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()['status'], 'review_pending')
        self.assertEqual(self.client.get('/api/v1/meta/data-deletion/ABCDEF0123456789/').status_code, 404)
        self.assertEqual(self.client.get('/api/v1/meta/data-deletion/../').status_code, 404)

    def test_data_deletion_never_stores_the_meta_user_id_nor_deletes_anything(self):
        business = make_business(f'biz-{uuid.uuid4().hex[:6]}')
        self.post('/api/v1/meta/data-deletion/', signed_request(VALID))
        rows = json.dumps(list(MetaDataDeletionRequest.objects.values()), default=str)
        audits = json.dumps(list(AccessAuditLog.objects.values('business_id', 'details')), default=str)
        self.assertNotIn(ASID, rows + audits)
        self.assertTrue(type(business).objects.filter(pk=business.pk).exists())
        self.assertIsNone(AccessAuditLog.objects.get(action='META_DATA_DELETION_REQUESTED').business_id)

    def test_invalid_signature_is_rejected_without_side_effects(self):
        for path in ('/api/v1/meta/data-deletion/', '/api/v1/meta/deauthorize/'):
            response = self.post(path, signed_request(VALID, secret='falso'))
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json(), {'code': 'invalid_signed_request'})
        self.assertFalse(MetaDataDeletionRequest.objects.exists())
        self.assertFalse(AccessAuditLog.objects.filter(action__startswith='META_').exists())

    def test_deauthorize_is_recorded_without_effects(self):
        response = self.post('/api/v1/meta/deauthorize/', signed_request(VALID))
        self.assertEqual(response.status_code, 200)
        audit = AccessAuditLog.objects.get(action='META_DEAUTHORIZE_RECEIVED')
        self.assertEqual((audit.business_id, audit.details['local_effect']), (None, 'none'))
        self.assertNotIn(ASID, json.dumps(audit.details))

    @override_settings(META_DATA_CALLBACKS_ENABLED=False)
    def test_flag_off_hides_callbacks(self):
        self.assertEqual(self.post('/api/v1/meta/data-deletion/', signed_request(VALID)).status_code, 404)
        self.assertEqual(self.post('/api/v1/meta/deauthorize/', signed_request(VALID)).status_code, 404)
        self.assertEqual(self.client.get('/api/v1/meta/data-deletion/ABCDEF0123456789/').status_code, 404)

    def test_flag_defaults_to_disabled(self):
        from django.conf import settings as django_settings
        import importlib

        import config.settings as module

        self.assertFalse(importlib.reload(module).META_DATA_CALLBACKS_ENABLED)
        self.assertIsNotNone(django_settings)


@override_settings(**ES_SETTINGS)
class GraphUnsubscribeTests(TestCase):
    def test_unsubscribe_uses_delete_and_requires_success(self):
        session = FakeSession({f'{WABA}/subscribed_apps': [unsubscribed(), unsubscribed(False)]})
        client = mg.MetaGraphClient(session=session)
        self.assertTrue(client.unsubscribe_app(WABA, TOKEN))
        self.assertFalse(client.unsubscribe_app(WABA, TOKEN))
        self.assertEqual({c['method'] for c in session.calls}, {'DELETE'})
        with self.assertRaises(mg.MetaGraphError):
            client.unsubscribe_app('abc', TOKEN)


# ── Concurrencia con PostgreSQL real ─────────────────────────────────────────

@override_settings(**ES_SETTINGS)
class DisconnectConcurrencyTests(_Linked, TransactionTestCase):
    available_apps = list(__import__('django.conf', fromlist=['settings']).settings.INSTALLED_APPS)

    def setUp(self):
        self.make_world()
        self.link()

    def test_parallel_disconnects_create_one_disconnection_and_one_delete(self):
        self.meta(unsubscribed())
        barrier = threading.Barrier(2)
        statuses, errors = [], []

        def run():
            try:
                barrier.wait(timeout=10)
                statuses.append(self.disconnect().status_code)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [])
        self.assertEqual(WhatsAppDisconnection.objects.count(), 1)
        self.assertEqual(len(self.deletes()), 1)
        # El segundo ve la desconexión ya creada (200) o choca con el lock y debe reintentar (409).
        self.assertIn(200, statuses)
        self.assertTrue(set(statuses) <= {200, 202, 409}, statuses)


@override_settings(**ES_SETTINGS)
class IsolationCheckTests(_Linked, TestCase):
    """Detección de violaciones escritas fuera de los servicios (p. ej. `update()`)."""

    def setUp(self):
        self.make_world()
        self.link()

    def test_clean_data_passes(self):
        # Una WABA de plataforma compartida entre canales asistidos no es violación.
        shared = other_business()
        make_channel(self.instance, shared, phone_number_id='5551111', waba_id=WABA_SHARED)
        make_channel(self.instance, _business(), phone_number_id='5552222', waba_id=WABA_SHARED)
        import io

        from django.core.management import call_command

        out = io.StringIO()
        call_command('check_whatsapp_waba_isolation', stdout=out)
        self.assertIn('violations=0', out.getvalue())

    def test_bypass_with_bulk_write_is_detected(self):
        import io

        from django.core.management import CommandError, call_command

        other = other_business()
        foreign = make_channel(self.instance, other, phone_number_id='5559999')
        # `update()` no pasa por AgentChannel.save(): es la vía que el ORM no protege.
        AgentChannel.objects.filter(pk=foreign.pk).update(waba_id=WABA)
        from apps.leads.models import waba_isolation_violations

        # PR 3.2: misma función SQL que los triggers. Los triggers son diferidos y
        # un TestCase no confirma, así que acá solo se prueba la detección (el
        # rechazo al confirmar está en test_waba_isolation_pr3_2).
        [violation] = waba_isolation_violations()
        self.assertEqual(violation['reason'], 'waba_shared')
        self.assertIn(str(foreign.pk), {violation['channel_id'], violation['other_channel_id']})
        self.assertEqual({violation['business_id'], violation['other_business_id']}, {self.business.pk, other.pk})
        with self.assertRaises(CommandError):
            call_command('check_whatsapp_waba_isolation', stdout=io.StringIO())
        # Estado final válido: si no, el chequeo de restricciones del teardown
        # (SET CONSTRAINTS ALL IMMEDIATE) dispara el trigger de 0022 y falla.
        AgentChannel.objects.filter(pk=foreign.pk).update(waba_id='')
