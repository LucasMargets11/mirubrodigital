"""
ADMIN-AUTH-01F — vencimientos expuestos al panel para la renovación automática.

/platform-admin/me/ y /platform-admin/auth/refresh/ devuelven exp del access,
tope absoluto y hora del servidor; nunca un token.
"""
import time

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.accounts.admin_tokens import AUTH_METHOD_TOTP, admin_session_timing, issue_admin_tokens
from apps.accounts.models import AccountProfile

User = get_user_model()

ADMIN_ME = '/api/v1/platform-admin/me/'
REFRESH = '/api/v1/platform-admin/auth/refresh/'

SETTINGS = dict(
    MFA_BOOTSTRAP_ENABLED=True,
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)


@override_settings(**SETTINGS)
class AdminSessionTimingTests(TestCase):
    def setUp(self):
        cache.clear()
        user = User.objects.create_user(username='a@mirubro.com', email='a@mirubro.com', password='x')
        AccountProfile.objects.filter(user=user).update(
            is_platform_staff=True, internal_role='superadmin', mfa_enabled=True,
        )
        self.user = User.objects.get(pk=user.pk)

    def _client(self, tokens):
        client = APIClient()
        client.cookies['access_token'] = str(tokens.access)
        client.cookies['refresh_token'] = str(tokens.refresh)
        return client

    def test_me_exposes_timing_and_no_tokens(self):
        auth_time = int(time.time()) - 600
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP, auth_time=auth_time)
        resp = self._client(tokens).get(ADMIN_ME)
        self.assertEqual(resp.status_code, 200)
        auth = resp.data['auth']
        self.assertEqual(auth['access_expires_at'], tokens.access['exp'])
        self.assertEqual(auth['session_expires_at'], auth_time + 4 * 3600)
        self.assertAlmostEqual(auth['server_time'], int(time.time()), delta=5)
        self.assertNotIn(str(tokens.access), str(resp.content))
        self.assertNotIn(str(tokens.refresh), str(resp.content))

    def test_refresh_returns_server_time(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        resp = self._client(tokens).post(REFRESH)
        self.assertEqual(resp.status_code, 200)
        self.assertAlmostEqual(resp.data['server_time'], int(time.time()), delta=5)
        self.assertEqual(set(resp.data), {'status', 'access_expires_at', 'session_expires_at', 'server_time'})

    def test_timing_is_none_for_non_admin_tokens(self):
        from rest_framework_simplejwt.tokens import AccessToken
        self.assertIsNone(admin_session_timing(AccessToken.for_user(self.user)))
        self.assertIsNone(admin_session_timing(None))
