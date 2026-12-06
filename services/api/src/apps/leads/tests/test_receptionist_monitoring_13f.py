"""PROD-13F — Estado funcional del recepcionista para el monitor y alertas operativas."""
from __future__ import annotations

import datetime as dt
import io
import re
import uuid
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.accounts.models import AccessAuditLog
from apps.billing.tests.test_reception_service_02b import _business, _reception, _superadmin
from apps.leads.management.commands import receptionist_ops_alert as ops_alert
from apps.leads.models import AgentAIExecution, ReceptionistConfig, WhatsAppAuthorization
from apps.leads.services import receptionist_monitoring as mon
from apps.leads.services import whatsapp_authorizations as wa
from apps.notifications.models import EmailDelivery

from .factories import TEST_KEY, enable_reception_attention, make_channel, make_instance

TOKEN = 'EAAG' + 'TokenDeMonitoreoNoDebeAparecer' * 3
WABA = '908070605040'
WRITE_SQL = ('INSERT', 'UPDATE', 'DELETE')


@override_settings(AGENT_SECRET_ENCRYPTION_KEY=TEST_KEY, AI_USAGE_METERING_ENABLED=True)
class _Base(TestCase):
    def setUp(self):
        self.actor = _superadmin()
        self.instance = make_instance(f'mon-{uuid.uuid4().hex[:8]}')
        self.a, self.channel_a = self.reception_business('5491100000001')
        self.b, self.channel_b = self.reception_business('5491100000002')

    def reception_business(self, phone_number_id, *, attention=True):
        business = _business()
        _reception(business)
        channel = make_channel(self.instance, business, phone_number_id=phone_number_id)
        authorization = wa.create_whatsapp_authorization(
            token=TOKEN, actor=self.actor, owner_business=business,
            expires_at=timezone.now() + dt.timedelta(days=60),
        )
        wa.associate_channel(channel_id=channel.pk, authorization_id=authorization.pk, waba_id=WABA, actor=self.actor)
        if attention:
            enable_reception_attention(business)
        channel.refresh_from_db()
        return business, channel

    def keys(self, findings=None):
        findings = mon.evaluate_receptionist_health() if findings is None else findings
        return {f.key: f.severity for f in findings}

    def expire(self, channel, delta=dt.timedelta(days=-1)):
        WhatsAppAuthorization.objects.filter(pk=channel.whatsapp_authorization_id).update(
            expires_at=timezone.now() + delta,
        )

    def ai_execution(self, business, channel, error_code, minutes_ago=1):
        return AgentAIExecution.objects.create(
            event_id=uuid.uuid4(), business=business, agent_instance=self.instance, channel=channel,
            provider='openai', model='gpt-test', operation='response',
            status=AgentAIExecution.Status.FAILED, error_code=error_code,
            executed_at=timezone.now() - dt.timedelta(minutes=minutes_ago),
            payload_hash='a' * 64, request_id=uuid.uuid4(),
        )


class ChannelFindingsTests(_Base):

    def test_valid_credentials_produce_no_channel_findings(self):
        keys = self.keys()
        self.assertFalse([k for k in keys if k.startswith('channel.')], keys)

    def test_expired_credential_is_critical_only_for_its_business(self):
        self.expire(self.channel_b)
        keys = self.keys()
        self.assertEqual(keys.get(f'channel.whatsapp_authorization_expired.b{self.b.pk}'), mon.CRITICAL)
        self.assertFalse([k for k in keys if k.endswith(f'.b{self.a.pk}') and k.startswith('channel.')])

    def test_revoked_credential_is_critical(self):
        wa.revoke_whatsapp_authorization(authorization_id=self.channel_a.whatsapp_authorization_id, actor=self.actor)
        self.assertEqual(self.keys().get(f'channel.whatsapp_authorization_revoked.b{self.a.pk}'), mon.CRITICAL)

    def test_expiring_soon_is_a_warning(self):
        self.expire(self.channel_a, dt.timedelta(days=3))
        self.assertEqual(self.keys().get(f'channel.authorization_expiring_soon.b{self.a.pk}'), mon.WARNING)

    def test_refusals_to_the_agent_are_critical(self):
        wa.record_credential_refusal(self.channel_a, 'whatsapp_authorization_revoked')
        self.assertEqual(self.keys().get(f'channel.agent_requests_refused.b{self.a.pk}'), mon.CRITICAL)

    def test_deactivated_channel_is_not_an_incident(self):
        self.expire(self.channel_a)
        type(self.channel_a).objects.filter(pk=self.channel_a.pk).update(is_active=False, deactivated_at=timezone.now())
        keys = self.keys()
        self.assertFalse([k for k in keys if k.startswith('channel.') and k.endswith(f'.b{self.a.pk}')], keys)
        # habilitada sin canal activo: advertencia operativa, no incidente
        self.assertEqual(keys.get(f'attention.no_active_channel.b{self.a.pk}'), mon.WARNING)


class AttentionFindingsTests(_Base):

    def audit_attention(self, business, value, actor=None):
        AccessAuditLog.objects.create(
            action='RECEPTIONIST_CONFIG_UPDATED', actor=actor,
            actor_type=AccessAuditLog.ActorType.SYSTEM if actor is None else AccessAuditLog.ActorType.USER,
            business=business, entity_type='receptionist_config', entity_id=str(uuid.uuid4()),
            details={'automatic_attention': value},
        )

    def pause(self, business):
        ReceptionistConfig.objects.filter(business=business).update(automatic_attention_enabled=False)

    def test_admin_pause_is_commercial(self):
        self.pause(self.a)
        self.audit_attention(self.a, 'paused')
        keys = self.keys()
        self.assertEqual(keys.get(f'attention.disabled.b{self.a.pk}'), mon.COMMERCIAL)
        self.assertNotIn(f'attention.disabled.b{self.b.pk}', keys)

    def test_pause_by_draft_is_a_warning(self):
        self.pause(self.a)
        self.audit_attention(self.a, 'enabled')
        self.audit_attention(self.a, 'paused_by_draft')
        self.assertEqual(self.keys().get(f'attention.paused_by_draft.b{self.a.pk}'), mon.WARNING)

    def test_never_enabled_with_channel_is_commercial_and_without_channel_is_silent(self):
        biz, _ = self.reception_business('5491100000003', attention=False)
        bare = _business()
        _reception(bare)
        keys = self.keys()
        self.assertEqual(keys.get(f'attention.disabled.b{biz.pk}'), mon.COMMERCIAL)
        self.assertFalse([k for k in keys if k.endswith(f'.b{bare.pk}')])

    def test_exhausted_quota_is_commercial(self):
        from apps.billing.services import ai_usage_summary

        original = ai_usage_summary.summary_at

        def fake(business, now):
            return {'status': 'exhausted'} if business.pk == self.a.pk else original(business, now)

        with mock.patch.object(ai_usage_summary, 'summary_at', side_effect=fake):
            keys = self.keys()
        self.assertEqual(keys.get(f'usage.exhausted.b{self.a.pk}'), mon.COMMERCIAL)
        self.assertNotIn(f'usage.exhausted.b{self.b.pk}', keys)

    @override_settings(AI_USAGE_METERING_ENABLED=False)
    def test_metering_disabled_is_one_global_critical(self):
        findings = [f for f in mon.evaluate_receptionist_health() if f.key.startswith('usage.unavailable')]
        self.assertEqual([f.key for f in findings], ['usage.unavailable'])
        self.assertEqual(findings[0].severity, mon.CRITICAL)
        self.assertIn('2 comercio(s)', findings[0].message)


class AIFailureFindingsTests(_Base):

    def test_authentication_failure_is_critical_and_global(self):
        self.ai_execution(self.a, self.channel_a, 'authentication')
        keys = self.keys()
        self.assertEqual(keys.get('ai.authentication'), mon.CRITICAL)
        self.assertFalse([k for k in keys if k.startswith('ai.') and '.b' in k])

    def test_rate_limits_need_three_in_the_window(self):
        for _ in range(2):
            self.ai_execution(self.a, self.channel_a, 'rate_limited')
        self.ai_execution(self.b, self.channel_b, 'rate_limited', minutes_ago=45)  # fuera de la ventana
        self.assertNotIn('ai.rate_limited', self.keys())
        self.ai_execution(self.b, self.channel_b, 'rate_limited')
        self.assertEqual(self.keys().get('ai.rate_limited'), mon.WARNING)

    def test_transient_errors_need_five(self):
        for code in ('timeout', 'network', 'provider_unavailable', 'timeout'):
            self.ai_execution(self.a, self.channel_a, code)
        self.assertNotIn('ai.provider_errors', self.keys())
        self.ai_execution(self.a, self.channel_a, 'network')
        self.assertEqual(self.keys().get('ai.provider_errors'), mon.WARNING)


class PrivacyAndCommandTests(_Base):

    def test_findings_carry_no_personal_or_meta_data(self):
        self.expire(self.channel_a)
        wa.record_credential_refusal(self.channel_b, 'whatsapp_authorization_revoked')
        self.ai_execution(self.a, self.channel_a, 'authentication')
        findings = mon.evaluate_receptionist_health()
        self.assertTrue(findings)
        text = '\n'.join(f.tsv() for f in findings)
        for forbidden in (TOKEN, WABA, self.channel_a.phone_number_id, self.channel_b.phone_number_id,
                          self.a.name, str(self.channel_a.pk)):
            self.assertNotIn(forbidden, text)
        self.assertIsNone(re.search(r'\d{8,}', text))
        # Lo que el monitor genera pasa el filtro del emisor de alertas
        events = ops_alert.parse_events('\n'.join(f'new\t{f.tsv()}' for f in findings))
        self.assertFalse([e for e in events if e['key'] == 'monitor.alert_lines_rejected'], events)

    def test_command_is_read_only_and_prints_tsv(self):
        self.expire(self.channel_a)
        out = io.StringIO()
        with CaptureQueriesContext(connection) as queries:
            call_command('receptionist_monitor', stdout=out)
        self.assertFalse([q['sql'] for q in queries.captured_queries if q['sql'].lstrip().upper().startswith(WRITE_SQL)])
        lines = [line.split('\t') for line in out.getvalue().splitlines()]
        self.assertIn(['critical', f'channel.whatsapp_authorization_expired.b{self.a.pk}'], [l[:2] for l in lines])
        self.assertTrue(all(len(line) == 3 for line in lines))

    def test_command_reports_evaluation_failure_without_details(self):
        with mock.patch.object(mon, 'reception_business_ids', side_effect=RuntimeError('secreto 5491100000001')):
            with self.assertRaises(CommandError) as ctx:
                call_command('receptionist_monitor', stdout=io.StringIO())
        self.assertIn('RuntimeError', str(ctx.exception))
        self.assertNotIn('5491100000001', str(ctx.exception))


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_PROVIDER='django',
    EMAIL_TRANSACTIONAL_ENABLED=True, OPERATIONS_EMAIL='ops@example.test',
)
class OpsAlertCommandTests(TestCase):
    EVENTS = (
        'new\tcritical\tinfra.down.recepcionista\tservicio recepcionista no está corriendo (exited)\n'
        'recovered\twarning\tbackup.local_stale\tnormalizado: último backup local completo hace 8 h\n'
    )

    def run_command(self, text, *args):
        out = io.StringIO()
        with mock.patch('sys.stdin', io.StringIO(text)):
            call_command('receptionist_ops_alert', *args, stdout=out)
        return out.getvalue()

    def test_sends_one_audited_operations_email(self):
        self.run_command(self.EVENTS, '--host-label', 'prod')
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ['ops@example.test'])
        self.assertIn('[Recepcionista prod] CRÍTICO: 1 incidente(s), 1 recuperado(s)', message.subject)
        self.assertIn('INCIDENTE CRÍTICO', message.body)
        self.assertIn('Recuperado', message.body)
        delivery = EmailDelivery.objects.get()
        self.assertEqual(delivery.status, EmailDelivery.Status.SENT)
        self.assertEqual(delivery.metadata['kind'], 'receptionist_ops_alert')

    def test_commercial_only_subject(self):
        self.run_command('new\tcommercial\tmr.usage.exhausted.b7\tcomercio 7: sin consumo IA disponible (exhausted)\n')
        self.assertIn('Estado comercial: 1 cambio(s)', mail.outbox[0].subject)

    def test_rejects_lines_that_look_like_personal_data_or_secrets(self):
        events = ops_alert.parse_events(
            'new\tcritical\tx.phone\tpaciente 5491112345678 sin respuesta\n'
            'new\tcritical\tx.mail\tescribir a alguien@example.com\n'
            'new\tcritical\tx.token\ttoken EAAGabcdefghijklmnopqrstuvwxyz0123456789\n'
            'new\tcritical\tx.url\tver https://graph.facebook.com/v20\n'
            'new\tbogus\tx.sev\tgravedad inválida\n'
            'new\twarning\tx.ok\tdisco / al 85%\n'
        )
        self.assertEqual([e['key'] for e in events], ['x.ok', 'monitor.alert_lines_rejected'])
        self.assertIn('5 línea(s)', events[-1]['message'])

    def test_database_down_falls_back_to_direct_provider_send(self):
        with mock.patch('apps.notifications.services.queue_transactional_email', side_effect=OperationalError('db down')):
            self.run_command(self.EVENTS)
        self.assertEqual(len(mail.outbox), 1)
        self.assertFalse(EmailDelivery.objects.exists())

    @override_settings(EMAIL_TRANSACTIONAL_ENABLED=False)
    def test_not_sent_is_an_error_so_the_monitor_retries(self):
        with self.assertRaises(CommandError) as ctx:
            self.run_command(self.EVENTS)
        self.assertEqual(ctx.exception.returncode, 1)
        self.assertEqual(len(mail.outbox), 0)

    def test_dry_run_sends_nothing(self):
        out = self.run_command(self.EVENTS, '--dry-run')
        self.assertIn('CRÍTICO', out)
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(EmailDelivery.objects.exists())

    def test_empty_input_is_an_error(self):
        with self.assertRaises(CommandError):
            self.run_command('\n')
