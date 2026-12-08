"""
ADMIN-AUTH-01E — Separación del contexto administrativo (W2).

- Un token de Platform Admin solo autentica en vistas que exigen identidad de
  admin (IsPlatformStaff / IsPlatformStaffMFAEnrollment); en el resto se
  ignora y la request sigue como anónima.
- /auth/me/, /auth/switch-business/ y _ensure_membership nunca crean ni
  devuelven negocios para staff (403 con cualquier otra autenticación).
- Owners, empleados y usuarios comerciales no cambian.
"""
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.permissions import IsAuthenticated
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts.admin_tokens import AUTH_METHOD_BOOTSTRAP, AUTH_METHOD_TOTP, issue_admin_tokens
from apps.accounts.models import AccountProfile, Membership
from apps.accounts.platform_permissions import (
    HasInternalRole,
    IsPlatformStaff,
    IsPlatformStaffMFAEnrollment,
    view_requires_platform_admin,
)
from apps.accounts.views import PlatformStaffCommercialSession, _ensure_membership
from apps.business.models import Business, Subscription

User = get_user_model()

AUTH_ME = '/api/v1/auth/me/'
SWITCH = '/api/v1/auth/switch-business/'
ONBOARDING = '/api/v1/auth/onboarding/'
ADMIN_ME = '/api/v1/platform-admin/me/'
MFA_ENROLL = '/api/v1/platform-admin/auth/mfa-enroll/'
PASSWORD = 'SecurePass123!'

SETTINGS = dict(
    MFA_BOOTSTRAP_ENABLED=True,
    MFA_ENCRYPTION_KEY='7JfNO8sPUPPSnXJOi2zIZqCBGmmGfgfSfzLfnHzxU0I=',
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)


def _staff(email='admin@mirubro.com', mfa=True):
    user = User.objects.create_user(username=email, email=email, password=PASSWORD, first_name='Ana')
    AccountProfile.objects.filter(user=user).update(
        is_platform_staff=True, internal_role='superadmin', mfa_enabled=mfa,
    )
    return User.objects.get(pk=user.pk)


def _admin_cookie_client(user, method=AUTH_METHOD_TOTP) -> APIClient:
    client = APIClient()
    tokens = issue_admin_tokens(user, auth_method=method)
    client.cookies['access_token'] = str(tokens.access)
    client.cookies['refresh_token'] = str(tokens.refresh)
    return client


def _counts():
    return Business.objects.count(), Membership.objects.count(), Subscription.objects.count()


@override_settings(**SETTINGS)
class StaffWithoutMembershipTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = _staff()

    def test_admin_panel_works_and_creates_nothing(self):
        before = _counts()
        client = _admin_cookie_client(self.user)
        self.assertEqual(client.get(ADMIN_ME).status_code, 200)
        self.assertEqual(_counts(), before)

    def test_auth_me_with_admin_cookie_is_anonymous_and_creates_no_hq(self):
        before = _counts()
        resp = _admin_cookie_client(self.user).get(AUTH_ME)
        self.assertEqual(resp.status_code, 401)
        self.assertNotIn('bid', resp.cookies)
        self.assertEqual(_counts(), before)
        self.assertFalse(Business.objects.filter(name__endswith='HQ').exists())

    def test_admin_bearer_header_also_ignored_outside_admin(self):
        access = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP).access
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {access}')
        self.assertEqual(client.get(AUTH_ME).status_code, 401)
        self.assertEqual(client.get(ADMIN_ME).status_code, 200)
        self.assertFalse(Membership.objects.filter(user=self.user).exists())

    def test_admin_cookie_is_not_a_commercial_session_elsewhere(self):
        client = _admin_cookie_client(self.user)
        self.assertEqual(client.get(ONBOARDING).status_code, 401)
        self.assertEqual(client.post(SWITCH, {'business_id': 1}, format='json').status_code, 401)

    def test_django_session_staff_gets_403_without_hq(self):
        before = _counts()
        client = APIClient()
        client.force_login(self.user)
        resp = client.get(AUTH_ME)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.data['detail'].code, 'platform_staff')
        self.assertEqual(_counts(), before)

    def test_ensure_membership_refuses_staff(self):
        before = _counts()
        with self.assertRaises(PlatformStaffCommercialSession):
            _ensure_membership(self.user)
        self.assertEqual(_counts(), before)

    def test_bootstrap_token_still_reaches_mfa_enrollment(self):
        AccountProfile.objects.filter(user=self.user).update(mfa_enabled=False)
        client = _admin_cookie_client(self.user, method=AUTH_METHOD_BOOTSTRAP)
        self.assertEqual(client.post(MFA_ENROLL).status_code, 200)
        self.assertEqual(client.get(AUTH_ME).status_code, 401)
        self.assertEqual(Membership.objects.filter(user=self.user).count(), 0)


@override_settings(**SETTINGS)
class StaffWithPreexistingMembershipTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = _staff()
        self.business = Business.objects.create(name='Ana HQ', status='onboarding')
        self.membership = Membership.objects.create(user=self.user, business=self.business, role='owner')

    def _snapshot(self):
        b = Business.objects.get(pk=self.business.pk)
        m = Membership.objects.get(pk=self.membership.pk)
        return (b.name, b.status, b.updated_at if hasattr(b, 'updated_at') else None,
                m.role, m.status, m.business_id, _counts())

    def test_commercial_endpoints_do_not_touch_existing_data(self):
        before = self._snapshot()
        admin = _admin_cookie_client(self.user)
        self.assertEqual(admin.get(AUTH_ME).status_code, 401)
        self.assertEqual(admin.post(SWITCH, {'business_id': self.business.pk}, format='json').status_code, 401)
        session = APIClient()
        session.force_login(self.user)
        me = session.get(AUTH_ME)
        self.assertEqual(me.status_code, 403)
        self.assertNotIn('bid', me.cookies)
        self.assertEqual(session.post(SWITCH, {'business_id': self.business.pk}, format='json').status_code, 403)
        self.assertEqual(admin.get(ADMIN_ME).status_code, 200)
        self.assertEqual(self._snapshot(), before)


@override_settings(**SETTINGS)
class CommercialUsersUnchangedTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_new_commercial_user_still_gets_onboarding_business(self):
        user = User.objects.create_user(username='m@x.com', email='m@x.com', password=PASSWORD)
        client = APIClient()
        client.cookies['access_token'] = str(RefreshToken.for_user(user).access_token)
        resp = client.get(AUTH_ME)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Membership.objects.filter(user=user, role='owner').count(), 1)

    def test_existing_owner_me_and_switch_unchanged(self):
        user = User.objects.create_user(username='o@x.com', email='o@x.com', password=PASSWORD)
        first = Business.objects.create(name='Uno', status='active')
        second = Business.objects.create(name='Dos', status='active')
        Membership.objects.create(user=user, business=first, role='owner')
        Membership.objects.create(user=user, business=second, role='owner')
        businesses = Business.objects.count()
        client = APIClient()
        client.cookies['access_token'] = str(RefreshToken.for_user(user).access_token)
        self.assertEqual(client.get(AUTH_ME).status_code, 200)
        resp = client.post(SWITCH, {'business_id': second.pk}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Business.objects.count(), businesses)

    def test_commercial_token_still_rejected_by_admin_api(self):
        user = User.objects.create_user(username='m@x.com', email='m@x.com', password=PASSWORD)
        client = APIClient()
        client.cookies['access_token'] = str(RefreshToken.for_user(user).access_token)
        self.assertEqual(client.get(ADMIN_ME).status_code, 403)


class ViewRequiresPlatformAdminTests(TestCase):
    def test_detection(self):
        class AdminView:
            permission_classes = [IsAuthenticated, IsPlatformStaff, HasInternalRole]

        class EnrollView:
            permission_classes = [IsAuthenticated, IsPlatformStaffMFAEnrollment]

        class CommercialView:
            permission_classes = [IsAuthenticated, HasInternalRole]

        self.assertTrue(view_requires_platform_admin(AdminView()))
        self.assertTrue(view_requires_platform_admin(EnrollView()))
        self.assertFalse(view_requires_platform_admin(CommercialView()))
        self.assertFalse(view_requires_platform_admin(None))


class StaffHQAuditCommandTests(TestCase):
    """audit_staff_hq_businesses: solo lectura, identifica HQ automáticos."""

    def test_lists_staff_businesses_and_writes_nothing(self):
        import json
        from io import StringIO

        from django.core.management import call_command

        staff = _staff()  # first_name 'Ana' → "Ana HQ"
        auto = Business.objects.create(name='Ana HQ', status='onboarding')
        Membership.objects.create(user=staff, business=auto, role='owner')
        shared = Business.objects.create(name='Negocio real', status='active')
        merchant = User.objects.create_user(username='m@x.com', email='m@x.com', password=PASSWORD)
        # bulk_create: el alta normal exige suscripción para sumar usuarios.
        Membership.objects.bulk_create([
            Membership(user=merchant, business=shared, role='owner'),
            Membership(user=staff, business=shared, role='manager'),
        ])
        before = (_counts(), list(Business.objects.order_by('pk').values_list('pk', 'name', 'status')))

        out = StringIO()
        call_command('audit_staff_hq_businesses', '--json', stdout=out)
        rows = {r['business_id']: r for r in json.loads(out.getvalue())['rows']}

        self.assertEqual(set(rows), {auto.pk, shared.pk})
        self.assertTrue(rows[auto.pk]['looks_auto_hq'])
        self.assertFalse(rows[shared.pk]['looks_auto_hq'])
        self.assertEqual(rows[shared.pk]['other_members'], 1)
        self.assertEqual(
            (_counts(), list(Business.objects.order_by('pk').values_list('pk', 'name', 'status'))), before,
        )
        text = StringIO()
        call_command('audit_staff_hq_businesses', stdout=text)
        self.assertIn('AUTO-HQ?', text.getvalue())
        # La transacción de prueba sigue siendo escribible tras el comando.
        Business.objects.create(name='post', status='active')
