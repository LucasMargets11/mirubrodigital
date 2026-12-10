"""Lo que consumen las pantallas «Permisos» y «Cobertura de Caja», y el rechazo
a empleados y operadores con PIN.

Datos ficticios. Reutiliza el escenario de test_member_permissions.
"""
from __future__ import annotations

import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import AccessAuditLog, EmployeeProfile, Membership, MembershipPermissionGrant
from apps.accounts.tests import test_member_permissions as base
from apps.business.models import Business
from apps.cash.tests.test_pos_cash import _employee_client, _make_employee

User = get_user_model()
ACCOUNTS = '/api/v1/owner/access/accounts/?include_seat_info=1'
PERMS, COVERAGES, REVOKE = base.PERMS, base.COVERAGES, base.REVOKE
Scenario, _client, LOCMEM = base.Scenario, base._client, base.LOCMEM


def _accounts_by_id(client):
    response = client.get(ACCOUNTS)
    assert response.status_code == 200, response.data
    return {row['id']: row for row in response.data['accounts']}


@override_settings(CACHES=LOCMEM)
class ScreenDataTests(TestCase):

    def setUp(self):
        self.s = Scenario()
        self.target = self.s.member('persona')

    def test_accounts_list_marks_customized_and_active_coverage(self):
        plain = self.s.member('plain')
        rows = _accounts_by_id(self.s.owner_client)
        self.assertFalse(rows[self.target.user_id]['permissions_customized'])
        self.assertIsNone(rows[self.target.user_id]['active_coverage_until'])
        self.assertTrue(rows[self.target.user_id]['in_current_business'])

        self.s.configure(self.target, {'view_dashboard': False})
        with override_settings(MEMBER_COVERAGE_MAX_HOURS=12):
            ends = timezone.now() + timedelta(hours=3)
            created = self.s.owner_client.post(COVERAGES.format(self.target.user_id), {
                'permission': 'manage_cash', 'ends_at': ends.isoformat(), 'reason': 'Cobertura ficticia',
            }, format='json')
            self.assertEqual(created.status_code, 201, created.data)
        rows = _accounts_by_id(self.s.owner_client)
        self.assertTrue(rows[self.target.user_id]['permissions_customized'])
        self.assertIsNotNone(rows[self.target.user_id]['active_coverage_until'])
        self.assertFalse(rows[plain.user_id]['permissions_customized'])
        self.assertIsNone(rows[plain.user_id]['active_coverage_until'])

    def test_branch_member_is_listed_but_not_editable_from_the_hq(self):
        branch = Business.objects.create(
            name='Sucursal ficticia', slug=f'suc-{uuid.uuid4().hex[:6]}', default_service='gestion', parent=self.s.business,
        )
        user = User.objects.create_user(username=f'suc-{uuid.uuid4().hex[:6]}', password='x')
        Membership.objects.create(user=user, business=branch, role='staff')
        rows = _accounts_by_id(self.s.owner_client)
        self.assertFalse(rows[user.pk]['in_current_business'])
        response = self.s.owner_client.get(PERMS.format(user.pk))
        self.assertEqual(response.status_code, 404)
        self.assertIn('sucursal', response.data['detail'])

    def test_permissions_payload_explains_plan_blocks(self):
        s = Scenario(plan='starter')
        target = s.member('persona')
        response = s.owner_client.get(PERMS.format(target.user_id))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['person'], target.user.username)
        caps = {cap['code']: cap for cap in response.data['capabilities']}
        self.assertFalse(caps['manage_cash']['plan_allows'])
        self.assertIn('no incluye Caja', caps['manage_cash']['plan_block_reason'])
        self.assertIsNone(caps['create_sales']['plan_block_reason'])
        rejected = s.owner_client.put(PERMS.format(target.user_id), {'permissions': {'manage_cash': True}}, format='json')
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(rejected.data['detail'], rejected.data['error'])

    def test_coverage_screen_explains_why_it_cannot_grant(self):
        response = self.s.owner_client.get(COVERAGES.format(self.target.user_id))
        self.assertFalse(response.data['enabled'])
        self.assertIn('MEMBER_COVERAGE_MAX_HOURS', response.data['disabled_reason'])
        self.assertIsNone(response.data['max_hours'])
        with override_settings(MEMBER_COVERAGE_MAX_HOURS=12):
            self.assertTrue(self.s.owner_client.get(COVERAGES.format(self.target.user_id)).data['enabled'])
            Membership.objects.filter(pk=self.target.pk).update(status=Membership.Status.SUSPENDED)
            suspended = self.s.owner_client.get(COVERAGES.format(self.target.user_id)).data
            self.assertFalse(suspended['enabled'])
            self.assertIn('suspendida', suspended['disabled_reason'])
            starter = Scenario(plan='starter')
            other = starter.member('persona')
            self.assertIn('no incluye Caja', starter.owner_client.get(COVERAGES.format(other.user_id)).data['disabled_reason'])

    @override_settings(MEMBER_COVERAGE_MAX_HOURS=12)
    def test_coverage_rows_show_person_who_granted_and_who_revoked(self):
        created = self.s.owner_client.post(COVERAGES.format(self.target.user_id), {
            'permission': 'view_cash', 'ends_at': (timezone.now() + timedelta(hours=1)).isoformat(), 'reason': 'Ficticio',
        }, format='json')
        self.s.owner_client.post(REVOKE.format(self.target.user_id, created.data['id']))
        row = self.s.owner_client.get(COVERAGES.format(self.target.user_id)).data['coverages'][0]
        self.assertEqual(row['person'], self.target.user.username)
        self.assertEqual(row['created_by_name'], self.s.owner.username)
        self.assertEqual(row['revoked_by_name'], self.s.owner.username)
        self.assertEqual(row['state'], 'revoked')
        self.assertEqual(row['reason'], 'Ficticio')


@override_settings(CACHES=LOCMEM, MEMBER_COVERAGE_MAX_HOURS=12)
class EmployeesAreRejectedTests(TestCase):
    """Ninguna cuenta de empleado ni operador con PIN usa las pantallas del dueño."""

    def setUp(self):
        self.s = Scenario()
        self.target = self.s.member('persona')
        grant = self.s.owner_client.post(COVERAGES.format(self.target.user_id), {
            'permission': 'view_cash', 'ends_at': (timezone.now() + timedelta(hours=1)).isoformat(), 'reason': 'x',
        }, format='json')
        self.grant_id = grant.data['id']

    def _assert_all_rejected(self, client, allowed_statuses=(403,)):
        uid = self.target.user_id
        calls = [
            client.get(ACCOUNTS),
            client.get(PERMS.format(uid)),
            client.put(PERMS.format(uid), {'permissions': {'manage_cash': True}}, format='json'),
            client.get(COVERAGES.format(uid)),
            client.post(COVERAGES.format(uid), {
                'permission': 'manage_cash', 'ends_at': (timezone.now() + timedelta(hours=1)).isoformat(), 'reason': 'x',
            }, format='json'),
            client.post(REVOKE.format(uid, self.grant_id)),
            client.post('/api/v1/owner/access/accounts/create/', {
                'first_name': 'X', 'last_name': 'Y', 'username': f'x-{uuid.uuid4().hex[:6]}', 'password': 'Ficticia-1234',
                'role': 'staff', 'start_disabled': True,
            }, format='json'),
        ]
        for response in calls:
            self.assertIn(response.status_code, allowed_statuses, getattr(response, 'data', None))
        self.target.refresh_from_db()
        self.assertIsNone(self.target.permissions)
        self.assertEqual(MembershipPermissionGrant.objects.filter(revoked_at__isnull=True).count(), 1)
        self.assertFalse(AccessAuditLog.objects.filter(action='MEMBER_PERMISSIONS_UPDATED').exists())

    def test_every_member_role_is_rejected(self):
        for role in ('admin', 'manager', 'cashier', 'staff', 'viewer'):
            with self.subTest(role=role):
                member = self.s.member(f'emp-{role}', role=role)
                self._assert_all_rejected(_client(member.user, self.s.business))

    def test_pin_operator_is_rejected(self):
        employee = _make_employee(self.s.business, code='EMP-PANT', role_type=EmployeeProfile.RoleType.MANAGER_OP)
        self._assert_all_rejected(_employee_client(employee, self.s.business), allowed_statuses=(401, 403))

    def test_anonymous_is_rejected(self):
        self._assert_all_rejected(APIClient(), allowed_statuses=(401, 403))
