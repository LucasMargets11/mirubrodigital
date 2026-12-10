"""Orden de bloqueos de `authorize_ai_interaction` frente a escrituras concurrentes del agente.

La autorización toma Business (FOR NO KEY UPDATE) y el canal, y después el motor
de cupo vuelve a bloquear Business con FOR UPDATE. Una escritura concurrente que
referencia al negocio y al canal (alta de consulta: Lead + LeadAgentState)
verifica sus claves foráneas al confirmar: FOR KEY SHARE sobre Business y luego
sobre el canal. Si el canal estuviera bloqueado con FOR UPDATE, esa verificación
esperaría a la autorización mientras la autorización espera su KEY SHARE sobre
Business: deadlock (PostgreSQL aborta una de las dos).
"""
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.conf import settings
from django.db import connection, connections, transaction
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature

from apps.appointments.models import AppointmentAIUsageAuthorization, AppointmentAIUsageSession
from apps.appointments.services import ai_usage_authorization
from apps.appointments.services.ai_usage_authorization import authorize_ai_interaction
from apps.appointments.tests.test_ai_usage_s8a import AT
from apps.appointments.tests.test_ai_usage_s8b import AIUsagePolicyFixture
from apps.leads.models import AgentChannel, Lead, LeadAgentState
from apps.leads.tests.factories import make_state

WAIT = 15


@skipUnlessDBFeature('has_select_for_update')
@override_settings(AI_USAGE_METERING_ENABLED=True)
class AuthorizeLockOrderTests(AIUsagePolicyFixture, TransactionTestCase):
    available_apps = list(settings.INSTALLED_APPS)

    def setUp(self):
        super().setUp()
        self.state.external_conversation_id = 'wac1_' + 'b' * 32
        self.state.save(update_fields=['external_conversation_id'])

    def _authorize_paused(self, locked, release):
        """Autoriza, pero se detiene con Business y canal tomados, antes del FOR UPDATE del cupo."""
        original = ai_usage_authorization.get_ai_usage_and_source

        def gated(*args, **kwargs):
            locked.set()
            assert release.wait(WAIT), 'la prueba no liberó la autorización'
            return original(*args, **kwargs)

        def run():
            connections.close_all()
            try:
                with patch.object(ai_usage_authorization, 'get_ai_usage_and_source', gated), \
                        patch.object(ai_usage_authorization.timezone, 'now', return_value=AT):
                    authorize_ai_interaction(
                        agent_instance=self.channel.agent_instance,
                        conversation_id=self.state.external_conversation_id,
                        interaction_id=uuid.uuid4(), occurred_at=AT,
                    )
                return 'authorized'
            finally:
                connections.close_all()
        return run

    def _blocked_backends(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            return cursor.fetchone()[0]

    def _wait_blocked_or_done(self, future):
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            if future.done() or self._blocked_backends():
                return
            time.sleep(0.05)
        self.fail('la escritura concurrente ni terminó ni quedó esperando un bloqueo')

    def test_concurrent_lead_write_does_not_deadlock_with_authorization(self):
        locked, release = threading.Event(), threading.Event()

        def create_lead():
            connections.close_all()
            try:
                with transaction.atomic():
                    # Mismo orden que el alta de una consulta: primero la fila
                    # con FK al negocio, después la que referencia al canal.
                    lead = Lead.objects.create(business=self.business, source='whatsapp_agent')
                    make_state(lead, self.channel)
                return 'created'
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            auth = pool.submit(self._authorize_paused(locked, release))
            self.assertTrue(locked.wait(WAIT))
            writer = pool.submit(create_lead)
            self._wait_blocked_or_done(writer)
            release.set()
            results = {'authorize': auth.exception(timeout=WAIT * 2), 'lead': writer.exception(timeout=WAIT * 2)}

        self.assertEqual(results, {'authorize': None, 'lead': None})
        self.assertEqual(LeadAgentState.objects.filter(channel=self.channel).count(), 2)
        self.assertEqual(AppointmentAIUsageAuthorization.objects.count(), 1)
        self.assertEqual(AppointmentAIUsageSession.objects.count(), 1)

    def test_channel_deactivation_still_waits_for_authorization(self):
        """La garantía se conserva: desactivar el canal sigue serializado con la autorización."""
        locked, release = threading.Event(), threading.Event()

        def deactivate():
            connections.close_all()
            try:
                with transaction.atomic():
                    AgentChannel.objects.filter(pk=self.channel.pk).update(is_active=False)
                # Solo pudo tomar la fila después de que la autorización confirmó.
                return release.is_set()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            auth = pool.submit(self._authorize_paused(locked, release))
            self.assertTrue(locked.wait(WAIT))
            deactivation = pool.submit(deactivate)
            self._wait_blocked_or_done(deactivation)
            self.assertFalse(deactivation.done(), 'la desactivación no esperó a la autorización')
            release.set()
            self.assertEqual(auth.result(timeout=WAIT * 2), 'authorized')
            self.assertTrue(deactivation.result(timeout=WAIT * 2))

        self.assertFalse(AgentChannel.objects.get(pk=self.channel.pk).is_active)
        self.assertEqual(AppointmentAIUsageAuthorization.objects.count(), 1)
