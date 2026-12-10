"""Casos de la revisión del PR de permisos por persona. Datos ficticios.

* Cambio de rol: ajustes y coberturas se conservan, con efecto previsto y
  confirmación explícita; ida y vuelta al rol anterior.
* Administrador: facultades propias del rol que «Quitar» no revoca, listadas
  en la pantalla y comprobadas contra su control real.
* Sucursales: membresía directa activa vs. acceso heredado de la casa central.
* Cobertura programada durante una suspensión y al reactivar.
"""
from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.member_permissions import ROLE_INHERENT_POWERS, assignable_permissions
from apps.accounts.models import AccessAuditLog, Membership, MembershipPermissionGrant
from apps.accounts.service_permissions import membership_effective_permissions
from apps.accounts.tests import test_member_permissions as base
from apps.business.models import Business, Subscription

Scenario, LOCMEM, PERMS, _client = base.Scenario, base.LOCMEM, base.PERMS, base._client
ROLE = '/api/v1/owner/access/accounts/{}/role/'
SUSPEND = base.SUSPEND
CUSTOMERS = '/api/v1/customers/'
EMPLOYEES = '/api/v1/owner/access/employees/'


def _grant(membership, start, hours=2, permission='manage_cash'):
    return MembershipPermissionGrant.objects.create(
        membership=membership, service='gestion', permission=permission, starts_at=start,
        ends_at=start + timedelta(hours=hours), reason='Cobertura ficticia',
    )


@override_settings(CACHES=LOCMEM)
class RoleChangeKeepsAdjustmentsTests(TestCase):

    def setUp(self):
        cache.clear()
        self.s = Scenario()
        self.member = self.s.member('cambio-rol')
        # staff: el rol permite productos y no Caja; la persona tiene lo contrario.
        self.s.configure(self.member, {'manage_products': False, 'view_cash': True})
        self.url = ROLE.format(self.member.user_id)

    def _effective(self):
        self.member.refresh_from_db()
        return membership_effective_permissions(self.member, service='gestion')

    def test_without_confirmation_nothing_changes_and_the_effect_is_shown(self):
        response = self.s.owner_client.patch(self.url, {'role': 'manager'}, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data['code'], 'member_adjustments_confirmation_required')
        preview = response.data['preview']
        self.assertTrue(preview['adjustments_apply_with_new_role'])
        by_code = {o['code']: o for o in preview['overrides']}
        self.assertEqual(by_code['manage_products']['value'], False)
        self.assertEqual(by_code['manage_products']['effect'], 'sigue_aplicando')
        self.member.refresh_from_db()
        self.assertEqual(self.member.role, 'staff')
        self.assertFalse(AccessAuditLog.objects.filter(action='ROLE_CHANGED').exists())

    def test_confirmed_change_keeps_adjustments_and_returning_restores_the_same_map(self):
        before = self._effective()
        stored = dict(self.member.permissions)
        response = self.s.owner_client.patch(
            self.url, {'role': 'manager', 'confirm_keep_adjustments': True}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.member.refresh_from_db()
        self.assertEqual(self.member.role, 'manager')
        self.assertEqual(self.member.permissions, stored)  # nunca se borran en silencio
        manager = self._effective()
        self.assertFalse(manager['manage_products'])  # el «Quitar» sigue aplicando sobre manager
        audit = AccessAuditLog.objects.get(action='ROLE_CHANGED', target_user=self.member.user)
        self.assertEqual(
            {o['code'] for o in audit.details['kept_adjustments']['overrides']}, {'manage_products', 'view_cash'},
        )

        back = self.s.owner_client.patch(self.url, {'role': 'staff'}, format='json')
        self.assertEqual(back.status_code, 409)  # volver también pide confirmación
        back = self.s.owner_client.patch(self.url, {'role': 'staff', 'confirm_keep_adjustments': True}, format='json')
        self.assertEqual(back.status_code, 200, back.data)
        self.assertEqual(self._effective(), before)
        self.assertEqual(self.member.permissions, stored)

    def test_to_a_non_customizable_role_they_stay_stored_without_effect_and_come_back(self):
        before = self._effective()
        response = self.s.owner_client.patch(self.url, {'role': 'owner'}, format='json')
        self.assertEqual(response.status_code, 409)
        effects = {o['effect'] for o in response.data['preview']['overrides']}
        self.assertEqual(effects, {'sin_efecto_con_este_rol'})
        self.assertFalse(response.data['preview']['adjustments_apply_with_new_role'])
        self.assertEqual(self.s.owner_client.patch(
            self.url, {'role': 'owner', 'confirm_keep_adjustments': True}, format='json').status_code, 200)
        self.assertTrue(self._effective()['manage_products'])  # owner: sin efecto
        self.assertEqual(self.s.owner_client.patch(
            self.url, {'role': 'staff', 'confirm_keep_adjustments': True}, format='json').status_code, 200)
        self.assertEqual(self._effective(), before)

    def test_coverages_are_listed_and_kept(self):
        start = timezone.now() + timedelta(hours=1)
        grant = _grant(self.member, start)
        response = self.s.owner_client.patch(self.url, {'role': 'cashier'}, format='json')
        self.assertEqual(response.status_code, 409)
        coverages = response.data['preview']['coverages']
        self.assertEqual([(c['id'], c['state']) for c in coverages], [(str(grant.pk), 'scheduled')])
        self.s.owner_client.patch(self.url, {'role': 'cashier', 'confirm_keep_adjustments': True}, format='json')
        grant.refresh_from_db()
        self.assertIsNone(grant.revoked_at)

    def test_without_adjustments_no_confirmation_is_needed(self):
        plain = self.s.member('sin-ajustes')
        response = self.s.owner_client.patch(ROLE.format(plain.user_id), {'role': 'manager'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)


@override_settings(CACHES=LOCMEM)
class AdminInherentPowersTests(TestCase):
    """Lo que el rol administrador da por sí mismo no está en el mapa: la
    pantalla lo lista y «Quitar» no lo revoca (comprobado contra cada control)."""

    def setUp(self):
        cache.clear()
        self.s = Scenario()
        self.admin = self.s.member('admin-ficticio', role='admin')
        # Quitar TODO lo asignable.
        self.s.configure(self.admin, {code: False for code in assignable_permissions('gestion')})
        self.client = _client(self.admin.user, self.s.business)

    def test_screen_lists_the_inherent_powers_outside_the_map(self):
        data = self.s.owner_client.get(PERMS.format(self.admin.user_id)).data
        codes = [p['code'] for p in data['role_inherent_powers']]
        self.assertEqual(codes, [p['code'] for p in ROLE_INHERENT_POWERS['admin']])
        listed = {cap['code'] for cap in data['capabilities']}
        self.assertFalse(set(codes) & listed)
        self.assertTrue(all(not cap['effective'] for cap in data['capabilities']))
        staff = self.s.member('staff-ficticio')
        self.assertEqual(self.s.owner_client.get(PERMS.format(staff.user_id)).data['role_inherent_powers'], [])

    def test_pin_operators_stay_with_the_admin_role(self):
        self.assertEqual(self.client.get(EMPLOYEES).status_code, 200)
        self.assertEqual(self.client.get(CUSTOMERS).status_code, 403)  # el mapa sí se aplica

    def test_branch_access_stays_but_the_map_applies_there(self):
        branch = Business.objects.create(
            name='Sucursal ficticia', default_service='gestion', parent=self.s.business,
        )
        Subscription.objects.create(business=branch, plan='pro', status='active', max_seats=20)
        response = self.client.get(EMPLOYEES, HTTP_X_BUSINESS_ID=str(branch.pk))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get(CUSTOMERS, HTTP_X_BUSINESS_ID=str(branch.pk)).status_code, 403)

    def test_onboarding_assistant_stays_with_the_admin_role(self):
        with patch('apps.business.onboarding_views.rollout.is_enabled', return_value=True):
            response = self.client.get('/api/v1/onboarding/gestion/context')
        self.assertNotEqual(response.status_code, 403, getattr(response, 'data', None))


@override_settings(CACHES=LOCMEM)
class BranchMembershipTests(TestCase):
    """Suspensión en la casa central: bloquea lo heredado, no la membresía
    directa activa en la sucursal."""

    def setUp(self):
        cache.clear()
        self.s = Scenario()
        self.branch = Business.objects.create(name='Sucursal ficticia', default_service='gestion', parent=self.s.business)
        Subscription.objects.create(business=self.branch, plan='pro', status='active', max_seats=20)

    def _person(self, hq_role, hq_status=Membership.Status.ACTIVE):
        membership = self.s.member(f'p-{uuid.uuid4().hex[:4]}', role=hq_role)
        Membership.objects.filter(pk=membership.pk).update(status=hq_status)
        return membership

    def test_direct_active_branch_membership_survives_hq_suspension(self):
        hq = self._person('admin', Membership.Status.SUSPENDED)
        Membership.objects.create(user=hq.user, business=self.branch, role='staff')
        client = _client(hq.user, self.branch)
        self.assertEqual(client.get(CUSTOMERS, HTTP_X_BUSINESS_ID=str(self.branch.pk)).status_code, 200)
        # En la casa central sigue suspendida.
        self.assertEqual(client.get(CUSTOMERS, HTTP_X_BUSINESS_ID=str(self.s.business.pk)).status_code, 403)

    def test_inherited_access_is_blocked_by_hq_suspension(self):
        hq = self._person('admin', Membership.Status.SUSPENDED)
        other = Scenario()
        Membership.objects.create(user=hq.user, business=other.business, role='staff')  # otra activa
        client = _client(hq.user, other.business)
        response = client.get(CUSTOMERS, HTTP_X_BUSINESS_ID=str(self.branch.pk))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['code'], 'membership_inactive')

    def test_direct_suspended_branch_membership_blocks_even_with_active_hq(self):
        hq = self._person('admin')
        Membership.objects.create(
            user=hq.user, business=self.branch, role='staff', status=Membership.Status.SUSPENDED,
        )
        client = _client(hq.user, self.s.business)
        self.assertEqual(client.get(CUSTOMERS, HTTP_X_BUSINESS_ID=str(self.branch.pk)).status_code, 403)

    def test_hq_admin_adjustments_apply_in_the_branch(self):
        admin = self._person('admin')
        self.s.configure(admin, {'view_customers': False})
        client = _client(admin.user, self.s.business)
        self.assertEqual(client.get(CUSTOMERS, HTTP_X_BUSINESS_ID=str(self.branch.pk)).status_code, 403)
        self.s.configure(admin, {})
        self.assertEqual(client.get(CUSTOMERS, HTTP_X_BUSINESS_ID=str(self.branch.pk)).status_code, 200)

    def test_hq_admin_coverage_applies_in_the_branch_and_staff_never_inherits(self):
        admin = self._person('admin')
        self.s.configure(admin, {'view_cash': False})
        branch_map = membership_effective_permissions(admin, service='gestion', business=self.branch)
        self.assertFalse(branch_map['view_cash'])
        _grant(admin, timezone.now() - timedelta(minutes=1), permission='view_cash')
        branch_map = membership_effective_permissions(admin, service='gestion', business=self.branch)
        self.assertTrue(branch_map['view_cash'])
        staff = self._person('staff')
        _grant(staff, timezone.now() - timedelta(minutes=1), permission='view_cash')
        staff_map = membership_effective_permissions(staff, service='gestion', business=self.branch)
        self.assertFalse(any(staff_map.values()))


@override_settings(CACHES=LOCMEM, MEMBER_COVERAGE_MAX_HOURS=12)
class ScheduledCoverageAcrossSuspensionTests(TestCase):

    def setUp(self):
        cache.clear()
        self.s = Scenario()
        self.member = self.s.member('cobertura-futura')

    def _cash(self, at):
        self.member.refresh_from_db()
        with patch('django.utils.timezone.now', return_value=at):
            return membership_effective_permissions(self.member, service='gestion')['manage_cash']

    def test_scheduled_coverage_does_not_apply_while_suspended_and_applies_after_reactivation(self):
        start = timezone.now() + timedelta(hours=1)
        _grant(self.member, start, hours=4)
        self.assertEqual(self.s.owner_client.post(SUSPEND.format(self.member.user_id)).status_code, 200)
        self.assertFalse(self._cash(start + timedelta(minutes=10)))  # dentro de la ventana, suspendida
        # Mientras está suspendida no se otorgan coberturas nuevas.
        response = self.s.owner_client.post(base.COVERAGES.format(self.member.user_id), {
            'permission': 'view_cash', 'starts_at': start.isoformat(),
            'ends_at': (start + timedelta(hours=1)).isoformat(), 'reason': 'ficticia',
        }, format='json')
        self.assertEqual(response.data['code'], 'membership_inactive')
        self.assertEqual(self.s.owner_client.post(SUSPEND.format(self.member.user_id)).status_code, 200)
        self.assertTrue(self._cash(start + timedelta(minutes=10)))   # reactivada, dentro de la ventana
        self.assertFalse(self._cash(start + timedelta(hours=4, minutes=1)))  # venció sola

    def test_coverage_that_ended_during_the_suspension_does_not_come_back(self):
        start = timezone.now() + timedelta(minutes=30)
        _grant(self.member, start, hours=1)
        self.s.owner_client.post(SUSPEND.format(self.member.user_id))
        self.s.owner_client.post(SUSPEND.format(self.member.user_id))
        self.assertFalse(self._cash(start + timedelta(hours=2)))
