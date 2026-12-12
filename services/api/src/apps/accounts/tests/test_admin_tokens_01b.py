"""
ADMIN-AUTH-01B — Identidad y vigencia de tokens de Platform Admin.

Emisión por los tres caminos de login de admin (bootstrap, TOTP, recovery),
claims verificables, expiración absoluta de 4 h en el servidor, coherencia
token/cookie y que los tokens comerciales no cambian.
"""
import base64
import json
import time
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from apps.accounts.admin_mfa import encrypt_secret, generate_totp_secret, hash_recovery_code
from apps.accounts.admin_tokens import (
    AUTH_METHOD_BOOTSTRAP,
    AUTH_METHOD_RECOVERY_CODE,
    AUTH_METHOD_TOTP,
    TOKEN_SCOPE_PLATFORM_ADMIN,
    issue_admin_tokens,
    read_admin_identity,
)
from apps.accounts.models import AccountProfile

User = get_user_model()

ADMIN_LOGIN = '/api/v1/platform-admin/auth/login/'
MFA_VERIFY = '/api/v1/platform-admin/auth/mfa-verify/'
MFA_RECOVERY = '/api/v1/platform-admin/auth/mfa-recovery/'
AUTH_LOGIN = '/api/v1/auth/login/'
PASSWORD = 'SecurePass123!'
FOUR_HOURS = 4 * 3600
FIFTEEN_MIN = 15 * 60

ADMIN_SETTINGS = dict(
    ADMIN_LOGIN_FAILURE_DELAY_SECONDS=0,
    MFA_BOOTSTRAP_ENABLED=True,
    MFA_ENCRYPTION_KEY='7JfNO8sPUPPSnXJOi2zIZqCBGmmGfgfSfzLfnHzxU0I=',
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)


def _staff(email='admin@mirubro.com', totp_secret=None):
    user = User.objects.create_user(username=email, email=email, password=PASSWORD)
    profile, _ = AccountProfile.objects.get_or_create(user=user)
    profile.is_platform_staff = True
    profile.internal_role = 'superadmin'
    if totp_secret:
        profile.mfa_secret_encrypted = encrypt_secret(totp_secret)
        profile.mfa_enabled = True
        profile.mfa_recovery_codes = [hash_recovery_code('AAAA1111')]
    profile.save()
    return user


class _CookieAssertions:
    def assert_admin_session(self, resp, *, method, mfa, amr, before, after):
        self.assertEqual(resp.status_code, 200, resp.content)
        access_cookie = resp.cookies['access_token']
        refresh_cookie = resp.cookies['refresh_token']
        access = AccessToken(access_cookie.value)      # firma + exp verificados
        refresh = RefreshToken(refresh_cookie.value)

        for token in (access, refresh):
            self.assertEqual(token['token_scope'], TOKEN_SCOPE_PLATFORM_ADMIN)
            self.assertEqual(token['admin_claims_version'], 1)
            self.assertEqual(token['auth_method'], method)
            self.assertIs(token['mfa'], mfa)
            self.assertEqual(token['amr'], amr)
            self.assertTrue(before <= token['auth_time'] <= after)
            identity = read_admin_identity(token)
            self.assertIsNotNone(identity)
            self.assertEqual(identity.mfa, mfa)

        self.assertEqual(access['auth_time'], refresh['auth_time'])
        # access 15 min; refresh absoluto = auth_time + 4 h (servidor).
        self.assertEqual(access['exp'] - access['iat'], FIFTEEN_MIN)
        self.assertEqual(refresh['exp'], refresh['auth_time'] + FOUR_HOURS)
        # Cookies coherentes con el exp de cada token (tolerancia de reloj 2 s).
        self.assertAlmostEqual(int(access_cookie['max-age']), access['exp'] - after, delta=2)
        self.assertAlmostEqual(int(refresh_cookie['max-age']), refresh['exp'] - after, delta=2)
        self.assertLessEqual(int(refresh_cookie['max-age']), FOUR_HOURS)
        # El registro de blacklist ve la misma vigencia que el JWT.
        outstanding = OutstandingToken.objects.get(jti=refresh['jti'])
        self.assertEqual(int(outstanding.expires_at.timestamp()), refresh['exp'])
        return access, refresh


@override_settings(**ADMIN_SETTINGS)
class AdminLoginEmissionTests(_CookieAssertions, TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def test_bootstrap_login_is_not_marked_as_mfa(self):
        _staff()
        before = int(time.time())
        resp = self.client.post(ADMIN_LOGIN, {'email': 'admin@mirubro.com', 'password': PASSWORD}, format='json')
        after = int(time.time())
        self.assert_admin_session(resp, method=AUTH_METHOD_BOOTSTRAP, mfa=False, amr=['pwd'],
                                  before=before, after=after)

    def test_totp_login_marks_mfa(self):
        import pyotp
        secret = generate_totp_secret()
        _staff(totp_secret=secret)
        before = int(time.time())
        step1 = self.client.post(ADMIN_LOGIN, {'email': 'admin@mirubro.com', 'password': PASSWORD}, format='json')
        self.assertNotIn('access_token', step1.cookies)
        resp = self.client.post(MFA_VERIFY, {
            'mfa_token': step1.json()['mfa_token'],
            'otp_code': pyotp.TOTP(secret, digits=6, interval=30).now(),
        }, format='json')
        after = int(time.time())
        self.assert_admin_session(resp, method=AUTH_METHOD_TOTP, mfa=True, amr=['pwd', 'otp'],
                                  before=before, after=after)

    def test_recovery_code_login_marks_mfa(self):
        _staff(totp_secret=generate_totp_secret())
        before = int(time.time())
        step1 = self.client.post(ADMIN_LOGIN, {'email': 'admin@mirubro.com', 'password': PASSWORD}, format='json')
        resp = self.client.post(MFA_RECOVERY, {
            'mfa_token': step1.json()['mfa_token'], 'recovery_code': 'AAAA1111',
        }, format='json')
        after = int(time.time())
        self.assert_admin_session(resp, method=AUTH_METHOD_RECOVERY_CODE, mfa=True,
                                  amr=['pwd', 'recovery'], before=before, after=after)


@override_settings(**ADMIN_SETTINGS)
class CommercialTokensUnchangedTests(TestCase):
    def test_commercial_login_tokens_have_no_admin_claims_and_keep_lifetimes(self):
        User.objects.create_user(username='owner@example.com', email='owner@example.com', password=PASSWORD)
        resp = APIClient().post(AUTH_LOGIN, {'email': 'owner@example.com', 'password': PASSWORD}, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        access = AccessToken(resp.cookies['access_token'].value)
        refresh = RefreshToken(resp.cookies['refresh_token'].value)
        for token in (access, refresh):
            for claim in ('token_scope', 'admin_claims_version', 'auth_time', 'auth_method', 'mfa', 'amr'):
                self.assertNotIn(claim, token.payload)
            self.assertIsNone(read_admin_identity(token))
        self.assertEqual(access['exp'] - access['iat'], FIFTEEN_MIN)
        self.assertEqual(refresh['exp'] - refresh['iat'], 7 * 24 * 3600)
        self.assertEqual(int(resp.cookies['refresh_token']['max-age']), 7 * 24 * 3600)


class IssueAdminTokensTests(TestCase):
    def setUp(self):
        self.user = _staff()

    def test_absolute_expiry_is_anchored_to_original_login(self):
        auth_time = int(time.time()) - 3 * 3600   # login hace 3 h
        pair = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP, auth_time=auth_time)
        self.assertEqual(pair.refresh['exp'], auth_time + FOUR_HOURS)
        self.assertEqual(pair.refresh['auth_time'], auth_time)
        self.assertAlmostEqual(pair.refresh_max_age(), 3600, delta=2)
        self.assertEqual(pair.access['exp'] - pair.access['iat'], FIFTEEN_MIN)

    def test_access_never_outlives_the_session(self):
        auth_time = int(time.time()) - FOUR_HOURS + 300   # quedan 5 min
        pair = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP, auth_time=auth_time)
        self.assertEqual(pair.access['exp'], pair.refresh['exp'])
        self.assertLessEqual(pair.access_max_age(), 300)

    def test_expired_session_cannot_be_issued(self):
        with self.assertRaises(ValueError):
            issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP,
                               auth_time=int(time.time()) - FOUR_HOURS - 1)

    def test_unknown_method_rejected(self):
        with self.assertRaises(ValueError):
            issue_admin_tokens(self.user, auth_method='password')

    def test_server_rejects_refresh_after_four_hours(self):
        pair = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        token = RefreshToken(str(pair.refresh))
        token.check_exp(current_time=timezone.now() + timedelta(hours=4) - timedelta(seconds=5))
        with self.assertRaises(TokenError):
            token.check_exp(current_time=timezone.now() + timedelta(hours=4, seconds=5))

    @override_settings(ADMIN_REFRESH_TOKEN_HOURS=2, ADMIN_ACCESS_TOKEN_MINUTES=10)
    def test_lifetimes_follow_settings(self):
        pair = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        self.assertEqual(pair.refresh['exp'], pair.refresh['auth_time'] + 2 * 3600)
        self.assertEqual(pair.access['exp'] - pair.access['iat'], 600)


class ClaimsIntegrityTests(TestCase):
    def setUp(self):
        self.user = _staff()

    def test_tampered_claim_breaks_signature(self):
        raw = str(issue_admin_tokens(self.user, auth_method=AUTH_METHOD_BOOTSTRAP).access)
        header, payload, signature = raw.split('.')
        data = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        data['mfa'] = True
        forged = base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b'=').decode()
        with self.assertRaises(TokenError):
            AccessToken(f'{header}.{forged}.{signature}')

    def test_read_admin_identity_is_strict(self):
        good = dict(issue_admin_tokens(self.user, auth_method=AUTH_METHOD_BOOTSTRAP).access.payload)
        self.assertIsNotNone(read_admin_identity(good))
        broken = [
            {**good, 'mfa': True},                       # bootstrap nunca es MFA
            {**good, 'amr': ['pwd', 'otp']},
            {**good, 'admin_claims_version': 2},
            {**good, 'auth_time': str(good['auth_time'])},
            {**good, 'auth_method': 'password'},
            {**good, 'token_scope': 'commercial'},
            {k: v for k, v in good.items() if k != 'auth_time'},
            {k: v for k, v in good.items() if k != 'mfa'},
        ]
        for payload in broken:
            self.assertIsNone(read_admin_identity(payload), payload)
