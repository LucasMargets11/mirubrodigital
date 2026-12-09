"""Permisos efectivos centralizados por membresía.

`membership_effective_permissions` es el único punto que resuelve permisos de
una cuenta de usuario. Antes de mirar el rol valida que la membresía esté
activa, sea del usuario que la invoca y del negocio sobre el que se opera (o
del HQ de esa sucursal, solo owner/admin). Los operadores con PIN siguen su
propio camino (`operative_permissions`) sin cambios.
"""
from __future__ import annotations

import re
import uuid
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from apps.accounts.models import EmployeeProfile, Membership
from apps.accounts.operative_permissions import resolve_employee_permissions, resolve_pos_capabilities
from apps.accounts.rbac import ALL_PERMISSIONS, permissions_for_service
from apps.accounts.service_permissions import effective_permissions, membership_effective_permissions
from apps.appointments.tests.test_customer_core_access import _gestion_business
from apps.business.models import Business

User = get_user_model()
ME_URL = '/api/v1/auth/me/'
SUMMARY_URL = '/api/v1/owner/access/summary/'


def _member(business, role='staff', **kwargs):
    user = User.objects.create_user(username=f'{role}-{uuid.uuid4().hex[:8]}', password='x')
    return Membership.objects.create(user=user, business=business, role=role, **kwargs)


class MembershipValidationTests(TestCase):

    def setUp(self):
        self.biz = _gestion_business('business', f'eff-{uuid.uuid4().hex[:6]}')
        self.other = _gestion_business('business', f'eff-o-{uuid.uuid4().hex[:6]}')

    def _all_false(self, perms):
        self.assertEqual(set(perms), set(ALL_PERMISSIONS))
        self.assertFalse(any(perms.values()))

    def test_active_membership_equals_role_map(self):
        membership = _member(self.biz)
        self.assertEqual(
            membership_effective_permissions(membership, service='gestion', user=membership.user, business=self.biz),
            effective_permissions(self.biz, 'staff', 'gestion'),
        )

    def test_suspended_and_inactive_give_nothing(self):
        for state in (Membership.Status.SUSPENDED, Membership.Status.INACTIVE):
            membership = _member(self.biz, status=state)
            self._all_false(membership_effective_permissions(membership, service='gestion'))

    def test_membership_of_another_user_gives_nothing(self):
        membership = _member(self.biz)
        intruder = User.objects.create_user(username=f'x-{uuid.uuid4().hex[:6]}', password='x')
        self._all_false(membership_effective_permissions(membership, service='gestion', user=intruder))

    def test_membership_of_another_business_gives_nothing(self):
        membership = _member(self.biz)
        self._all_false(membership_effective_permissions(membership, service='gestion', business=self.other))

    def test_branch_inheritance_only_for_owner_and_admin(self):
        branch = Business.objects.create(
            name='Suc', slug=f'eff-br-{uuid.uuid4().hex[:6]}', default_service='gestion', parent=self.biz,
        )
        owner = _member(self.biz, role='owner')
        staff = _member(self.biz, role='staff')
        self.assertTrue(membership_effective_permissions(owner, service='gestion', business=branch)['view_sales'])
        self._all_false(membership_effective_permissions(staff, service='gestion', business=branch))


class OperatorsWithPinUnchangedTests(TestCase):
    """La Caja con PIN no lee membresías: su mapa sigue siendo rol mapeado + overrides de rol."""

    def test_employee_maps_match_role_maps(self):
        biz = _gestion_business('business', f'pin-{uuid.uuid4().hex[:6]}')
        for role_type, rbac_role in (('cashier', 'cashier'), ('server', 'staff'), ('manager_op', 'manager')):
            employee = EmployeeProfile.objects.create(
                business=biz, first_name='Op', last_name=role_type, employee_code=f'E-{role_type}',
                role_type=role_type, credential_type=EmployeeProfile.CredentialType.PIN,
                login_code_hash=make_password('123456'), status=EmployeeProfile.Status.ACTIVE,
            )
            perms = resolve_employee_permissions(employee, 'gestion')
            expected = permissions_for_service('gestion', rbac_role, biz)
            self.assertEqual({k for k, v in perms.items() if v}, {k for k, v in expected.items() if v})
            caps = resolve_pos_capabilities(employee)
            self.assertEqual(caps['can_open_cash'], role_type in ('cashier', 'manager_op'))


class CallSitesAgreeTests(APITestCase):
    """Sesión, «Mis permisos» y el enforcement dan el mismo mapa."""

    def test_me_and_summary_match_membership_map(self):
        biz = _gestion_business('business', f'agree-{uuid.uuid4().hex[:6]}')
        membership = _member(biz, role='staff')
        client = APIClient()
        client.force_authenticate(user=membership.user)
        client.cookies['bid'] = str(biz.id)
        expected = membership_effective_permissions(membership, service='gestion')
        me = client.get(ME_URL)
        self.assertEqual(me.status_code, status.HTTP_200_OK)
        self.assertEqual(me.data['permissions'], expected)
        summary = client.get(SUMMARY_URL)
        self.assertEqual(summary.status_code, status.HTTP_200_OK)
        listed = {perm['code']: perm['granted'] for perms in summary.data['permissions_by_module'].values() for perm in perms}
        self.assertTrue(listed)
        for code, granted in listed.items():
            self.assertEqual(granted, expected[code], code)


class SingleResolutionPointTests(TestCase):
    """Guardia: nadie fuera de service_permissions resuelve por (negocio, rol)."""

    def test_effective_permissions_is_only_called_from_service_permissions(self):
        apps_dir = Path(__file__).resolve().parents[2]
        offenders = []
        pattern = re.compile(r'(?<!membership_)effective_permissions\(')
        for path in apps_dir.rglob('*.py'):
            if 'tests' in path.parts or path.name.startswith('test_') or 'migrations' in path.parts:
                continue
            # member_permission_views solo MUESTRA el default del rol junto al
            # valor efectivo (que sí sale de membership_effective_permissions).
            if path.name in ('service_permissions.py', 'member_permission_views.py'):
                continue
            if pattern.search(path.read_text(encoding='utf-8')):
                offenders.append(str(path.relative_to(apps_dir)))
        self.assertEqual(offenders, [])
