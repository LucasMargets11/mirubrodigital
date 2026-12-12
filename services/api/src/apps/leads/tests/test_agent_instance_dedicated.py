"""Instancia del agente dedicada a un negocio.

Una instancia dedicada solo opera canales de su negocio: no se le pueden crear
canales de otro (vinculación asistida, `provision_agent`, `AgentChannel.save`),
no se puede dedicar si ya tiene canales de otro negocio, y cualquier
inconsistencia (forzada acá con `update()`, que saltea las validaciones) se
niega en credencial de WhatsApp, configuración, lead sync, contexto de turnos,
autorización y telemetría de IA. Las instancias compartidas no cambian (las
suites existentes cubren ese comportamiento; acá van los contrastes).
"""
from __future__ import annotations

import io
import os
import threading
import uuid
from datetime import timedelta
from unittest import mock
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.appointments.models import AppointmentAIUsageAuthorization
from apps.appointments.tests.test_ai_usage_s8a import AT
from apps.appointments.tests.test_ai_usage_s8b import AIUsagePolicyFixture
from apps.leads.management.commands.provision_agent import SECRET_ENV
from apps.leads.models import AgentAIExecution, AgentChannel, AgentCredential, AgentInstance, Lead, ReceptionistConfig
from apps.leads.services import agent_instance_scope as scope
from apps.leads.services import whatsapp_link as wl

from . import test_agent_receptionist_config_03c as config_03c
from . import test_agent_whatsapp_credential_04c as credential_04c
from . import test_ai_telemetry_02e4a as telemetry_02e4a
from . import test_whatsapp_link_10b2 as link_10b2
from .agent_client import encode, lead_path, sign_headers
from .factories import SECRET, TEST_KEY, make_business, make_channel, make_credential, make_instance, make_state
from .test_receiver_api import ProposalReceiverTestBase, ReceiverTestBase
from .test_receptionist_config_03a import complete

OTHER_PHONE = '2222222222'


def dedicate(instance, business):
    """Cambio legítimo (servicio con validación)."""
    return scope.set_instance_scope(instance_id=instance.pk, business=business)


def force_dedication(instance, business):
    """Inconsistencia simulada: saltea `set_instance_scope` (como un UPDATE manual)."""
    AgentInstance.objects.filter(pk=instance.pk).update(dedicated_business=business)
    instance.refresh_from_db()


# ── Modelo y servicio de alcance ─────────────────────────────────────────────

class ScopeServiceTests(TestCase):
    def setUp(self):
        self.business = make_business(f'biz-{uuid.uuid4().hex[:8]}')
        self.other = make_business(f'biz-{uuid.uuid4().hex[:8]}')
        self.instance = make_instance(f'agent-{uuid.uuid4().hex[:8]}')

    def test_new_instance_is_shared_and_serves_everyone(self):
        self.assertFalse(self.instance.is_dedicated)
        self.assertTrue(self.instance.serves_business(self.business.pk))
        self.assertTrue(self.instance.serves_business(self.other.pk))

    def test_dedicate_empty_instance(self):
        instance, changed = dedicate(self.instance, self.business)
        self.assertTrue(changed)
        self.assertEqual(instance.dedicated_business_id, self.business.pk)
        self.assertTrue(instance.serves_business(self.business.pk))
        self.assertFalse(instance.serves_business(self.other.pk))
        self.assertEqual(dedicate(self.instance, self.business)[1], False)  # idempotente

    def test_dedicate_with_own_channels(self):
        make_channel(self.instance, self.business)
        self.assertTrue(dedicate(self.instance, self.business)[1])

    def test_dedication_rejected_with_active_channel_of_another_business(self):
        make_channel(self.instance, self.business)
        make_channel(self.instance, self.other, phone_number_id=OTHER_PHONE)
        with self.assertRaises(scope.AgentInstanceScopeError) as ctx:
            dedicate(self.instance, self.business)
        self.assertEqual(ctx.exception.code, scope.SCOPE_CONFLICT)
        self.instance.refresh_from_db()
        self.assertIsNone(self.instance.dedicated_business_id)

    def test_dedication_rejected_with_historical_channel_of_another_business(self):
        make_channel(self.instance, self.other, phone_number_id=OTHER_PHONE, is_active=False,
                     deactivated_at=timezone.now())
        with self.assertRaises(scope.AgentInstanceScopeError):
            dedicate(self.instance, self.business)

    def test_switching_dedication_with_existing_channels_is_rejected(self):
        dedicate(self.instance, self.business)
        make_channel(self.instance, self.business)
        with self.assertRaises(scope.AgentInstanceScopeError):
            dedicate(self.instance, self.other)
        self.instance.refresh_from_db()
        self.assertEqual(self.instance.dedicated_business_id, self.business.pk)

    def test_back_to_shared_is_always_allowed(self):
        dedicate(self.instance, self.business)
        make_channel(self.instance, self.business)
        instance, changed = scope.set_instance_scope(instance_id=self.instance.pk, business=None)
        self.assertTrue(changed)
        self.assertIsNone(instance.dedicated_business_id)

    def test_channel_save_refuses_another_business(self):
        dedicate(self.instance, self.business)
        with self.assertRaises(ValidationError):
            make_channel(self.instance, self.other, phone_number_id=OTHER_PHONE)
        self.assertFalse(AgentChannel.objects.filter(business=self.other).exists())
        make_channel(self.instance, self.business)  # el propio, sí

    def test_channel_cannot_be_moved_into_a_foreign_dedicated_instance(self):
        dedicate(self.instance, self.business)
        channel = make_channel(make_instance(f'shared-{uuid.uuid4().hex[:8]}'), self.other, phone_number_id=OTHER_PHONE)
        channel.agent_instance = self.instance
        with self.assertRaises(ValidationError):
            channel.save(update_fields=['agent_instance'])
        with self.assertRaises(ValidationError):
            channel.save()

    def test_inconsistent_channel_can_still_be_deactivated(self):
        channel = make_channel(self.instance, self.other, phone_number_id=OTHER_PHONE)
        force_dedication(self.instance, self.business)
        channel.is_active, channel.deactivated_at = False, timezone.now()
        channel.save(update_fields=['is_active', 'deactivated_at'])
        channel.refresh_from_db()
        self.assertFalse(channel.is_active)

    def test_shared_instance_accepts_any_business(self):
        make_channel(self.instance, self.business)
        make_channel(self.instance, self.other, phone_number_id=OTHER_PHONE)
        self.assertEqual(AgentChannel.objects.filter(agent_instance=self.instance).count(), 2)

    def test_dedicated_business_is_protected(self):
        from django.db.models import ProtectedError
        dedicate(self.instance, self.business)
        with self.assertRaises(ProtectedError):
            self.business.delete()


# ── Credencial de WhatsApp ───────────────────────────────────────────────────

class CredentialTests(credential_04c._Base):
    def test_dedicated_to_its_business_delivers_credential(self):
        dedicate(self.instance, self.business)
        self.assertEqual(self.ok(self.get())['business_id'], self.business.pk)

    def test_inconsistent_channel_is_denied(self):
        other = make_business(f'biz-{uuid.uuid4().hex[:8]}')
        foreign_channel = make_channel(self.instance, other, phone_number_id=OTHER_PHONE)
        self.authorize(foreign_channel, token=credential_04c.TOKEN_2, waba='999888777')
        self.assertEqual(self.ok(self.get(OTHER_PHONE))['business_id'], other.pk)  # compartida: sí
        force_dedication(self.instance, self.business)
        self.denied(self.get(OTHER_PHONE), 403, 'channel_disabled')
        self.assertEqual(self.ok(self.get())['business_id'], self.business.pk)  # el propio sigue

    def test_other_business_on_its_own_instance_is_unaffected(self):
        other = make_business(f'biz-{uuid.uuid4().hex[:8]}')
        other_instance = make_instance(f'shared-{uuid.uuid4().hex[:8]}')
        other_key = make_credential(other_instance, key_id=f'key-{uuid.uuid4().hex[:8]}')
        other_channel = make_channel(other_instance, other, phone_number_id=OTHER_PHONE)
        self.authorize(other_channel, token=credential_04c.TOKEN_2, waba='999888777')
        dedicate(self.instance, self.business)
        # La dedicada no ve el canal ajeno; la compartida del otro negocio sí.
        self.denied(self.get(OTHER_PHONE), 403, 'channel_disabled')
        self.assertEqual(self.ok(self.get(OTHER_PHONE, credential=other_key))['business_id'], other.pk)


# ── Configuración del recepcionista ──────────────────────────────────────────

class ReceptionistConfigTests(config_03c._Base):
    def test_dedicated_and_inconsistent(self):
        other = make_business(f'biz-{uuid.uuid4().hex[:8]}')
        make_channel(self.instance, other, phone_number_id=OTHER_PHONE)
        ReceptionistConfig.objects.create(business=self.business, status='ready', **complete(assistant_name='Ana'))
        ReceptionistConfig.objects.create(business=other, status='ready', **complete(assistant_name='Bruno'))
        self.ok(self.get(other, OTHER_PHONE))  # compartida: sí
        force_dedication(self.instance, self.business)
        self.assertError(self.get(other, OTHER_PHONE), 403, 'channel_disabled')
        self.assertEqual(self.ok(self.get())['config']['content']['assistant_name'], 'Ana')


# ── Lead sync ────────────────────────────────────────────────────────────────

class LeadSyncTests(ReceiverTestBase):
    def test_dedicated_accepts_own_and_denies_inconsistent(self):
        dedicate(self.instance, self.business)
        self.assertEqual(self.put(self.payload()).status_code, 201)
        AgentInstance.objects.filter(pk=self.instance.pk).update(dedicated_business=None)
        other = make_business(f'biz-{uuid.uuid4().hex[:8]}')
        make_channel(self.instance, other, phone_number_id=OTHER_PHONE)
        force_dedication(self.instance, self.business)
        response = self.put(self.payload(business_id=other.pk, phone_number_id=OTHER_PHONE))
        self.assertError(response, 403, 'channel_disabled')
        self.assertFalse(Lead.objects.filter(business=other).exists())


# ── Contexto de turnos ───────────────────────────────────────────────────────

class AppointmentContextTests(ProposalReceiverTestBase):
    def context(self):
        path = lead_path(self.base_payload['external_lead_id']) + 'appointment-context/'
        headers = sign_headers(path=path, body=b'', key_id=self.credential.key_id, method='GET')
        return self.client.get(path, **headers)

    def test_dedicated_and_inconsistent(self):
        dedicate(self.instance, self.business)
        self.assertEqual(self.context().status_code, 200)
        force_dedication(self.instance, make_business(f'biz-{uuid.uuid4().hex[:8]}'))
        self.assertError(self.context(), 403, 'channel_disabled')


# ── Autorización de IA (cupo) ────────────────────────────────────────────────

AI_PATH = '/api/internal/appointments/ai-usage/authorize/'


@override_settings(AI_USAGE_METERING_ENABLED=True, AGENT_INTEGRATION_ENABLED=True, AGENT_SECRET_ENCRYPTION_KEY=TEST_KEY)
class AIUsageAuthorizationTests(AIUsagePolicyFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.state.external_conversation_id = 'wac1_' + 'b' * 32
        self.state.save(update_fields=['external_conversation_id'])
        self.instance = self.channel.agent_instance
        self.credential = make_credential(self.instance, key_id=uuid.uuid4().hex)
        self.client = APIClient()

    def post(self):
        body = encode({
            'external_conversation_id': self.state.external_conversation_id,
            'interaction_id': str(self.event_id), 'occurred_at': AT.isoformat(),
        })
        headers = sign_headers(path=AI_PATH, body=body, key_id=self.credential.key_id, secret=SECRET, method='POST')
        with patch('apps.appointments.services.ai_usage_authorization.timezone.now', return_value=AT):
            return self.client.generic('POST', AI_PATH, data=body, content_type='application/json', **headers)

    def test_dedicated_to_its_business_is_allowed(self):
        dedicate(self.instance, self.business)
        response = self.post()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()['allowed'])

    def test_inconsistent_dedication_blocks_without_usage(self):
        force_dedication(self.instance, make_business(f'biz-{uuid.uuid4().hex[:8]}'))
        response = self.post()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {'allowed': False, 'reason': 'unsafe_conversation_context'})
        self.assertEqual(AppointmentAIUsageAuthorization.objects.count(), 0)


# ── Telemetría de IA ─────────────────────────────────────────────────────────

@override_settings(**telemetry_02e4a.SETTINGS)
class AITelemetryTests(telemetry_02e4a._TelemetryBase, TestCase):
    def test_dedicated_records_own_and_denies_inconsistent(self):
        dedicate(self.instance, self.biz)
        self.assertEqual(self.post(self.event()).status_code, 201)
        AgentInstance.objects.filter(pk=self.instance.pk).update(dedicated_business=None)
        other_channel = self.channel_for(self.instance, make_business(f'biz-{uuid.uuid4().hex[:8]}'))
        force_dedication(self.instance, self.biz)
        response = self.post(self.event(other_channel))
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.json()['error']['code'], 'channel_not_authorized')
        self.assertFalse(AgentAIExecution.objects.filter(channel=other_channel).exists())


# ── Vinculación asistida ─────────────────────────────────────────────────────

class AssistedLinkTests(link_10b2._Base):
    def test_dedicated_to_another_business_rejects_before_meta(self):
        dedicate(self.instance, make_business(f'biz-{uuid.uuid4().hex[:8]}'))
        session = link_10b2.graph()
        self.assertCode(scope.BUSINESS_MISMATCH, session=session)
        self.assertEqual(session.calls, [])
        self.assertNothingWritten()

    def test_dedicated_to_the_same_business_links(self):
        dedicate(self.instance, self.business)
        result = self.link()
        self.assertEqual(result.outcome, wl.OUTCOME_LINKED)
        self.assertEqual((result.channel.business_id, result.channel.agent_instance_id),
                         (self.business.pk, self.instance.pk))

    def test_dedication_during_meta_verification_is_rechecked_under_lock(self):
        other = make_business(f'biz-{uuid.uuid4().hex[:8]}')
        real = wl.verify_whatsapp_resources

        def verify_then_dedicate(**kwargs):
            result = real(**kwargs)
            dedicate(self.instance, other)  # sin canales todavía: el servicio lo permite
            return result

        with mock.patch.object(wl, 'verify_whatsapp_resources', side_effect=verify_then_dedicate):
            self.assertCode(scope.BUSINESS_MISMATCH)
        self.assertNothingWritten()

    def test_shared_instance_keeps_linking_any_business(self):
        self.assertEqual(self.link().outcome, wl.OUTCOME_LINKED)


# ── provision_agent ──────────────────────────────────────────────────────────

@override_settings(AGENT_SECRET_ENCRYPTION_KEY=TEST_KEY)
class ProvisionCommandTests(TestCase):
    def setUp(self):
        self.business = make_business(f'prov-{uuid.uuid4().hex[:6]}')
        self.other = make_business(f'prov-{uuid.uuid4().hex[:6]}')

    def run_cmd(self, *args):
        out = io.StringIO()
        environ = {k: v for k, v in os.environ.items() if k != SECRET_ENV}
        with mock.patch.dict(os.environ, environ, clear=True):
            call_command('provision_agent', *args, stdout=out)
        return out.getvalue()

    def instance(self):
        return AgentInstance.objects.get(external_id='dedicated-dev')

    def test_create_dedicated_then_channel_of_its_business(self):
        out = self.run_cmd('--external-id', 'dedicated-dev', '--dedicated-business-id', str(self.business.pk))
        self.assertIn(f'dedicada al negocio {self.business.pk}', out)
        self.run_cmd('--external-id', 'dedicated-dev', '--business-id', str(self.business.pk),
                     '--phone-number-id', '1234567890')
        self.assertTrue(AgentChannel.objects.filter(agent_instance=self.instance(), business=self.business).exists())

    def test_channel_of_another_business_is_rejected(self):
        self.run_cmd('--external-id', 'dedicated-dev', '--dedicated-business-id', str(self.business.pk))
        with self.assertRaisesMessage(CommandError, scope.BUSINESS_MISMATCH):
            self.run_cmd('--external-id', 'dedicated-dev', '--business-id', str(self.other.pk),
                         '--phone-number-id', '1234567890')
        self.assertFalse(AgentChannel.objects.exists())

    def test_dedication_and_foreign_channel_in_one_run_is_rejected_atomically(self):
        with self.assertRaisesMessage(CommandError, scope.BUSINESS_MISMATCH):
            self.run_cmd('--external-id', 'dedicated-dev', '--dedicated-business-id', str(self.business.pk),
                         '--business-id', str(self.other.pk), '--phone-number-id', '1234567890')
        self.assertFalse(AgentInstance.objects.filter(external_id='dedicated-dev').exists())

    def test_dedicating_instance_with_foreign_channels_is_rejected(self):
        instance = make_instance('dedicated-dev')
        make_channel(instance, self.other)
        with self.assertRaisesMessage(CommandError, scope.SCOPE_CONFLICT):
            self.run_cmd('--external-id', 'dedicated-dev', '--dedicated-business-id', str(self.business.pk))
        self.assertIsNone(self.instance().dedicated_business_id)

    def test_existing_inconsistent_channel_is_not_reused(self):
        instance = make_instance('dedicated-dev')
        make_channel(instance, self.other)
        force_dedication(instance, self.business)
        with self.assertRaisesMessage(CommandError, scope.BUSINESS_MISMATCH):
            self.run_cmd('--external-id', 'dedicated-dev', '--business-id', str(self.other.pk),
                         '--phone-number-id', '1234567890')

    def test_shared_instance_flag_and_mutual_exclusion(self):
        self.run_cmd('--external-id', 'dedicated-dev', '--dedicated-business-id', str(self.business.pk))
        out = self.run_cmd('--external-id', 'dedicated-dev', '--shared-instance')
        self.assertIn('(compartida)', out)
        self.assertIsNone(self.instance().dedicated_business_id)
        with self.assertRaises(CommandError):
            self.run_cmd('--external-id', 'dedicated-dev', '--shared-instance',
                         '--dedicated-business-id', str(self.business.pk))

    def test_unknown_dedicated_business(self):
        with self.assertRaisesMessage(CommandError, 'no existe'):
            self.run_cmd('--external-id', 'dedicated-dev', '--dedicated-business-id', '999999999')


# ── Suspensión (vuelta atrás que falla cerrada) ──────────────────────────────

class SuspensionCredentialTests(credential_04c._Base):
    """Lo que respeta también una imagen sin `dedicated_business`: instancia
    deshabilitada y credenciales revocadas cortan la autenticación misma."""

    def test_suspend_cuts_authentication_and_resume_needs_new_credential(self):
        dedicate(self.instance, self.business)
        self.ok(self.get())
        instance, revoked = scope.suspend_instance(instance_id=self.instance.pk)
        self.assertFalse(instance.is_enabled)
        self.assertEqual(revoked, 1)
        self.credential.refresh_from_db()
        self.assertEqual(self.credential.status, AgentCredential.Status.REVOKED)
        self.assertEqual(self.get().status_code, 401)
        # Rehabilitar no revive la credencial revocada.
        scope.resume_instance(instance_id=self.instance.pk)
        self.assertEqual(self.get().status_code, 401)
        fresh = make_credential(self.instance, key_id=f'key-{uuid.uuid4().hex[:8]}')
        self.assertEqual(self.ok(self.get(credential=fresh))['business_id'], self.business.pk)

    def test_suspend_is_idempotent(self):
        scope.suspend_instance(instance_id=self.instance.pk)
        self.assertEqual(scope.suspend_instance(instance_id=self.instance.pk)[1], 0)


class SuspensionScopeTests(TestCase):
    def setUp(self):
        self.business = make_business(f'biz-{uuid.uuid4().hex[:8]}')
        self.other = make_business(f'biz-{uuid.uuid4().hex[:8]}')
        self.instance = make_instance(f'agent-{uuid.uuid4().hex[:8]}')

    def test_resume_rejects_dedicated_with_foreign_channel(self):
        # Lo que dejaría una imagen anterior que no respetó la dedicación.
        make_channel(self.instance, self.other, phone_number_id=OTHER_PHONE, is_active=False)
        force_dedication(self.instance, self.business)
        scope.suspend_instance(instance_id=self.instance.pk)
        with self.assertRaises(scope.AgentInstanceScopeError) as ctx:
            scope.resume_instance(instance_id=self.instance.pk)
        self.assertEqual(ctx.exception.code, scope.INSTANCE_INCONSISTENT)
        self.instance.refresh_from_db()
        self.assertFalse(self.instance.is_enabled)

    def test_resume_consistent_dedicated_and_shared(self):
        make_channel(self.instance, self.business)
        dedicate(self.instance, self.business)
        scope.suspend_instance(instance_id=self.instance.pk)
        self.assertTrue(scope.resume_instance(instance_id=self.instance.pk).is_enabled)
        shared = make_instance(f'shared-{uuid.uuid4().hex[:8]}')
        make_channel(shared, self.other, phone_number_id=OTHER_PHONE)
        scope.suspend_instance(instance_id=shared.pk)
        self.assertTrue(scope.resume_instance(instance_id=shared.pk).is_enabled)

    def test_admin_cannot_reenable_dedicated(self):
        from django.contrib.admin.sites import site
        instance, _ = dedicate(self.instance, self.business)
        admin_obj = site._registry[AgentInstance]
        self.assertIn('is_enabled', admin_obj.get_readonly_fields(None, instance))
        shared = make_instance(f'shared-{uuid.uuid4().hex[:8]}')
        self.assertNotIn('is_enabled', admin_obj.get_readonly_fields(None, shared))


@override_settings(AGENT_SECRET_ENCRYPTION_KEY=TEST_KEY)
class SuspensionCommandTests(TestCase):
    def setUp(self):
        self.business = make_business(f'prov-{uuid.uuid4().hex[:6]}')
        self.instance = make_instance('dedicated-dev')
        make_credential(self.instance, key_id='k-old')
        dedicate(self.instance, self.business)

    run_cmd = ProvisionCommandTests.run_cmd

    def test_suspend_and_resume(self):
        out = self.run_cmd('--external-id', 'dedicated-dev', '--suspend-instance')
        self.assertIn('SUSPENDIDA', out)
        self.assertIn('1 credencial(es) revocada(s)', out)
        self.instance.refresh_from_db()
        self.assertFalse(self.instance.is_enabled)
        out = self.run_cmd('--external-id', 'dedicated-dev', '--resume-instance')
        self.assertIn('rehabilitada', out)
        self.assertIn('Sin credencial activa', out)

    def test_options_are_exclusive(self):
        with self.assertRaises(CommandError):
            self.run_cmd('--external-id', 'dedicated-dev', '--suspend-instance', '--resume-instance')
        with self.assertRaisesMessage(CommandError, 'van solo con --external-id'):
            self.run_cmd('--external-id', 'dedicated-dev', '--suspend-instance', '--key-id', 'k2')
        with self.assertRaisesMessage(CommandError, 'no existe'):
            self.run_cmd('--external-id', 'missing-dev', '--resume-instance')


# ── Carreras reales (dos conexiones) ─────────────────────────────────────────

class ScopeRaceTests(TransactionTestCase):
    """Dedicar y crear/reasignar canales sobre la misma instancia se serializan
    por el lock de la fila de la instancia: el segundo espera y ve al primero."""

    available_apps = list(settings.INSTALLED_APPS)

    def setUp(self):
        self.business = make_business(f'race-{uuid.uuid4().hex[:6]}')
        self.other = make_business(f'race-{uuid.uuid4().hex[:6]}')
        self.instance = make_instance(f'race-{uuid.uuid4().hex[:8]}')

    def _in_thread(self, fn):
        result = {}

        def run():
            try:
                result['value'] = fn()
            except Exception as exc:  # noqa: BLE001 — se inspecciona en el test
                result['error'] = exc
            finally:
                connection.close()

        thread = threading.Thread(target=run)
        thread.start()
        return thread, result

    def _assert_blocked(self, thread):
        thread.join(timeout=0.5)
        self.assertTrue(thread.is_alive(), 'la segunda transacción debía esperar el lock de la instancia')

    def test_dedication_waits_for_concurrent_foreign_channel(self):
        with transaction.atomic():
            make_channel(self.instance, self.other, phone_number_id=OTHER_PHONE)  # bloquea la instancia
            thread, result = self._in_thread(lambda: dedicate(self.instance, self.business))
            self._assert_blocked(thread)
        thread.join(timeout=10)
        self.assertIsInstance(result.get('error'), scope.AgentInstanceScopeError)
        self.assertEqual(result['error'].code, scope.SCOPE_CONFLICT)
        self.assertIsNone(AgentInstance.objects.get(pk=self.instance.pk).dedicated_business_id)

    def test_foreign_channel_waits_for_concurrent_dedication(self):
        with transaction.atomic():
            dedicate(self.instance, self.business)  # bloquea la instancia hasta el commit
            thread, result = self._in_thread(
                lambda: make_channel(self.instance, self.other, phone_number_id=OTHER_PHONE),
            )
            self._assert_blocked(thread)
        thread.join(timeout=10)
        self.assertIsInstance(result.get('error'), ValidationError)
        self.assertFalse(AgentChannel.objects.filter(agent_instance=self.instance).exists())

    def test_reassignment_waits_for_concurrent_dedication(self):
        shared = make_instance(f'race-{uuid.uuid4().hex[:8]}')
        channel = make_channel(shared, self.other, phone_number_id=OTHER_PHONE)

        def move():
            channel.agent_instance = self.instance
            channel.save(update_fields=['agent_instance'])

        with transaction.atomic():
            dedicate(self.instance, self.business)
            thread, result = self._in_thread(move)
            self._assert_blocked(thread)
        thread.join(timeout=10)
        self.assertIsInstance(result.get('error'), ValidationError)
        self.assertEqual(AgentChannel.objects.get(pk=channel.pk).agent_instance_id, shared.pk)


# ── Corrección de un canal ajeno (reasignación trazable) ─────────────────────

class ReassignChannelTests(TestCase):
    """Desactivar un canal ajeno no alcanza (la validación cuenta los
    históricos): se mueve, desactivado, a una instancia de su negocio, con
    auditoría, sin borrar historia ni volver compartida la dedicada."""

    def setUp(self):
        from apps.billing.tests.test_reception_service_02b import _superadmin
        self.actor = _superadmin()
        self.business = make_business(f'biz-{uuid.uuid4().hex[:8]}')
        self.other = make_business(f'biz-{uuid.uuid4().hex[:8]}')
        self.instance = make_instance(f'agent-{uuid.uuid4().hex[:8]}')
        self.other_instance = make_instance(f'other-{uuid.uuid4().hex[:8]}')
        # Lo que dejaría una imagen sin aislamiento: canal ajeno en la dedicada.
        self.foreign = make_channel(self.instance, self.other, phone_number_id=OTHER_PHONE)
        force_dedication(self.instance, self.business)
        scope.suspend_instance(instance_id=self.instance.pk)

    def deactivate(self):
        self.foreign.is_active, self.foreign.deactivated_at = False, timezone.now()
        self.foreign.save(update_fields=['is_active', 'deactivated_at'])

    def reassign(self, **kw):
        return scope.reassign_channel(
            channel_id=self.foreign.pk, target_instance_id=kw.pop('target', self.other_instance).pk,
            actor=kw.pop('actor', self.actor), reason=kw.pop('reason', 'canal ajeno de una imagen sin aislamiento'),
        )

    def test_deactivating_is_not_enough(self):
        self.deactivate()
        with self.assertRaises(scope.AgentInstanceScopeError) as ctx:
            scope.resume_instance(instance_id=self.instance.pk)
        self.assertEqual(ctx.exception.code, scope.INSTANCE_INCONSISTENT)

    def test_reassign_unblocks_resume_keeps_history_and_dedication(self):
        from apps.accounts.models import AccessAuditLog
        self.deactivate()
        state = make_state(Lead.objects.create(business=self.other), self.foreign)
        channel = self.reassign()
        self.assertEqual(channel.pk, self.foreign.pk)
        self.assertEqual(channel.agent_instance_id, self.other_instance.pk)
        self.assertFalse(channel.is_active)
        state.refresh_from_db()  # la historia sigue en el mismo canal y conserva la instancia que la procesó
        self.assertEqual((state.channel_id, state.agent_instance_id), (channel.pk, self.instance.pk))
        audit = AccessAuditLog.objects.get(action=scope.CHANNEL_REASSIGNED_ACTION, entity_id=str(channel.pk))
        self.assertEqual(audit.business_id, self.other.pk)
        self.assertEqual(audit.details['from_instance'], self.instance.external_id)
        self.assertEqual(audit.details['to_instance'], self.other_instance.external_id)
        self.assertEqual(audit.details['from_dedicated_business_id'], self.business.pk)
        instance = scope.resume_instance(instance_id=self.instance.pk)
        self.assertTrue(instance.is_enabled)
        self.assertEqual(instance.dedicated_business_id, self.business.pk)  # sigue dedicada

    def test_active_channel_is_rejected(self):
        with self.assertRaises(scope.AgentInstanceScopeError) as ctx:
            self.reassign()
        self.assertEqual(ctx.exception.code, scope.CHANNEL_ACTIVE)

    def test_target_must_serve_the_channel_business(self):
        self.deactivate()
        third = make_business(f'biz-{uuid.uuid4().hex[:8]}')
        dedicate(self.other_instance, third)
        with self.assertRaises(scope.AgentInstanceScopeError) as ctx:
            self.reassign()
        self.assertEqual(ctx.exception.code, scope.BUSINESS_MISMATCH)
        own = make_instance(f'own-{uuid.uuid4().hex[:8]}')
        dedicate(own, self.other)
        self.assertEqual(self.reassign(target=own).agent_instance_id, own.pk)  # dedicada a su negocio: sí

    def test_requires_platform_actor_and_reason(self):
        from apps.leads.services.whatsapp_authorizations import WhatsAppAuthorizationError
        self.deactivate()
        plain = get_user_model().objects.create_user(username=f'u-{uuid.uuid4().hex[:8]}', email=f'{uuid.uuid4().hex[:8]}@x.test')
        with self.assertRaises(WhatsAppAuthorizationError):
            self.reassign(actor=plain)
        with self.assertRaises(ValueError):
            self.reassign(reason='  ')
        self.assertEqual(AgentChannel.objects.get(pk=self.foreign.pk).agent_instance_id, self.instance.pk)

    def test_command(self):
        self.deactivate()
        args = ['--reassign-channel', str(self.foreign.pk), '--to-instance', self.other_instance.external_id,
                '--reason', 'corrección', '--actor-email', self.actor.email]
        out = io.StringIO()
        call_command('provision_agent', *args, stdout=out)
        self.assertIn('auditado', out.getvalue())
        with self.assertRaisesMessage(CommandError, '--to-instance, --reason'):
            call_command('provision_agent', '--reassign-channel', str(self.foreign.pk), stdout=io.StringIO())
