"""
ADMIN-AUTH-01A — reproducción (solo auditoría; NO forma parte del repo).

Cada test documenta un hecho observado; los asserts describen el
comportamiento ACTUAL (no el deseado).
"""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from apps.accounts.admin_mfa import encrypt_secret, generate_totp_secret
from apps.accounts.models import AccountProfile, Membership
from apps.business.models import Business

User = get_user_model()

ADMIN_LOGIN = '/api/v1/platform-admin/auth/login/'
ADMIN_LOGOUT = '/api/v1/platform-admin/auth/logout/'
ADMIN_ME = '/api/v1/platform-admin/me/'
AUTH_LOGIN = '/api/v1/auth/login/'
AUTH_ME = '/api/v1/auth/me/'
AUTH_REFRESH = '/api/v1/auth/refresh/'
PASSWORD = 'SecurePass123!'


def _staff(email='admin@mirubro.com', mfa=False):
    user = User.objects.create_user(username=email, email=email, password=PASSWORD,
                                    first_name='Ana', last_name='Admin')
    profile, _ = AccountProfile.objects.get_or_create(user=user)
    profile.is_platform_staff = True
    profile.internal_role = 'superadmin'
    if mfa:
        profile.mfa_secret_encrypted = encrypt_secret(generate_totp_secret())
        profile.mfa_enabled = True
    profile.save()
    return user


SETTINGS = dict(
    ADMIN_LOGIN_FAILURE_DELAY_SECONDS=0,
    MFA_BOOTSTRAP_ENABLED=True,
    MFA_ENCRYPTION_KEY='7JfNO8sPUPPSnXJOi2zIZqCBGmmGfgfSfzLfnHzxU0I=',
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)


@override_settings(**SETTINGS)
class R1TokenLifetimes(TestCase):
    def setUp(self):
        cache.clear()
        _staff()
        self.client = APIClient()

    def test_r1_admin_login_cookie_and_jwt_lifetimes(self):
        resp = self.client.post(ADMIN_LOGIN, {'email': 'admin@mirubro.com', 'password': PASSWORD}, format='json')
        self.assertEqual(resp.status_code, 200)
        access_cookie = resp.cookies['access_token']
        refresh_cookie = resp.cookies['refresh_token']
        access = AccessToken(access_cookie.value)
        refresh = RefreshToken(refresh_cookie.value)
        print('\n[R1] access cookie max-age =', access_cookie['max-age'],
              '| access JWT exp-iat =', access['exp'] - access['iat'],
              '| refresh cookie max-age =', refresh_cookie['max-age'],
              '| refresh JWT exp-iat =', refresh['exp'] - refresh['iat'])
        self.assertEqual(int(access_cookie['max-age']), 15 * 60)
        self.assertEqual(access['exp'] - access['iat'], 15 * 60)
        self.assertEqual(int(refresh_cookie['max-age']), 4 * 3600)
        # El JWT de refresh vale 7 días en el servidor aunque la cookie diga 4 h.
        self.assertEqual(refresh['exp'] - refresh['iat'], 7 * 24 * 3600)


@override_settings(**SETTINGS)
class R2ExpiredAccessIsLogout(TestCase):
    """Tras 15 min el navegador descarta access_token; el SSR solo reenvía refresh_token."""

    def setUp(self):
        cache.clear()
        self.user = _staff()
        Membership.objects.create(user=self.user, business=Business.objects.create(name='X'), role='owner')

    def test_r2_only_refresh_cookie_gives_401_on_both_me(self):
        client = APIClient()
        client.cookies['refresh_token'] = str(RefreshToken.for_user(self.user))
        r_admin = client.get(ADMIN_ME)
        r_auth = client.get(AUTH_ME)
        print('\n[R2] solo refresh cookie -> platform-admin/me', r_admin.status_code, '| auth/me', r_auth.status_code)
        self.assertEqual(r_admin.status_code, 401)
        self.assertEqual(r_auth.status_code, 401)

    def test_r2_expired_access_jwt_gives_401(self):
        token = AccessToken.for_user(self.user)
        token.set_exp(from_time=timezone.now() - timedelta(minutes=16))
        client = APIClient()
        client.cookies['access_token'] = str(token)
        r = client.get(ADMIN_ME)
        print('\n[R2b] access vencido -> platform-admin/me', r.status_code)
        self.assertEqual(r.status_code, 401)

    def test_r2_refresh_would_recover_session(self):
        client = APIClient()
        client.cookies['refresh_token'] = str(RefreshToken.for_user(self.user))
        r = client.post(AUTH_REFRESH)
        self.assertEqual(r.status_code, 200)
        r2 = client.get(ADMIN_ME)
        print('\n[R2c] tras POST auth/refresh -> platform-admin/me', r2.status_code,
              '| refresh cookie max-age nueva =', r.cookies['refresh_token']['max-age'])
        self.assertEqual(r2.status_code, 200)
        # La renovación comercial le da al admin una cookie de 7 días (no 4 h).
        self.assertEqual(int(r.cookies['refresh_token']['max-age']), 7 * 24 * 3600)


@override_settings(**SETTINGS)
class R3ConcurrentRefresh(TestCase):
    def setUp(self):
        cache.clear()
        self.user = _staff()

    def test_r3_second_tab_same_refresh_is_rejected_and_clears_cookies(self):
        raw = str(RefreshToken.for_user(self.user))
        tab1, tab2 = APIClient(), APIClient()
        tab1.cookies['refresh_token'] = raw
        tab2.cookies['refresh_token'] = raw
        r1 = tab1.post(AUTH_REFRESH)
        r2 = tab2.post(AUTH_REFRESH)
        print('\n[R3] refresh concurrente: pestaña1', r1.status_code, '| pestaña2', r2.status_code,
              '| pestaña2 borra cookies:', r2.cookies['refresh_token'].value == '')
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 401)
        self.assertEqual(r2.cookies['refresh_token'].value, '')


@override_settings(**SETTINGS)
class R4AdminLogoutDoesNotRevoke(TestCase):
    def setUp(self):
        cache.clear()
        _staff()

    def test_r4_refresh_still_valid_after_admin_logout(self):
        client = APIClient()
        resp = client.post(ADMIN_LOGIN, {'email': 'admin@mirubro.com', 'password': PASSWORD}, format='json')
        raw_refresh = resp.cookies['refresh_token'].value
        client.post(ADMIN_LOGOUT)
        attacker = APIClient()
        attacker.cookies['refresh_token'] = raw_refresh
        r = attacker.post(AUTH_REFRESH)
        print('\n[R4] refresh tras logout admin ->', r.status_code)
        self.assertEqual(r.status_code, 200)


@override_settings(**SETTINGS)
class R5CommercialPathForStaff(TestCase):
    def setUp(self):
        cache.clear()

    def test_r5_auth_me_creates_hq_business_for_staff_without_membership(self):
        user = _staff()
        client = APIClient()
        client.cookies['access_token'] = str(AccessToken.for_user(user))
        before = Business.objects.count()
        r = client.get(AUTH_ME)
        hq = list(Business.objects.filter(memberships__user=user).values_list('name', 'status'))
        print('\n[R5] auth/me con staff sin membership ->', r.status_code,
              '| negocios creados:', Business.objects.count() - before, hq)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Business.objects.count() - before, 1)
        self.assertTrue(hq[0][0].endswith(' HQ'))

    def test_r5_commercial_login_skips_mfa_and_token_opens_admin_api(self):
        _staff(email='mfa@mirubro.com', mfa=True)
        client = APIClient()
        r_admin = client.post(ADMIN_LOGIN, {'email': 'mfa@mirubro.com', 'password': PASSWORD}, format='json')
        self.assertTrue(r_admin.json().get('mfa_required'))
        client2 = APIClient()
        r = client2.post(AUTH_LOGIN, {'email': 'mfa@mirubro.com', 'password': PASSWORD}, format='json')
        me = client2.get(ADMIN_ME)
        print('\n[R5b] staff con MFA: login admin pide MFA =', r_admin.json().get('mfa_required'),
              '| login comercial ->', r.status_code, '| platform-admin/me ->', me.status_code)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(me.status_code, 200)
