"""PROD-14 PR 3.1 — Cierre de seguridad, desconexión y privacidad.

Todo con Graph y agente simulados (ninguna llamada real a Meta ni al bot) y
PostgreSQL descartable. Cubre:
- mensajes del equipo atados a la conexión autorizada (`connection_ref`):
  pin al escribir, rechazo con la conexión cerrada, falla terminal tras una
  reconexión, cancelación al desconectar (solo los que no salieron);
- desconexión: los cuatro efectos por separado y la espera ante una
  vinculación en curso sobre la misma WABA;
- rechazos de credencial informados por el agente: confirmación con
  `debug_token` antes de invalidar, nunca por errores transitorios, nunca
  sobre autorizaciones de plataforma ni conexiones anteriores;
- solicitudes de eliminación: estados diferenciados y revisión manual que
  solo registra.
"""
from __future__ import annotations

import datetime as dt
import json
import uuid
from io import StringIO
from unittest import mock

from django.core.management import CommandError, call_command
from django.db.models import F
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import AccessAuditLog
from apps.leads import errors
from apps.leads import human_message_client as client
from apps.leads.models import (
    AgentChannel, LeadAgentState, LeadStaffMessage, MetaDataDeletionRequest, WhatsAppAuthorization,
    WhatsAppCredentialRejection, WhatsAppDisconnection, WhatsAppEmbeddedSignup,
)
from apps.leads.services import human_messages as hm
from apps.leads.services import meta_callbacks as mc
from apps.leads.services import whatsapp_authorizations as wa
from apps.leads.services import whatsapp_credential_rejections as wcr
from apps.leads.services import whatsapp_disconnection as wd
from apps.leads.services.takeover import TakeoverUnavailable

from .agent_client import sign_headers
from .factories import make_business, make_credential, make_instance, make_state
from .test_human_messages import FakeSend, HumanMessagesMixin, _login, ok, retryable
from .test_meta_graph_10b1 import TOKEN, WABA, FakeResponse, FakeSession, meta_error
from .test_takeover import TAKEOVER_SETTINGS, conv_id
from .test_whatsapp_authorizations_04b import TOKEN_2, staff
from .test_whatsapp_disconnection_14 import ES_SETTINGS, PHONE_2, _Linked, signed_request, VALID, unsubscribed

Status = LeadStaffMessage.Status


# ── 1. Mensajes del equipo atados a la conexión ─────────────────────────────

@override_settings(**{**ES_SETTINGS, **TAKEOVER_SETTINGS})
class StaffMessageConnectionTests(HumanMessagesMixin, TestCase):
    def setUp(self):
        self._setup()
        self.actor = staff()
        self.authorization = self._authorize(TOKEN)

    def _authorize(self, token):
        authorization = wa.create_whatsapp_authorization(token=token, actor=self.actor, owner_business=self.biz)
        wa.associate_channel(channel_id=self.channel.pk, authorization_id=authorization.pk, waba_id=WABA,
                             actor=self.actor)
        self.channel.refresh_from_db()
        return authorization

    def test_message_is_pinned_to_the_current_connection_and_sent_with_it(self):
        message = self._send()
        self.assertEqual(message.connection_ref, wa.connection_ref(self.channel))
        self.assertRegex(message.connection_ref, r'^[0-9a-f]{64}$')
        send = FakeSend(ok())
        self.assertEqual(hm.deliver_staff_message(message.pk, send=send), Status.DELIVERED)
        self.assertEqual(send.payloads[0].connection_ref, message.connection_ref)
        body = json.loads(client.build_body(send.payloads[0]))
        self.assertEqual(body['connection_ref'], message.connection_ref)

    def test_channel_without_authorization_keeps_the_five_key_body(self):
        AgentChannel.objects.filter(pk=self.channel.pk).update(whatsapp_authorization=None, waba_id='')
        message = self._send()
        self.assertIsNone(message.connection_ref)
        send = FakeSend(ok())
        hm.deliver_staff_message(message.pk, send=send)
        self.assertEqual(
            set(json.loads(client.build_body(send.payloads[0]))),
            {'event_id', 'business_id', 'client_message_id', 'occurred_at', 'text'},
        )

    def test_closed_connection_rejects_new_messages(self):
        for close in (
            lambda: AgentChannel.objects.filter(pk=self.channel.pk).update(
                is_active=False, deactivated_at=timezone.now()),
            lambda: WhatsAppAuthorization.objects.filter(pk=self.authorization.pk).update(status='invalid'),
            lambda: WhatsAppAuthorization.objects.filter(pk=self.authorization.pk).update(
                status='revoked', revoked_at=timezone.now()),
        ):
            with self.subTest(close=close):
                AgentChannel.objects.filter(pk=self.channel.pk).update(is_active=True, deactivated_at=None)
                WhatsAppAuthorization.objects.filter(pk=self.authorization.pk).update(status='active', revoked_at=None)
                close()
                with self.assertRaises(TakeoverUnavailable) as ctx:
                    self._send()
                self.assertEqual(ctx.exception.code, 'whatsapp_disconnected')
        self.assertFalse(LeadStaffMessage.objects.exists())

    def test_api_answers_409_with_a_clear_code(self):
        AgentChannel.objects.filter(pk=self.channel.pk).update(is_active=False, deactivated_at=timezone.now())
        api = APIClient()
        _login(api, self.biz, 'manager')
        response = api.post(self._url(), {'text': 'Hola'}, format='json')
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()['code'], 'whatsapp_disconnected')

    def test_after_reconnection_an_old_message_fails_identifiably_and_is_not_sent(self):
        message = self._send()
        self._authorize(TOKEN_2)  # otra autorización = otra conexión
        send = FakeSend(ok())
        self.assertEqual(hm.deliver_staff_message(message.pk, send=send), Status.FAILED)
        self.assertEqual(send.payloads, [])
        message.refresh_from_db()
        self.assertEqual((message.status, message.last_error), (Status.FAILED, 'connection_changed'))

    def test_connection_closed_after_writing_fails_without_reaching_the_agent(self):
        message = self._send()
        AgentChannel.objects.filter(pk=self.channel.pk).update(is_active=False, deactivated_at=timezone.now())
        send = FakeSend(ok())
        self.assertEqual(hm.deliver_staff_message(message.pk, send=send), Status.FAILED)
        self.assertEqual(send.payloads, [])
        message.refresh_from_db()
        self.assertEqual(message.last_error, 'whatsapp_disconnected')

    def test_cancel_only_touches_messages_that_did_not_leave(self):
        pending = self._send('uno')
        in_flight = self._send('dos')
        LeadStaffMessage.objects.filter(pk=in_flight.pk).update(
            status=Status.DELIVERING, lease_until=timezone.now() + dt.timedelta(minutes=1), attempts=1,
        )
        other_biz, other_channel = self._setup_tenant('hmsg2')
        other_lead = self._lead(other_biz, other_channel, external_conversation_id=conv_id())
        other = svc_send(other_lead, self._member(other_biz, 'manager'))
        self.assertEqual(hm.cancel_pending_for_channel(self.channel), 1)
        pending.refresh_from_db()
        in_flight.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual((pending.status, pending.last_error), (Status.FAILED, 'whatsapp_disconnected'))
        self.assertEqual(in_flight.status, Status.DELIVERING)
        self.assertEqual(other.status, Status.PENDING)


    # ── Cierre 3.1: mensajes anteriores a `connection_ref` ──
    def _legacy(self, text='viejo'):
        message = self._send(text)
        LeadStaffMessage.objects.filter(pk=message.pk).update(connection_ref=None)
        return message

    def _mark_embedded_signup(self, channel):
        AgentChannel.objects.filter(pk=channel.pk).update(meta_verification={'source': 'embedded_signup'})

    def test_legacy_message_on_an_assisted_channel_keeps_the_previous_behaviour(self):
        message = self._legacy()
        send = FakeSend(ok())
        self.assertEqual(hm.deliver_staff_message(message.pk, send=send), Status.DELIVERED)
        self.assertIsNone(send.payloads[0].connection_ref)

    def test_legacy_message_never_leaves_through_an_embedded_signup_connection(self):
        message = self._legacy()
        self._mark_embedded_signup(self.channel)
        send = FakeSend(ok())
        self.assertEqual(hm.deliver_staff_message(message.pk, send=send), Status.FAILED)
        self.assertEqual(send.payloads, [])
        message.refresh_from_db()
        self.assertEqual(message.last_error, 'connection_unverifiable')

    def test_legacy_message_retried_after_disconnection_and_reconnection(self):
        message = self._legacy()
        retry = self._legacy('otro')
        send = FakeSend(retryable())
        hm.deliver_staff_message(message.pk, send=send)
        message.refresh_from_db()
        self.assertEqual(message.status, Status.PENDING)
        # Desconexión del canal viejo y reconexión por Embedded Signup (canal nuevo).
        AgentChannel.objects.filter(pk=self.channel.pk).update(is_active=False, deactivated_at=timezone.now())
        new_channel = AgentChannel.objects.create(
            business=self.biz, agent_instance=self.channel.agent_instance, phone_number_id=self.channel.phone_number_id,
            waba_id=WABA, whatsapp_authorization=self.authorization, meta_verification={'source': 'embedded_signup'},
        )
        LeadStaffMessage.objects.filter(pk=message.pk).update(next_attempt_at=timezone.now())
        send = FakeSend(ok())
        self.assertEqual(hm.deliver_staff_message(message.pk, send=send), Status.FAILED)
        message.refresh_from_db()
        self.assertEqual(message.last_error, 'whatsapp_disconnected')
        # Aunque el lead pase al canal nuevo, sin referencia no sale por él.
        LeadAgentState.objects.filter(lead=retry.lead).update(channel=new_channel)
        self.assertEqual(hm.deliver_staff_message(retry.pk, send=send), Status.FAILED)
        retry.refresh_from_db()
        self.assertEqual(retry.last_error, 'connection_unverifiable')
        self.assertEqual(send.payloads, [])


def svc_send(lead, user):
    return hm.send_staff_message(lead, 'otro comercio', user=user)


# ── 3. Desconexión: efectos separados y vinculación concurrente ─────────────

@override_settings(**ES_SETTINGS)
class DisconnectionStepsTests(_Linked, TestCase):
    def setUp(self):
        self.make_world()
        self.link()

    def test_completed_disconnection_reports_each_effect_separately(self):
        self.meta(unsubscribed())
        body = self.disconnect().json()
        self.assertEqual(body['steps'], {
            'local': 'completed', 'webhooks': 'unsubscribed', 'meta_permissions': 'not_revoked',
            'credential': 'deleted',
        })

    def test_pending_remote_part_keeps_the_credential_pending(self):
        self.meta(meta_error(500, 2, transient=True))
        body = self.disconnect().json()
        self.assertEqual(body['status'], 'action_required')
        self.assertEqual(body['steps']['credential'], 'pending')
        self.assertEqual(body['steps']['meta_permissions'], 'not_revoked')

    def test_disconnection_cancels_pending_staff_messages_of_that_channel(self):
        from apps.leads.models import Lead

        lead = Lead.objects.create(business=self.business)
        make_state(lead, self.channel)
        pending = LeadStaffMessage.objects.create(lead=lead, text='a', occurred_at=timezone.now(), status='pending',
                                                  next_attempt_at=timezone.now())
        flying = LeadStaffMessage.objects.create(lead=lead, text='b', occurred_at=timezone.now(), status='delivering',
                                                 attempts=1, lease_until=timezone.now() + dt.timedelta(minutes=1))
        self.meta(unsubscribed())
        self.disconnect()
        pending.refresh_from_db()
        flying.refresh_from_db()
        self.assertEqual((pending.status, pending.last_error), ('failed', 'whatsapp_disconnected'))
        self.assertEqual(flying.status, 'delivering')
        audit = AccessAuditLog.objects.get(action='WHATSAPP_CHANNEL_DISCONNECTED')
        self.assertEqual(audit.details['staff_messages_canceled'], 1)

    def test_retry_never_unsubscribes_while_a_new_link_is_in_progress_on_the_waba(self):
        self.meta(meta_error(500, 2, transient=True))
        self.assertEqual(self.disconnect().json()['status'], 'action_required')
        signup = WhatsAppEmbeddedSignup.objects.create(
            business=self.business, attempt_token_digest='f' * 64, status='registered',
            verified_waba_id=WABA, verified_phone_number_id=PHONE_2,
            expires_at=timezone.now() + dt.timedelta(hours=1),
        )
        self.meta(unsubscribed())
        later = timezone.now() + dt.timedelta(days=1)
        wd.retry_pending_disconnections(later, session=self.session)
        disconnection = WhatsAppDisconnection.objects.get()
        self.assertEqual((disconnection.status, disconnection.last_error_code),
                         ('action_required', wd.WABA_LINK_IN_PROGRESS))
        self.assertEqual(self.deletes(), [])
        # La vinculación nueva termina con un canal activo: la suscripción se conserva.
        new_channel = AgentChannel.objects.create(
            business=self.business, agent_instance=self.instance, phone_number_id=PHONE_2, waba_id=WABA,
            whatsapp_authorization=self.authorization,
        )
        signup.status = 'completed'
        signup.channel = new_channel
        signup.save()
        wd.retry_pending_disconnections(later + dt.timedelta(days=1), session=self.session)
        disconnection.refresh_from_db()
        self.assertEqual((disconnection.status, disconnection.webhook), ('completed', 'kept_in_use'))
        self.assertEqual(self.deletes(), [])

    def test_failed_new_link_lets_the_retry_unsubscribe(self):
        self.meta(meta_error(500, 2, transient=True))
        self.disconnect()
        WhatsAppEmbeddedSignup.objects.create(
            business=self.business, attempt_token_digest='e' * 64, status='failed',
            verified_waba_id=WABA, verified_phone_number_id=PHONE_2,
            expires_at=timezone.now() + dt.timedelta(hours=1),
        )
        self.meta(unsubscribed())
        wd.retry_pending_disconnections(timezone.now() + dt.timedelta(days=1), session=self.session)
        disconnection = WhatsAppDisconnection.objects.get()
        self.assertEqual((disconnection.status, disconnection.webhook), ('completed', 'unsubscribed'))
        self.assertEqual(len(self.deletes()), 1)

    # ── Cierre 3.1: credenciales pendientes y escalamiento ──
    def _escalated(self):
        self.meta(meta_error(400, 100, transient=False))
        self.assertEqual(self.disconnect().json()['status'], 'action_required')
        return WhatsAppDisconnection.objects.get()

    def test_permanent_failure_escalates_once_with_evidence(self):
        disconnection = self._escalated()
        self.assertIsNotNone(disconnection.escalated_at)
        self.assertIsNone(disconnection.next_retry_at)
        self.assertEqual(AccessAuditLog.objects.filter(action='WHATSAPP_DISCONNECTION_ESCALATED').count(), 1)
        self.meta(meta_error(400, 100, transient=False))
        wd.run_remote_cleanup(disconnection.pk, session=self.session)
        self.assertEqual(AccessAuditLog.objects.filter(action='WHATSAPP_DISCONNECTION_ESCALATED').count(), 1)
        out = StringIO()
        call_command('whatsapp_disconnection_escalations', 'list', stdout=out)
        self.assertIn(str(disconnection.pk), out.getvalue())
        self.assertNotIn(TOKEN, out.getvalue())

    def test_credential_is_not_kept_indefinitely(self):
        disconnection = self._escalated()
        self.assertEqual(wd.expire_pending_credentials(timezone.now() + dt.timedelta(days=6)), 0)
        self.assertEqual(WhatsAppAuthorization.objects.get(pk=self.authorization.pk).get_token(), TOKEN)
        self.assertEqual(wd.expire_pending_credentials(timezone.now() + dt.timedelta(days=8)), 1)
        disconnection.refresh_from_db()
        self.assertEqual((disconnection.status, disconnection.webhook), ('completed', 'unconfirmed'))
        self.assertEqual(WhatsAppAuthorization.objects.get(pk=self.authorization.pk).get_token(), wd.TOKEN_TOMBSTONE)
        self.assertEqual(wd.serialize(disconnection)['steps']['credential'], 'deleted')
        self.assertEqual(wd.serialize(disconnection)['steps']['meta_permissions'], 'not_revoked')
        audit = AccessAuditLog.objects.get(action='WHATSAPP_DISCONNECTION_FORCE_CLOSED')
        self.assertEqual(audit.details['reason'], 'credential_max_pending')
        self.assertEqual(len(self.deletes()), 1)  # solo el intento original: cerrar no llama a Meta

    def test_manual_resolution_needs_platform_staff_and_a_note(self):
        disconnection = self._escalated()
        with self.assertRaisesMessage(wd.EscalationError, 'reviewer_not_staff'):
            wd.close_unconfirmed(disconnection.pk, reason='manual', reviewer=self.user, note='x')
        with self.assertRaisesMessage(wd.EscalationError, 'note_required'):
            wd.close_unconfirmed(disconnection.pk, reason='manual', reviewer=staff(), note=' ')
        reviewer = staff()
        retried = wd.request_manual_retry(disconnection.pk, reviewer=reviewer, note='Config corregida.')
        self.assertEqual((retried.attempts, retried.escalated_at), (0, None))
        closed = wd.close_unconfirmed(disconnection.pk, reason='manual', reviewer=reviewer, note='Cliente avisado.')
        self.assertEqual((closed.status, closed.webhook), ('completed', 'unconfirmed'))
        with self.assertRaisesMessage(wd.EscalationError, 'already_completed'):
            wd.close_unconfirmed(disconnection.pk, reason='manual', reviewer=reviewer, note='otra vez')
        actions = set(AccessAuditLog.objects.values_list('action', flat=True))
        self.assertTrue({'WHATSAPP_DISCONNECTION_RETRY_REQUESTED', 'WHATSAPP_DISCONNECTION_FORCE_CLOSED'} <= actions)

    # ── Cierre 3.2: reintentos con la credencial ya eliminada o ajena ──
    def _assert_refused_without_meta(self, disconnection, code):
        with self.assertRaisesMessage(wd.EscalationError, code):
            wd.request_manual_retry(disconnection.pk, reviewer=staff(), note='Reintento.')
        with self.assertRaises(CommandError) as ctx:
            call_command('whatsapp_disconnection_escalations', 'retry', str(disconnection.pk),
                         '--reviewer', staff().email, '--note', 'Reintento.', stdout=StringIO())
        self.assertIn(code, str(ctx.exception))
        # El trabajador automático (p. ej. lease vencido) tampoco llama a Meta
        # ni la da por completada.
        result = wd.run_remote_cleanup(disconnection.pk, session=self.session)
        self.assertEqual((result.status, result.webhook, result.last_error_code),
                         ('action_required', disconnection.webhook, code))
        self.assertIsNone(result.next_retry_at)
        self.assertEqual(len(self.deletes()), 1)  # solo el intento original
        self.assertFalse(AccessAuditLog.objects.filter(action='WHATSAPP_DISCONNECTION_RETRY_REQUESTED').exists())

    def test_retry_never_recovers_a_deleted_credential(self):
        disconnection = self._escalated()
        authorization = WhatsAppAuthorization.objects.get(pk=self.authorization.pk)
        authorization.set_token(wd.TOKEN_TOMBSTONE)
        WhatsAppAuthorization.objects.filter(pk=authorization.pk).update(
            encrypted_access_token=authorization.encrypted_access_token)
        self._assert_refused_without_meta(disconnection, 'whatsapp_credential_unreadable')
        self.assertEqual(WhatsAppAuthorization.objects.get(pk=authorization.pk).get_token(), wd.TOKEN_TOMBSTONE)
        # Se resuelve cerrándola: no afirma la desuscripción.
        closed = wd.close_unconfirmed(disconnection.pk, reason='manual', reviewer=staff(), note='Sin credencial.')
        self.assertEqual((closed.status, closed.webhook), ('completed', 'unconfirmed'))

    def test_retry_never_uses_another_business_credential(self):
        disconnection = self._escalated()
        WhatsAppAuthorization.objects.filter(pk=self.authorization.pk).update(
            owner_business=make_business('pr32-foreign-owner'))
        self._assert_refused_without_meta(disconnection, 'whatsapp_credential_not_owned')

    def test_retry_never_uses_a_platform_credential(self):
        disconnection = self._escalated()
        WhatsAppAuthorization.objects.filter(pk=self.authorization.pk).update(owner_business=None)
        self._assert_refused_without_meta(disconnection, 'whatsapp_credential_not_owned')


# ── 2. Rechazos de credencial informados por el agente ──────────────────────

def debug_session(*responses):
    return FakeSession({'debug_token': list(responses)})


def debug_ok(valid=True):
    return FakeResponse(200, {'data': {'is_valid': valid, 'app_id': '1', 'scopes': []}})


@override_settings(**ES_SETTINGS)
class CredentialRejectionTests(_Linked, TestCase):
    def setUp(self):
        self.make_world()
        self.link()
        self.ref = wa.connection_ref(self.channel)

    def report(self, code=190, subcode=463, ref=None, instance=None, phone=None):
        payload = {'contract_version': 1, 'phone_number_id': phone or self.channel.phone_number_id,
                   'connection_ref': ref or self.ref, 'meta_code': code, 'meta_subcode': subcode}
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            result = wcr.receive_credential_rejection(instance or self.instance, payload)
        self.callbacks = callbacks
        return result['result']

    def rejection(self):
        return WhatsAppCredentialRejection.objects.get()

    def test_confirmed_invalidation_reuses_the_existing_block(self):
        self.assertEqual(self.report(), 'confirmation_scheduled')
        self.assertEqual(len(self.callbacks), 1)
        self.assertEqual(self.authorization.__class__.objects.get(pk=self.authorization.pk).status, 'active')
        result = wcr.confirm_rejection(self.rejection().pk, session=debug_session(debug_ok(valid=False)))
        self.assertEqual(result, 'confirmed')
        self.assertEqual(WhatsAppAuthorization.objects.get(pk=self.authorization.pk).status, 'invalid')
        with self.assertRaises(wa.WhatsAppAuthorizationError) as ctx:
            wa.resolve_channel_access_token(self.channel.pk)
        self.assertEqual(ctx.exception.code, 'whatsapp_authorization_invalid')
        self.assertNoSecretsAnywhere(list(WhatsAppCredentialRejection.objects.values()))

    def test_meta_still_accepting_the_token_changes_nothing(self):
        self.report()
        self.assertEqual(wcr.confirm_rejection(self.rejection().pk, session=debug_session(debug_ok())),
                         'not_confirmed')
        self.assertEqual(WhatsAppAuthorization.objects.get(pk=self.authorization.pk).status, 'active')

    def test_transient_errors_retry_bounded_and_never_invalidate(self):
        self.report()
        pk = self.rejection().pk
        transient = meta_error(500, 2, transient=True)
        now = timezone.now()
        for attempt in range(1, wcr.MAX_ATTEMPTS):
            self.assertEqual(wcr.confirm_rejection(pk, session=debug_session(transient), now=now), 'retry')
            now = WhatsAppCredentialRejection.objects.get(pk=pk).next_check_at
        self.assertEqual(wcr.confirm_rejection(pk, session=debug_session(transient), now=now), 'inconclusive')
        self.assertEqual(WhatsAppAuthorization.objects.get(pk=self.authorization.pk).status, 'active')

    def test_permission_errors_are_only_recorded(self):
        self.assertEqual(self.report(code=200, subcode=None), 'recorded')
        self.assertEqual(self.callbacks, [])
        self.assertEqual(self.rejection().status, 'recorded')

    def test_repeated_reports_merge_into_one_confirmation(self):
        self.report()
        self.assertEqual(self.report(), 'merged')
        self.assertEqual(self.rejection().reports_count, 2)

    def test_previous_connection_or_inactive_channel_never_touch_the_current_one(self):
        self.assertEqual(self.report(ref='0' * 64), 'ignored_previous_connection')
        other_instance = make_instance(f'otro-{uuid.uuid4().hex[:6]}')
        self.assertEqual(self.report(instance=other_instance), 'ignored_channel_inactive')
        self.assertFalse(WhatsAppCredentialRejection.objects.exists())

    def test_reconnection_before_confirmation_makes_it_stale(self):
        self.report()
        WhatsAppAuthorization.objects.filter(pk=self.authorization.pk).update(status='revoked',
                                                                               revoked_at=timezone.now())
        self.assertEqual(wcr.confirm_rejection(self.rejection().pk, session=debug_session()), 'stale')

    # ── Cierre 3.1: resultados tardíos de debug_token ──
    def _late(self, during):
        """debug_token que, mientras «espera a Meta», deja que pase `during`."""
        def fake(client_self, token):
            during()
            return {'is_valid': False}
        return mock.patch('apps.leads.services.meta_graph.MetaGraphClient.debug_token', fake)

    def test_late_result_never_invalidates_a_rotated_token(self):
        self.report()
        rotate = lambda: wa.rotate_whatsapp_authorization(  # noqa: E731
            authorization_id=self.authorization.pk, token=TOKEN_2, actor=staff())
        with self._late(rotate):
            self.assertEqual(wcr.confirm_rejection(self.rejection().pk), 'stale')
        self.assertEqual(WhatsAppAuthorization.objects.get(pk=self.authorization.pk).status, 'active')
        self.assertEqual(self.rejection().last_error_code, 'credential_rotated')

    def test_late_result_never_applies_to_a_changed_connection(self):
        self.report()
        other = wa.create_whatsapp_authorization(token=TOKEN_2, actor=staff(), owner_business=self.business)
        change = lambda: AgentChannel.objects.filter(pk=self.channel.pk).update(  # noqa: E731
            whatsapp_authorization=other)
        with self._late(change):
            self.assertEqual(wcr.confirm_rejection(self.rejection().pk), 'stale')
        self.assertEqual(WhatsAppAuthorization.objects.get(pk=self.authorization.pk).status, 'active')
        self.assertEqual(WhatsAppAuthorization.objects.get(pk=other.pk).status, 'active')

    def test_superseded_worker_cannot_close_or_invalidate(self):
        self.report()
        pk = self.rejection().pk
        # Mientras espera a Meta, su lease vence y otro trabajador toma la fila.
        steal = lambda: WhatsAppCredentialRejection.objects.filter(pk=pk).update(  # noqa: E731
            attempts=F('attempts') + 1, lease_until=timezone.now() + dt.timedelta(minutes=2))
        with self._late(steal):
            self.assertEqual(wcr.confirm_rejection(pk), wcr.SUPERSEDED)
        self.assertEqual(self.rejection().status, 'pending')
        self.assertEqual(WhatsAppAuthorization.objects.get(pk=self.authorization.pk).status, 'active')

    def test_platform_authorization_is_never_invalidated(self):
        platform = wa.create_whatsapp_authorization(token=TOKEN_2, actor=staff(), platform=True)
        AgentChannel.objects.filter(pk=self.channel.pk).update(whatsapp_authorization=platform)
        self.channel.refresh_from_db()
        self.assertEqual(self.report(ref=wa.connection_ref(self.channel)), 'recorded')
        self.assertEqual(WhatsAppAuthorization.objects.get(pk=platform.pk).status, 'active')

    def test_rejects_malformed_payloads(self):
        base = {'contract_version': 1, 'phone_number_id': self.channel.phone_number_id, 'connection_ref': self.ref,
                'meta_code': 190, 'meta_subcode': None}
        for payload in (None, [], {**base, 'contract_version': 2}, {**base, 'meta_code': 131026},
                        {**base, 'meta_code': 'x'}, {**base, 'connection_ref': 'abc'}, {**base, 'extra': 1},
                        {**base, 'phone_number_id': 'x'}, {**base, 'meta_code': True}):
            with self.subTest(payload=payload), self.assertRaises(errors.AgentApiError):
                wcr.receive_credential_rejection(self.instance, payload)

    def test_signed_http_endpoint(self):
        credential = make_credential(self.instance, key_id=f'key-{uuid.uuid4().hex[:6]}')
        path = '/api/v1/integrations/agent/whatsapp/credential-rejections/'
        body = json.dumps({'contract_version': 1, 'phone_number_id': self.channel.phone_number_id,
                           'connection_ref': self.ref, 'meta_code': 190, 'meta_subcode': None}).encode()
        api = APIClient()
        with mock.patch('apps.leads.tasks.confirm_whatsapp_credential_rejection.delay'):
            response = api.post(path, body, content_type='application/json',
                                **sign_headers(path=path, body=body, key_id=credential.key_id, method='POST'))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['result'], 'confirmation_scheduled')
        self.assertEqual(api.post(path, body, content_type='application/json').status_code, 401)


# ── 4. Solicitudes de eliminación de datos ──────────────────────────────────

@override_settings(**ES_SETTINGS, META_DATA_CALLBACKS_ENABLED=True, FRONTEND_URL='https://mirubro.test')
class DataDeletionStatesTests(TestCase):
    def setUp(self):
        self.api = APIClient()

    def request(self, payload=None):
        response = self.api.post('/api/v1/meta/data-deletion/', {'signed_request': signed_request(payload or VALID)},
                                 format='multipart')
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['confirmation_code']

    def status(self, code):
        return self.api.get(f'/api/v1/meta/data-deletion/{code}/').json()

    def test_unidentifiable_request_stays_pending_review_never_resolved(self):
        code = self.request()
        body = self.status(code)
        self.assertEqual((body['status'], body['identification']), ('review_pending', 'unidentifiable'))
        self.assertIn('no significa que no haya datos', body['explanation'])
        self.assertIsNone(body['reviewed_at'])
        actions = list(AccessAuditLog.objects.order_by('created_at').values_list('action', flat=True))
        self.assertEqual(actions, ['META_DATA_DELETION_REQUESTED', 'META_DATA_DELETION_REVIEW_REQUIRED'])

    def test_review_records_only_and_needs_staff_and_a_note(self):
        code = self.request()
        reviewer = staff()
        with self.assertRaisesMessage(mc.ReviewError, 'reviewer_not_staff'):
            mc.record_review(code, outcome='no_data_confirmed', reviewer=None, note='x')
        with self.assertRaisesMessage(mc.ReviewError, 'note_required'):
            mc.record_review(code, outcome='no_data_confirmed', reviewer=reviewer, note=' ')
        with self.assertRaisesMessage(mc.ReviewError, 'deletion_procedure_not_approved'):
            mc.record_review(code, outcome='deleted', reviewer=reviewer, note='Ya se borró.')
        mc.record_review(code, outcome='no_data_confirmed', reviewer=reviewer, note='Sin conversaciones asociadas.',
                         identification='identified')
        body = self.status(code)
        self.assertEqual((body['status'], body['identification']), ('no_data_confirmed', 'identified'))
        self.assertIsNotNone(body['reviewed_at'])
        self.assertNotIn('note', body)
        audit = AccessAuditLog.objects.get(action='META_DATA_DELETION_REVIEWED')
        self.assertEqual(audit.details['local_effect'], 'record_only')
        self.assertNotIn('Sin conversaciones', json.dumps(audit.details))

    def test_all_states_have_a_public_explanation(self):
        for value in MetaDataDeletionRequest.Status.values:
            self.assertTrue(mc.STATUS_EXPLANATIONS[value])

    def test_repeated_request_after_a_final_decision_reopens_the_review(self):
        code = self.request()
        mc.record_review(code, outcome='no_data_confirmed', reviewer=staff(), note='Revisado.')
        self.assertEqual(self.request({**VALID, 'issued_at': VALID['issued_at'] + 60}), code)
        self.assertEqual(self.status(code)['status'], 'review_pending')

    def test_management_command_lists_and_resolves_without_personal_data(self):
        code = self.request()
        reviewer = staff()
        reviewer.email = f'revisor-{uuid.uuid4().hex[:6]}@mirubro.test'
        reviewer.save(update_fields=['email'])
        out = StringIO()
        call_command('review_meta_data_deletion', 'list', '--status', 'review_pending', stdout=out)
        self.assertIn(code, out.getvalue())
        self.assertNotIn(MetaDataDeletionRequest.objects.get().user_digest, out.getvalue())
        with self.assertRaises(CommandError):
            call_command('review_meta_data_deletion', 'resolve', code, '--outcome', 'deleted', '--reviewer',
                         reviewer.email, '--note', 'x', stdout=StringIO())
        call_command('review_meta_data_deletion', 'resolve', code.lower(), '--outcome', 'no_data_confirmed',
                     '--reviewer', reviewer.email, '--note', 'Revisado.', stdout=StringIO())
        self.assertEqual(MetaDataDeletionRequest.objects.get().status, 'no_data_confirmed')
