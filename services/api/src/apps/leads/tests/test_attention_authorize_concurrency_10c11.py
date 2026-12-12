"""PROD-10C1.1 — Concurrencia entre la autorización IA y la pausa/habilitación.

Transacciones reales en PostgreSQL con hilos. El PATCH de atención bloquea la
config y después inserta su auditoría (FK a Business ⇒ FOR KEY SHARE). Antes
de 10C1.1 `authorize_ai_interaction` tenía el Business FOR UPDATE mientras
esperaba la config: deadlock.
"""
from __future__ import annotations

import threading
import time
import uuid
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.appointments.models import (
    AppointmentAIUsageAuthorization, AppointmentAIUsageCharge, AppointmentAIUsageSession,
)
from apps.appointments.services import ai_usage_authorization as authz
from apps.appointments.services.ai_usage import AIUsageHardCapReached, AIUsageUnavailable
from apps.billing.models import SubscriptionV2
from apps.billing.tests.test_reception_ai_consumption_02e2a import AI_SETTINGS, _Base as _AIBase
from apps.billing.tests.test_reception_service_02b import _business, _superadmin
from apps.leads.models import ReceptionistConfig
from apps.leads.services import receptionist_config as rc

FIELD = 'automatic_attention_enabled'
HOLD = 0.6  # lo que el primero retiene sus locks: el segundo llega a bloquearse


@override_settings(**AI_SETTINGS)
class AuthorizeVsAttentionTests(_AIBase, TransactionTestCase):
    available_apps = list(settings.INSTALLED_APPS)

    def setUp(self):
        super().setUp()
        self.actor = _superadmin()
        self.biz = _business()
        self.reception(self.biz)
        self.conversation, _, self.instance = self.agent(self.biz)  # deja la atención habilitada
        self.occurred = timezone.now() - timedelta(minutes=1)  # fijo: un replay exige el mismo instante

    # ── helpers ──
    def set_attention(self, value: bool):
        config = ReceptionistConfig.objects.get(business=self.biz)
        rc.update_receptionist_config(
            self.biz, {'expected_version': config.version, FIELD: value}, actor=self.actor,
            source=rc.SOURCE_PLATFORM_ADMIN,
        )
        return 'paused' if not value else 'enabled'

    def authorize(self, conversation=None, interaction=None, instance=None):
        try:
            _, _, created, _ = authz.authorize_ai_interaction(
                agent_instance=instance or self.instance, conversation_id=conversation or self.conversation,
                interaction_id=interaction or uuid.uuid4(), occurred_at=self.occurred,
            )
            return 'allowed_new' if created else 'allowed'
        except AIUsageHardCapReached:
            return 'hard_cap_reached'
        except AIUsageUnavailable as exc:
            return exc.reason if exc.reason != 'usage_unavailable' else f'usage_unavailable: {exc}'

    def ledger(self):
        return tuple(
            model.objects.filter(business=self.biz).count()
            for model in (AppointmentAIUsageSession, AppointmentAIUsageAuthorization, AppointmentAIUsageCharge)
        )

    def race(self, first, second, *, slow_target, slow_attr):
        """`first` se frena dentro de su transacción (con sus locks); recién ahí arranca `second`."""
        results, holding = {}, threading.Event()
        real = getattr(slow_target, slow_attr)

        def slow(*args, **kwargs):
            holding.set()
            time.sleep(HOLD)
            return real(*args, **kwargs)

        def worker(name, call):
            try:
                results[name] = call()
            except Exception as exc:  # p. ej. OperationalError('deadlock detected'): visible en el assert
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

    # ── pausa ──
    def test_pause_first_rejects_the_authorization_without_consumption(self):
        """El escenario del deadlock: la pausa tiene la config y espera el Business para auditar."""
        results = self.race(lambda: self.set_attention(False), self.authorize, slow_target=rc, slow_attr='_audit')
        self.assertEqual(results, {'first': 'paused', 'second': 'automatic_attention_disabled'})
        self.assertEqual(self.ledger(), (0, 0, 0))

    def test_authorization_first_is_kept_and_the_pause_completes_after(self):
        results = self.race(
            self.authorize, lambda: self.set_attention(False),
            slow_target=authz, slow_attr='get_or_create_ai_usage_session',
        )
        self.assertEqual(results, {'first': 'allowed_new', 'second': 'paused'})
        self.assertEqual(self.ledger(), (1, 1, 1))
        self.assertFalse(ReceptionistConfig.objects.get(business=self.biz).automatic_attention_enabled)
        self.assertEqual(self.authorize(), 'automatic_attention_disabled')  # lo posterior ya ve la pausa
        self.assertEqual(self.ledger(), (1, 1, 1))

    # ── habilitación ──
    def test_enable_first_lets_the_authorization_through(self):
        self.set_attention(False)
        results = self.race(lambda: self.set_attention(True), self.authorize, slow_target=rc, slow_attr='_audit')
        self.assertEqual(results, {'first': 'enabled', 'second': 'allowed_new'})
        self.assertEqual(self.ledger(), (1, 1, 1))

    def test_paused_authorization_first_then_enable(self):
        self.set_attention(False)
        results = self.race(
            self.authorize, lambda: self.set_attention(True), slow_target=authz, slow_attr='get_ai_usage_and_source',
        )
        self.assertEqual(results, {'first': 'automatic_attention_disabled', 'second': 'enabled'})
        self.assertEqual(self.ledger(), (0, 0, 0))

    # ── serialización del motor ──
    def test_concurrent_replays_do_not_duplicate(self):
        interaction = uuid.uuid4()
        results = self.race(
            lambda: self.authorize(interaction=interaction), lambda: self.authorize(interaction=interaction),
            slow_target=authz, slow_attr='get_or_create_ai_usage_session',
        )
        self.assertEqual(sorted(results.values()), ['allowed', 'allowed_new'])
        self.assertEqual(self.ledger(), (1, 1, 1))

    def test_hard_cap_holds_under_concurrency(self):
        subscription = SubscriptionV2.objects.get(business=self.biz, service_type='reception')
        self.seed(subscription, 299)  # queda un solo cupo (reception_300, sin excedente)
        other_conversation, _, other_instance = self.agent(self.biz)
        results = self.race(
            self.authorize, lambda: self.authorize(conversation=other_conversation, instance=other_instance),
            slow_target=authz, slow_attr='get_or_create_ai_usage_session',
        )
        self.assertEqual(sorted(results.values()), ['allowed_new', 'hard_cap_reached'])
        self.assertEqual(AppointmentAIUsageSession.objects.filter(business=self.biz).count(), 300)
