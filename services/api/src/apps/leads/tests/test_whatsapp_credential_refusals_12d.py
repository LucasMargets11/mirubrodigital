"""PROD-12D — Rechazos de credencial WhatsApp: diagnóstico y visibilidad.

Cuando Mi Rubro niega al agente la credencial de un canal activo de su
instancia, lo registra (auditoría existente, actor de sistema, deduplicado) y
Platform Admin lo muestra junto con si la conexión requiere intervención.
Sin llamadas a Meta, sin descifrar en la lectura y sin datos del paciente.
"""
from __future__ import annotations

import datetime as dt
import uuid
from unittest import mock

from django.test import override_settings
from django.utils import timezone

from apps.accounts.models import AccessAuditLog
from apps.business.models import Business
from apps.leads.models import AgentChannel, WhatsAppAuthorization
from apps.leads.services import whatsapp_authorizations as wa

from .factories import TEST_KEY, make_business, make_channel, make_instance
from .test_admin_whatsapp_connections_08e1 import TOKEN as ADMIN_TOKEN
from .test_admin_whatsapp_connections_08e1 import _Base as AdminBase
from .test_agent_whatsapp_credential_04c import OTHER_PHONE, TOKEN, TOKEN_2
from .test_agent_whatsapp_credential_04c import _Base as AgentBase

ACTION = wa.CREDENTIAL_REFUSAL_ACTION


def refusals(**filters):
    return AccessAuditLog.objects.filter(action=ACTION, **filters).order_by('created_at', 'id')


class AgentRefusalRecordTests(AgentBase):
    def test_each_credential_refusal_is_recorded_once_without_secrets(self):
        cases = [
            ('whatsapp_authorization_expired', {'expires_at': timezone.now() - dt.timedelta(seconds=1)}),
            ('whatsapp_authorization_invalid', {'status': 'invalid', 'expires_at': None}),
            ('whatsapp_authorization_revoked', {'status': 'revoked', 'revoked_at': timezone.now()}),
        ]
        for code, changes in cases:
            with self.subTest(code=code):
                WhatsAppAuthorization.objects.filter(pk=self.authorization.pk).update(**changes)
                self.denied(self.get(), 403, code)
                row = refusals(details__code=code).get()
                self.assertIsNone(row.actor)
                self.assertEqual(row.actor_type, AccessAuditLog.ActorType.SYSTEM)
                self.assertEqual(row.business_id, self.business.pk)
                self.assertEqual((row.entity_type, row.entity_id), ('agent_channel', str(self.channel.pk)))
                self.assertEqual(row.details, {
                    'code': code, 'phone_number_id': self.PHONE_NUMBER_ID,
                    'authorization_id': str(self.authorization.pk), 'agent_instance_id': str(self.instance.pk),
                })
                stored = WhatsAppAuthorization.objects.get(pk=self.authorization.pk).encrypted_access_token
                for secret in (TOKEN, TOKEN[4:24], stored):
                    self.assertNotIn(secret, str(row.details))

    def test_missing_authorization_and_waba_are_recorded(self):
        legacy = make_channel(self.instance, self.business, phone_number_id=OTHER_PHONE)
        self.denied(self.get(OTHER_PHONE), 403, 'whatsapp_authorization_missing')
        AgentChannel.objects.filter(pk=legacy.pk).update(whatsapp_authorization=self.authorization)
        self.denied(self.get(OTHER_PHONE), 403, 'whatsapp_waba_missing')
        self.assertEqual(
            list(refusals(entity_id=str(legacy.pk)).values_list('details__code', flat=True)),
            ['whatsapp_authorization_missing', 'whatsapp_waba_missing'],
        )
        missing = refusals(details__code='whatsapp_authorization_missing').get()
        self.assertIsNone(missing.details['authorization_id'])

    def test_undecryptable_token_is_recorded_and_still_503(self):
        WhatsAppAuthorization.objects.filter(pk=self.authorization.pk).update(
            encrypted_access_token='gAAAAA' + 'x' * 80,
        )
        self.denied(self.get(), 503, 'unavailable')
        row = refusals().get()
        self.assertEqual(row.details['code'], wa.CREDENTIAL_UNDECRYPTABLE)
        self.assertNotIn('gAAAAA', str(row.details))

    def test_deduplicated_per_channel_and_code_within_the_window(self):
        wa.revoke_whatsapp_authorization(authorization_id=self.authorization.pk, actor=self.actor)
        for _ in range(4):
            self.denied(self.get(), 403, 'whatsapp_authorization_revoked')
        self.assertEqual(refusals().count(), 1)
        # Fuera de la ventana se registra de nuevo.
        refusals().update(created_at=timezone.now() - wa.CREDENTIAL_REFUSAL_DEDUP - dt.timedelta(seconds=1))
        self.denied(self.get(), 403, 'whatsapp_authorization_revoked')
        self.assertEqual(refusals().count(), 2)

    def test_identity_not_vouched_for_is_never_recorded(self):
        # Número desconocido, de otra instancia, canal inactivo, negocio suspendido.
        self.denied(self.get('9999999999'), 403, 'channel_disabled')
        foreign = make_instance(f'other-agent-{uuid.uuid4().hex[:8]}')
        foreign_channel = make_channel(
            foreign, make_business(f'biz-{uuid.uuid4().hex[:8]}'), phone_number_id=OTHER_PHONE,
        )
        self.authorize(foreign_channel, token=TOKEN_2)
        WhatsAppAuthorization.objects.filter(pk=foreign_channel.whatsapp_authorization_id).update(status='revoked')
        self.denied(self.get(OTHER_PHONE), 403, 'channel_disabled')
        Business.objects.filter(pk=self.business.pk).update(status='suspended')
        self.denied(self.get(), 403, 'business_inactive')
        Business.objects.filter(pk=self.business.pk).update(status='active')
        AgentChannel.objects.filter(pk=self.channel.pk).update(is_active=False, deactivated_at=timezone.now())
        self.denied(self.get(), 403, 'channel_disabled')
        self.assertEqual(refusals().count(), 0)

    def test_success_records_nothing(self):
        self.ok(self.get())
        self.assertEqual(refusals().count(), 0)

    def test_recording_failure_never_changes_the_answer(self):
        wa.revoke_whatsapp_authorization(authorization_id=self.authorization.pk, actor=self.actor)
        with mock.patch.object(AccessAuditLog.objects, 'create', side_effect=RuntimeError('db down')), \
                self.assertLogs('apps.leads', level='ERROR') as logs:
            self.denied(self.get(), 403, 'whatsapp_authorization_revoked')
        self.assertIn('agent_whatsapp_credential_refusal_not_recorded', '\n'.join(logs.output))
        self.assertNotIn('db down', '\n'.join(logs.output))
        self.assertEqual(refusals().count(), 0)

    def test_rotation_makes_the_next_request_succeed(self):
        WhatsAppAuthorization.objects.filter(pk=self.authorization.pk).update(
            expires_at=timezone.now() - dt.timedelta(seconds=1),
        )
        self.denied(self.get(), 403, 'whatsapp_authorization_expired')
        wa.rotate_whatsapp_authorization(
            authorization_id=self.authorization.pk, token=TOKEN_2, actor=self.actor,
            expires_at=timezone.now() + dt.timedelta(days=60),
        )
        self.assertEqual(self.ok(self.get())['access_token'], TOKEN_2)
        self.assertEqual(refusals().count(), 1)


@override_settings(AGENT_SECRET_ENCRYPTION_KEY=TEST_KEY)
class AdminVisibilityTests(AdminBase):
    def setUp(self):
        super().setUp()
        self.channel = make_channel(self.instance, self.business, phone_number_id='5491100700')
        self.authorization = self.authorize(self.channel)

    def refreshed(self):
        return AgentChannel.objects.select_related('whatsapp_authorization').get(pk=self.channel.pk)

    def row(self):
        return self.channels()['5491100700']

    def test_ready_channel_needs_no_intervention(self):
        row = self.row()
        self.assertIsNone(row['credential_refusals'])
        self.assertEqual(row['attention'], {'required': False, 'reasons': []})

    def test_revoked_with_agent_refusals(self):
        wa.revoke_whatsapp_authorization(authorization_id=self.authorization.pk, actor=self.actor)
        self.assertTrue(wa.record_credential_refusal(self.refreshed(), 'whatsapp_authorization_revoked'))
        row = self.row()
        self.assertEqual(row['local_status'], 'whatsapp_authorization_revoked')
        self.assertEqual(row['credential_refusals']['code'], 'whatsapp_authorization_revoked')
        self.assertIsNotNone(row['credential_refusals']['last_refused_at'])
        self.assertEqual(row['attention'], {
            'required': True, 'reasons': ['whatsapp_authorization_revoked', 'agent_requests_refused'],
        })

    def test_each_local_problem_is_its_own_reason(self):
        cases = [
            ({'expires_at': timezone.now() - dt.timedelta(seconds=1)}, 'whatsapp_authorization_expired'),
            ({'status': 'invalid', 'expires_at': None}, 'whatsapp_authorization_invalid'),
        ]
        for changes, code in cases:
            with self.subTest(code=code):
                WhatsAppAuthorization.objects.filter(pk=self.authorization.pk).update(**changes)
                self.assertEqual(self.row()['attention'], {'required': True, 'reasons': [code]})

    def test_rotation_clears_earlier_refusals(self):
        WhatsAppAuthorization.objects.filter(pk=self.authorization.pk).update(
            expires_at=timezone.now() - dt.timedelta(seconds=1),
        )
        wa.record_credential_refusal(self.refreshed(), 'whatsapp_authorization_expired')
        self.assertIsNotNone(self.row()['credential_refusals'])
        wa.rotate_whatsapp_authorization(authorization_id=self.authorization.pk, token=ADMIN_TOKEN, actor=self.actor)
        row = self.row()
        self.assertEqual(row['local_status'], 'credential_ready')
        self.assertIsNone(row['credential_refusals'])
        self.assertEqual(row['attention'], {'required': False, 'reasons': []})
        # La auditoría conserva el historial.
        self.assertEqual(refusals().count(), 1)

    def test_old_refusals_are_not_shown(self):
        wa.revoke_whatsapp_authorization(authorization_id=self.authorization.pk, actor=self.actor)
        wa.record_credential_refusal(self.refreshed(), 'whatsapp_authorization_revoked')
        refusals().update(created_at=timezone.now() - wa.CREDENTIAL_REFUSAL_LOOKBACK - dt.timedelta(minutes=1))
        WhatsAppAuthorization.objects.filter(pk=self.authorization.pk).update(
            updated_at=timezone.now() - wa.CREDENTIAL_REFUSAL_LOOKBACK - dt.timedelta(hours=1),
        )
        self.assertIsNone(self.row()['credential_refusals'])

    def test_rejected_meta_evidence_is_a_reason(self):
        channel = self.refreshed()
        AgentChannel.objects.filter(pk=channel.pk).update(meta_verification={
            'version': 1, 'result': 'rejected', 'authorization_id': str(self.authorization.pk),
            'waba_id': channel.waba_id, 'phone_number_id': channel.phone_number_id,
            'checked_at': timezone.now().isoformat(), 'code': 'phone_number_not_in_waba',
        })
        row = self.row()
        self.assertEqual(row['local_status'], 'credential_ready')
        self.assertEqual(row['meta_verification']['status'], 'rejected')
        self.assertEqual(row['attention'], {'required': True, 'reasons': ['meta_verification_rejected']})

    def test_expiring_soon_is_a_reason(self):
        WhatsAppAuthorization.objects.filter(pk=self.authorization.pk).update(
            expires_at=timezone.now() + dt.timedelta(days=3),
        )
        self.assertEqual(self.row()['attention'], {'required': True, 'reasons': ['authorization_expiring_soon']})
        WhatsAppAuthorization.objects.filter(pk=self.authorization.pk).update(
            expires_at=timezone.now() + dt.timedelta(days=30),
        )
        self.assertEqual(self.row()['attention'], {'required': False, 'reasons': []})

    def test_disabled_instance_is_a_reason(self):
        self.instance.is_enabled = False
        self.instance.disabled_at = timezone.now()
        self.instance.save(update_fields=['is_enabled', 'disabled_at'])
        self.assertEqual(self.row()['attention'], {'required': True, 'reasons': ['agent_instance_disabled']})

    def test_deactivated_channel_needs_no_intervention(self):
        wa.revoke_whatsapp_authorization(authorization_id=self.authorization.pk, actor=self.actor)
        wa.record_credential_refusal(self.refreshed(), 'whatsapp_authorization_revoked')
        AgentChannel.objects.filter(pk=self.channel.pk).update(is_active=False, deactivated_at=timezone.now())
        row = self.row()
        self.assertEqual(row['local_status'], 'channel_not_active')
        self.assertEqual(row['attention'], {'required': False, 'reasons': []})

    def test_refusals_of_another_business_are_never_shown(self):
        other = make_business(f'biz-{uuid.uuid4().hex[:8]}')
        other_channel = make_channel(self.instance, other, phone_number_id='5491100701')
        wa.record_credential_refusal(other_channel, 'whatsapp_authorization_missing')
        rows = self.channels()
        self.assertEqual(set(rows), {'5491100700'})
        self.assertIsNone(rows['5491100700']['credential_refusals'])

    def test_listing_reads_refusals_in_one_query_and_never_writes(self):
        second = make_channel(self.instance, self.business, phone_number_id='5491100702')
        wa.record_credential_refusal(second, 'whatsapp_authorization_missing')
        before = AccessAuditLog.objects.count()
        rows = self.channels()
        self.assertEqual(rows['5491100702']['credential_refusals']['code'], 'whatsapp_authorization_missing')
        self.assertIsNone(rows['5491100700']['credential_refusals'])
        self.assertEqual(AccessAuditLog.objects.count(), before)
