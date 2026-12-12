"""PROD-10D3 — Lectura de emergencia de conexiones WhatsApp (solo superadmin).

El GET existente acepta un HQ sin Recepcionista vigente únicamente para
superadmin y solo si el cliente tiene canales registrados, y lo informa con
`access_scope: restrictive_only`. El resto de operaciones y roles no cambia.
"""
from __future__ import annotations

import uuid
from unittest import mock

from django.test import TestCase, override_settings

from apps.billing.models import SubscriptionV2
from apps.billing.tests.test_reception_service_02b import _business, _reception, _superadmin
from apps.leads.models import AgentChannel, ReceptionistConfig, WhatsAppAuthorization
from apps.leads.services import meta_graph as mg
from apps.leads.services import whatsapp_authorizations as wa

from .factories import TEST_KEY, enable_reception_attention, make_channel, make_instance
from .test_meta_graph_10b1 import FakeSession
from .test_receptionist_config_api_03b import member_client, staff_client
from .test_whatsapp_link_10b2 import LINK_SETTINGS, TOKEN, TOKEN_2, WABA, routes

PHONE = '5491100777'


def url(business_id, suffix=''):
    return f'/api/v1/platform-admin/clients/{business_id}/whatsapp-connections/{suffix}'


@override_settings(**LINK_SETTINGS)
class EmergencyReadTests(TestCase):
    def setUp(self):
        self.actor = _superadmin()
        self.business = _business()
        self.subscription = _reception(self.business)
        self.instance = make_instance(f'agent-{uuid.uuid4().hex[:8]}')
        self.channel = make_channel(self.instance, self.business, phone_number_id=PHONE)
        self.authorization = wa.create_whatsapp_authorization(token=TOKEN, actor=self.actor, owner_business=self.business)
        wa.associate_channel(channel_id=self.channel.pk, authorization_id=self.authorization.pk, waba_id=WABA,
                             actor=self.actor)
        self.admin = staff_client()

    def cancel(self):
        SubscriptionV2.objects.filter(pk=self.subscription.pk).update(status=SubscriptionV2.Status.CANCELED)

    def get(self, client=None, business_id=None):
        return (client or self.admin).get(url(business_id or self.business.pk))

    def test_active_reception_is_full_scope(self):
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['access_scope'], 'full')
        self.assertEqual(self.get(staff_client('operations')).json()['access_scope'], 'full')

    def test_canceled_reception_superadmin_reads_restrictive_scope(self):
        self.cancel()
        response = self.get()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response['Cache-Control'], 'no-store')
        body = response.json()
        self.assertEqual(body['access_scope'], 'restrictive_only')
        self.assertEqual([row['phone_number_id'] for row in body['channels']], [PHONE])
        self.assertNotIn(TOKEN, response.content.decode())
        self.assertNotIn('gAAAAA', response.content.decode())

    def test_canceled_reception_is_not_widened_for_other_roles(self):
        self.cancel()
        for role in ('operations', 'support'):
            response = self.get(staff_client(role))
            self.assertIn(response.status_code, (403, 404))
        member, _ = member_client(self.business)
        self.assertEqual(self.get(member).status_code, 403)

    def test_client_without_any_channel_history_stays_hidden(self):
        other = _business()
        SubscriptionV2.objects.create(
            business=other, service_type='reception', plan_code='reception', usage_tier='reception_300',
            provider=SubscriptionV2.Provider.MANUAL, external_reference=f'SUB-{uuid.uuid4()}',
            status=SubscriptionV2.Status.CANCELED,
        )
        response = self.get(business_id=other.pk)
        self.assertEqual((response.status_code, response.json()['code']), (404, 'client_not_found'))
        never = _business()  # nunca tuvo Recepcionista ni canales
        self.assertEqual(self.get(business_id=never.pk).status_code, 404)

    def test_branch_and_missing_clients(self):
        self.assertEqual(self.get(business_id=999999).status_code, 404)
        branch = _business()
        branch.parent = self.business
        branch.save(update_fields=['parent'])
        make_channel(self.instance, branch, phone_number_id='5491100778')
        self.assertEqual(self.get(business_id=branch.pk).status_code, 404)

    def test_inactive_history_is_enough_to_read(self):
        AgentChannel.objects.filter(pk=self.channel.pk).update(is_active=False, deactivated_at=self.channel.created_at)
        self.cancel()
        body = self.get().json()
        self.assertEqual((body['access_scope'], body['channels'][0]['is_active']), ('restrictive_only', False))

    def test_other_operations_keep_the_normal_gate(self):
        self.cancel()
        session = FakeSession(routes())
        with mock.patch.object(mg.requests, 'request', new=session.request):
            link = self.admin.post(url(self.business.pk), {
                'waba_id': WABA, 'phone_number_id': '5491100999', 'access_token': TOKEN_2, 'reason': 'x',
            }, format='json')
            verify = self.admin.post(url(self.business.pk, f'{self.channel.pk}/verify/'), {}, format='json')
            subscribe = self.admin.post(url(self.business.pk, f'{self.channel.pk}/subscribe-webhook/'), {}, format='json')
            rotate = self.admin.post(url(self.business.pk, f'authorizations/{self.authorization.pk}/rotate/'),
                                     {'access_token': TOKEN_2, 'reason': 'x'}, format='json')
        for response in (link, verify, subscribe, rotate):
            self.assertEqual((response.status_code, response.json()['code']), (404, 'client_not_found'))
        self.assertEqual(session.calls, [])
        config = self.admin.get(f'/api/v1/platform-admin/clients/{self.business.pk}/receptionist-config/')
        self.assertEqual(config.status_code, 404)  # configuración y habilitación siguen con su gate

    def test_restrictive_operations_still_work_and_do_not_touch_attention(self):
        config = enable_reception_attention(self.business)
        self.cancel()
        deactivate = self.admin.post(url(self.business.pk, f'{self.channel.pk}/deactivate/'), {'reason': 'Emergencia'},
                                     format='json')
        revoke = self.admin.post(url(self.business.pk, f'authorizations/{self.authorization.pk}/revoke/'),
                                 {'reason': 'Emergencia'}, format='json')
        self.assertEqual((deactivate.status_code, revoke.status_code), (200, 200))
        rows = self.get().json()['channels']
        self.assertEqual((rows[0]['is_active'], rows[0]['local_status']), (False, 'channel_not_active'))
        self.assertEqual(WhatsAppAuthorization.objects.get(pk=self.authorization.pk).status, 'revoked')
        self.assertTrue(ReceptionistConfig.objects.get(pk=config.pk).automatic_attention_enabled)
