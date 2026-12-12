"""
ADMIN-AUTH-01C — Enforcement de identidad administrativa y protección MFA.

- Platform Admin exige token de admin (claims 01B) con MFA, usuario activo,
  staff y rol vigentes, dentro del límite absoluto.
- Tokens comerciales, legacy, de bootstrap y sesiones de Django no abren el panel.
- Bootstrap solo alcanza el enrolamiento, y solo mientras siga abierto.
- D2: el staff no obtiene sesiones comerciales (password, Google, preautorizado,
  refresh, cambio de contraseña).
"""
import time
from unittest.mock import patch

import pyotp
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from apps.accounts.admin_mfa import encrypt_secret, generate_totp_secret
from apps.accounts.admin_tokens import (
    AUTH_METHOD_BOOTSTRAP,
    AUTH_METHOD_TOTP,
    issue_admin_tokens,
)
from apps.accounts.google_oauth_service import GoogleTokenPayload, GoogleVerifyResult
from apps.accounts.models import AccountProfile, Membership
from apps.business.models import Business

User = get_user_model()

ADMIN_LOGIN = '/api/v1/platform-admin/auth/login/'
MFA_VERIFY = '/api/v1/platform-admin/auth/mfa-verify/'
MFA_ENROLL = '/api/v1/platform-admin/auth/mfa-enroll/'
MFA_CONFIRM = '/api/v1/platform-admin/auth/mfa-confirm/'
MFA_DISABLE = '/api/v1/platform-admin/auth/mfa-disable/'
ADMIN_ME = '/api/v1/platform-admin/me/'
ADMIN_CLIENTS = '/api/v1/platform-admin/clients/'
AUTH_LOGIN = '/api/v1/auth/login/'
AUTH_REFRESH = '/api/v1/auth/refresh/'
AUTH_ME = '/api/v1/auth/me/'
GOOGLE = '/api/v1/auth/google/'
GOOGLE_PREAUTH = '/api/v1/auth/google/preauthorized/'
CHANGE_PASSWORD = '/api/v1/auth/change-password/'
PASSWORD = 'SecurePass123!'

SETTINGS = dict(
    ADMIN_LOGIN_FAILURE_DELAY_SECONDS=0,
    MFA_BOOTSTRAP_ENABLED=True,
    MFA_ENCRYPTION_KEY='7JfNO8sPUPPSnXJOi2zIZqCBGmmGfgfSfzLfnHzxU0I=',
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)


def _staff(email='admin@mirubro.com', role='superadmin', totp_secret=None, mfa=False):
    user = User.objects.create_user(username=email, email=email, password=PASSWORD)
    updates = dict(is_platform_staff=True, internal_role=role)
    if totp_secret:
        updates.update(mfa_secret_encrypted=encrypt_secret(totp_secret), mfa_enabled=True)
    elif mfa:
        updates.update(mfa_enabled=True)
    AccountProfile.objects.filter(user=user).update(**updates)
    return User.objects.get(pk=user.pk)


def _cookie_client(access=None, refresh=None) -> APIClient:
    client = APIClient()
    if access is not None:
        client.cookies['access_token'] = str(access)
    if refresh is not None:
        client.cookies['refresh_token'] = str(refresh)
    return client


def _mfa_client(user) -> APIClient:
    return _cookie_client(access=issue_admin_tokens(user, auth_method=AUTH_METHOD_TOTP).access)


@override_settings(**SETTINGS)
class AdminApiIdentityTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_real_mfa_login_opens_admin_api(self):
        secret = generate_totp_secret()
        _staff(totp_secret=secret)
        client = APIClient()
        step1 = client.post(ADMIN_LOGIN, {'email': 'admin@mirubro.com', 'password': PASSWORD}, format='json')
        step2 = client.post(MFA_VERIFY, {
            'mfa_token': step1.json()['mfa_token'],
            'otp_code': pyotp.TOTP(secret, digits=6, interval=30).now(),
        }, format='json')
        self.assertEqual(step2.status_code, 200)
        self.assertEqual(client.get(ADMIN_ME).status_code, 200)

    def test_commercial_token_is_rejected(self):
        user = _staff(mfa=True)
        client = _cookie_client(access=AccessToken.for_user(user))
        self.assertEqual(client.get(ADMIN_ME).status_code, 403)
        bearer = APIClient()
        bearer.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(user)}')
        self.assertEqual(bearer.get(ADMIN_ME).status_code, 403)

    def test_legacy_admin_token_without_claims_is_rejected(self):
        user = _staff(mfa=True)
        legacy = RefreshToken.for_user(user).access_token   # pre-01B admin login
        self.assertEqual(_cookie_client(access=legacy).get(ADMIN_ME).status_code, 403)

    def test_bootstrap_token_has_no_panel_access(self):
        user = _staff()
        client = _cookie_client(access=issue_admin_tokens(user, auth_method=AUTH_METHOD_BOOTSTRAP).access)
        self.assertEqual(client.get(ADMIN_ME).status_code, 403)
        self.assertEqual(client.get(ADMIN_CLIENTS).status_code, 403)
        self.assertEqual(client.post(MFA_DISABLE, {'password': PASSWORD}, format='json').status_code, 403)

    def test_expired_access_is_rejected(self):
        user = _staff(mfa=True)
        access = issue_admin_tokens(user, auth_method=AUTH_METHOD_TOTP).access
        access['exp'] = int(time.time()) - 1
        self.assertEqual(_cookie_client(access=access).get(ADMIN_ME).status_code, 401)

    def test_session_past_absolute_limit_is_rejected(self):
        user = _staff(mfa=True)
        client = _mfa_client(user)
        self.assertEqual(client.get(ADMIN_ME).status_code, 200)
        with patch('apps.accounts.platform_permissions.time.time', return_value=time.time() + 4 * 3600 + 1):
            # 01G: tope absoluto vencido = sesión muerta → 401.
            self.assertEqual(client.get(ADMIN_ME).status_code, 401)

    def test_disabled_user_is_rejected(self):
        user = _staff(mfa=True)
        client = _mfa_client(user)
        User.objects.filter(pk=user.pk).update(is_active=False)
        self.assertIn(client.get(ADMIN_ME).status_code, (401, 403))

    def test_revoked_staff_role_or_mfa_is_rejected(self):
        # 01G: rol revocado sigue en 403; MFA reseteado = sesión terminada → 401.
        cases = [
            (dict(is_platform_staff=False), 403),
            (dict(internal_role=None), 403),
            (dict(internal_role='retired_role'), 403),
            (dict(mfa_enabled=False), 401),   # MFA reseteado: la sesión con MFA deja de valer
        ]
        for i, (change, expected) in enumerate(cases):
            user = _staff(email=f'a{i}@mirubro.com', mfa=True)
            client = _mfa_client(user)
            self.assertEqual(client.get(ADMIN_ME).status_code, 200)
            AccountProfile.objects.filter(user=user).update(**change)
            self.assertEqual(client.get(ADMIN_ME).status_code, expected, change)

    def test_django_session_is_rejected(self):
        user = _staff(mfa=True)
        client = APIClient()
        client.force_login(user)
        self.assertEqual(client.get(ADMIN_ME).status_code, 403)

    def test_role_permissions_still_apply(self):
        support = _staff(email='support@mirubro.com', role='support_agent', mfa=True)
        client = _mfa_client(support)
        self.assertEqual(client.get(ADMIN_ME).status_code, 200)
        biz = Business.objects.create(name='Biz')
        self.assertEqual(client.get(f'/api/v1/platform-admin/clients/{biz.pk}/ai-usage/').status_code, 403)


@override_settings(**SETTINGS)
class BootstrapEnrollmentTests(TestCase):
    def setUp(self):
        cache.clear()

    def _bootstrap_login(self):
        client = APIClient()
        resp = client.post(ADMIN_LOGIN, {'email': 'admin@mirubro.com', 'password': PASSWORD}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertIs(AccessToken(resp.cookies['access_token'].value)['mfa'], False)
        return client

    def test_enrollment_completes_mfa_for_the_session(self):
        _staff()
        client = self._bootstrap_login()
        auth_time = AccessToken(client.cookies['access_token'].value)['auth_time']
        self.assertEqual(client.get(ADMIN_ME).status_code, 403)

        enroll = client.post(MFA_ENROLL)
        self.assertEqual(enroll.status_code, 200)
        otp = pyotp.TOTP(enroll.json()['secret'], digits=6, interval=30).now()
        confirm = client.post(MFA_CONFIRM, {'otp_code': otp}, format='json')
        self.assertEqual(confirm.status_code, 200)

        access = AccessToken(confirm.cookies['access_token'].value)
        refresh = RefreshToken(confirm.cookies['refresh_token'].value)
        self.assertIs(access['mfa'], True)
        self.assertEqual(access['auth_method'], AUTH_METHOD_TOTP)
        self.assertEqual(access['auth_time'], auth_time)            # mismo login original
        self.assertEqual(refresh['exp'], auth_time + 4 * 3600)       # mismo tope absoluto
        self.assertEqual(client.get(ADMIN_ME).status_code, 200)

    @override_settings(MFA_BOOTSTRAP_ENABLED=False)
    def test_bootstrap_disabled_closes_enrollment_for_bootstrap_tokens(self):
        user = _staff()
        client = _cookie_client(access=issue_admin_tokens(user, auth_method=AUTH_METHOD_BOOTSTRAP).access)
        self.assertEqual(client.post(MFA_ENROLL).status_code, 403)
        # Y el login sin MFA tampoco emite nada.
        resp = APIClient().post(ADMIN_LOGIN, {'email': 'admin@mirubro.com', 'password': PASSWORD}, format='json')
        self.assertEqual(resp.status_code, 403)
        self.assertNotIn('access_token', resp.cookies)

    def test_bootstrap_closes_once_any_staff_has_mfa(self):
        user = _staff()
        client = _cookie_client(access=issue_admin_tokens(user, auth_method=AUTH_METHOD_BOOTSTRAP).access)
        _staff(email='other@mirubro.com', mfa=True)
        self.assertEqual(client.post(MFA_ENROLL).status_code, 403)

    def test_confirm_otp_cannot_be_replayed_at_login(self):
        _staff()
        client = self._bootstrap_login()
        secret = client.post(MFA_ENROLL).json()['secret']
        otp = pyotp.TOTP(secret, digits=6, interval=30).now()
        self.assertEqual(client.post(MFA_CONFIRM, {'otp_code': otp}, format='json').status_code, 200)
        step1 = APIClient().post(ADMIN_LOGIN, {'email': 'admin@mirubro.com', 'password': PASSWORD}, format='json')
        replay = APIClient().post(MFA_VERIFY, {'mfa_token': step1.json()['mfa_token'], 'otp_code': otp}, format='json')
        self.assertEqual(replay.status_code, 400)


@override_settings(**SETTINGS)
class CommercialLoginBlockedForStaffTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_password_login_rejected_without_session_or_business(self):
        _staff(mfa=True)
        before = Business.objects.count()
        resp = APIClient().post(AUTH_LOGIN, {'email': 'admin@mirubro.com', 'password': PASSWORD}, format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json(), {'detail': 'Credenciales inválidas'})
        self.assertNotIn('access_token', resp.cookies)
        self.assertEqual(Business.objects.count(), before)

    def test_password_login_for_commercial_user_unchanged(self):
        User.objects.create_user(username='owner@example.com', email='owner@example.com', password=PASSWORD)
        resp = APIClient().post(AUTH_LOGIN, {'email': 'owner@example.com', 'password': PASSWORD}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('access_token', resp.cookies)

    @patch('apps.accounts.google_oauth_service.GoogleOAuthService.verify_token')
    def test_google_login_rejected_and_sub_not_linked(self, verify):
        user = _staff(mfa=True)
        verify.return_value = GoogleVerifyResult(valid=True, payload=GoogleTokenPayload(
            sub='google-sub-staff', email=user.email, email_verified=True,
            name='A', given_name='A', family_name='B', picture=''))
        resp = APIClient().post(GOOGLE, {'credential': 'x'}, format='json')
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()['code'], 'platform_staff_commercial_login_blocked')
        self.assertNotIn('access_token', resp.cookies)
        self.assertFalse(AccountProfile.objects.get(user=user).google_sub)

    @patch('apps.accounts.google_oauth_service.GoogleOAuthService.verify_token')
    def test_google_login_with_already_linked_sub_rejected(self, verify):
        user = _staff(mfa=True)
        AccountProfile.objects.filter(user=user).update(google_sub='google-sub-staff')
        verify.return_value = GoogleVerifyResult(valid=True, payload=GoogleTokenPayload(
            sub='google-sub-staff', email=user.email, email_verified=True,
            name='A', given_name='A', family_name='B', picture=''))
        resp = APIClient().post(GOOGLE, {'credential': 'x'}, format='json')
        self.assertEqual(resp.status_code, 403)
        self.assertNotIn('access_token', resp.cookies)

    @patch('apps.accounts.google_oauth_service.GoogleOAuthService.verify_token')
    def test_google_preauthorized_rejected_even_with_owner_membership(self, verify):
        user = _staff(mfa=True)
        AccountProfile.objects.filter(user=user).update(google_sub='google-sub-staff')
        Membership.objects.bulk_create([Membership(user=user, business=Business.objects.create(name='Biz'), role='owner')])
        verify.return_value = GoogleVerifyResult(valid=True, payload=GoogleTokenPayload(
            sub='google-sub-staff', email=user.email, email_verified=True,
            name='A', given_name='A', family_name='B', picture=''))
        resp = APIClient().post(GOOGLE_PREAUTH, {'credential': 'x'}, format='json')
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json()['code'], 'google_account_not_authorized')
        self.assertNotIn('access_token', resp.cookies)

    def test_change_password_keeps_admin_session_and_issues_no_commercial_one(self):
        # ADMIN-AUTH-01E: el token de admin ya no autentica en endpoints
        # comerciales; change-password lo ve anónimo (401) y no cambia nada.
        user = _staff(mfa=True)
        AccountProfile.objects.filter(user=user).update(account_mode=AccountProfile.AccountMode.PERSONAL)
        client = _mfa_client(user)
        admin_access = client.cookies['access_token'].value
        with patch('apps.accounts.views.EmailService.send_password_changed_email'):
            resp = client.post(CHANGE_PASSWORD, {
                'current_password': PASSWORD, 'new_password': 'OtraClave123!'}, format='json')
        self.assertEqual(resp.status_code, 401)
        self.assertTrue(User.objects.get(pk=user.pk).check_password(PASSWORD))
        self.assertNotIn('access_token', resp.cookies)
        self.assertEqual(client.cookies['access_token'].value, admin_access)
        self.assertEqual(client.get(ADMIN_ME).status_code, 200)


@override_settings(**SETTINGS)
class CommercialRefreshTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_admin_refresh_rejected_without_touching_admin_cookies(self):
        user = _staff(mfa=True)
        pair = issue_admin_tokens(user, auth_method=AUTH_METHOD_TOTP)
        resp = _cookie_client(refresh=pair.refresh).post(AUTH_REFRESH)
        self.assertEqual(resp.status_code, 401)
        self.assertNotIn('refresh_token', resp.cookies)
        self.assertNotIn('access_token', resp.cookies)
        self.assertFalse(BlacklistedToken.objects.filter(token__jti=pair.refresh['jti']).exists())

    def test_admin_bootstrap_refresh_also_rejected(self):
        user = _staff()
        pair = issue_admin_tokens(user, auth_method=AUTH_METHOD_BOOTSTRAP)
        self.assertEqual(_cookie_client(refresh=pair.refresh).post(AUTH_REFRESH).status_code, 401)

    def test_legacy_commercial_refresh_of_staff_rejected_and_cleared(self):
        user = _staff(mfa=True)
        resp = _cookie_client(refresh=RefreshToken.for_user(user)).post(AUTH_REFRESH)
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.cookies['refresh_token'].value, '')

    def test_commercial_refresh_unchanged(self):
        user = User.objects.create_user(username='owner@example.com', email='owner@example.com', password=PASSWORD)
        Membership.objects.bulk_create([Membership(user=user, business=Business.objects.create(name='Biz'), role='owner')])
        resp = _cookie_client(refresh=RefreshToken.for_user(user)).post(AUTH_REFRESH)
        self.assertEqual(resp.status_code, 200)
        new_refresh = RefreshToken(resp.cookies['refresh_token'].value)
        self.assertNotIn('token_scope', new_refresh.payload)
