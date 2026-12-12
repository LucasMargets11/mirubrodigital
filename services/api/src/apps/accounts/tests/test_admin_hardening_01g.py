"""
ADMIN-AUTH-01G — Hardening de la autenticación de Platform Admin.

- Sin vigencia residual: un access vale solo si su sesión (sid) tiene un
  refresh de admin vivo → logout, reset de MFA y cambio de contraseña lo
  cortan en el acto (también el de una renovación tardía).
- Re-enrolar MFA no reactiva sesiones anteriores (revocación + huella `cfp`
  con el instante de enrolamiento), ni siquiera si el reset fue por fuera de
  las vistas.
- Origen (CSRF): POST con cookies desde un Origin/Referer ajeno → 403.
- Bootstrap de MFA: check de deploy y regla fail-closed.
- Flujos completos por HTTP: login + TOTP, recuperación, bootstrap +
  enrolamiento, renovación, logout.
- Carreras reales sobre PostgreSQL entre logout, cambio de contraseña,
  reset de MFA y renovación.
"""
import threading
import time
from datetime import timedelta
from unittest.mock import patch

import pyotp
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts import admin_sessions
from apps.accounts.admin_mfa import encrypt_secret, generate_recovery_codes, generate_totp_secret, hash_recovery_code
from apps.accounts.admin_sessions import admin_session_is_live
from apps.accounts.admin_tokens import AUTH_METHOD_TOTP, SESSION_ID_CLAIM, issue_admin_tokens
from apps.accounts.checks import check_admin_mfa_bootstrap
from apps.accounts.models import AccountProfile

User = get_user_model()

LOGIN = '/api/v1/platform-admin/auth/login/'
MFA_VERIFY = '/api/v1/platform-admin/auth/mfa-verify/'
MFA_RECOVERY = '/api/v1/platform-admin/auth/mfa-recovery/'
MFA_ENROLL = '/api/v1/platform-admin/auth/mfa-enroll/'
MFA_CONFIRM = '/api/v1/platform-admin/auth/mfa-confirm/'
MFA_DISABLE = '/api/v1/platform-admin/auth/mfa-disable/'
REFRESH = '/api/v1/platform-admin/auth/refresh/'
LOGOUT = '/api/v1/platform-admin/auth/logout/'
CHANGE = '/api/v1/platform-admin/auth/change-password/'
ADMIN_ME = '/api/v1/platform-admin/me/'
AUTH_ME = '/api/v1/auth/me/'
PASSWORD = 'SecurePass123!'
NEW_PASSWORD = 'Otra-Clave-Larga-2026'
MFA_KEY = '7JfNO8sPUPPSnXJOi2zIZqCBGmmGfgfSfzLfnHzxU0I='
PANEL = 'https://admin.mirubro.test'

SETTINGS = dict(
    ADMIN_LOGIN_FAILURE_DELAY_SECONDS=0,
    MFA_BOOTSTRAP_ENABLED=False,
    MFA_ENCRYPTION_KEY=MFA_KEY,
    CORS_ALLOWED_ORIGINS=[PANEL],
    CSRF_TRUSTED_ORIGINS=[PANEL],
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)


def _staff(email='admin@mirubro.com', role='superadmin', mfa=True):
    user = User.objects.create_user(username=email, email=email, password=PASSWORD)
    secret = generate_totp_secret()
    with override_settings(MFA_ENCRYPTION_KEY=MFA_KEY):
        encrypted = encrypt_secret(secret)
    AccountProfile.objects.filter(user=user).update(
        is_platform_staff=True, internal_role=role, mfa_enabled=mfa,
        mfa_secret_encrypted=encrypted if mfa else None,
        mfa_enrolled_at=timezone.now() if mfa else None,
    )
    return User.objects.get(pk=user.pk), secret


def _client(tokens=None, *, access=None, refresh=None, origin=None, referer=None) -> APIClient:
    headers = {}
    if origin is not None:
        headers['HTTP_ORIGIN'] = origin
    if referer is not None:
        headers['HTTP_REFERER'] = referer
    client = APIClient(**headers)
    if tokens is not None:
        access, refresh = tokens.access, tokens.refresh
    if access is not None:
        client.cookies['access_token'] = str(access)
    if refresh is not None:
        client.cookies['refresh_token'] = str(refresh)
    return client


def _blacklisted(token) -> bool:
    return BlacklistedToken.objects.filter(token__jti=token['jti']).exists()


def _me(access) -> int:
    return _client(access=access).get(ADMIN_ME).status_code


def _no_live_admin_session(user) -> bool:
    for ot in OutstandingToken.objects.filter(user=user):
        refresh = RefreshToken(ot.token, verify=False)
        if refresh.get(SESSION_ID_CLAIM) and admin_session_is_live(user.pk, refresh[SESSION_ID_CLAIM]):
            return False
    return True


@override_settings(**SETTINGS)
class AdminAccessBoundToSessionTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.secret = _staff()
        self.tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        self.other = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)

    def test_logout_kills_access_of_that_session_only(self):
        self.assertEqual(_me(self.tokens.access), 200)
        self.assertEqual(_client(self.tokens).post(LOGOUT).status_code, 200)
        self.assertEqual(_me(self.tokens.access), 401)
        self.assertEqual(_me(self.other.access), 200)

    def test_access_survives_rotation_of_its_session(self):
        resp = _client(self.tokens).post(REFRESH)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(_me(self.tokens.access), 200)  # mismo sid, refresh nuevo vivo
        self.assertEqual(_me(resp.cookies['access_token'].value), 200)

    def test_access_without_sid_rejected(self):
        access = self.tokens.access
        del access[SESSION_ID_CLAIM]
        self.assertEqual(_me(access), 401)

    def test_access_dies_when_session_refresh_expires(self):
        OutstandingToken.objects.filter(jti=self.tokens.refresh['jti']).update(
            expires_at=timezone.now() - timedelta(seconds=1),
        )
        self.assertEqual(_me(self.tokens.access), 401)

    def test_mfa_disable_kills_access_and_reenroll_does_not_revive(self):
        resp = _client(self.tokens).post(MFA_DISABLE, {'password': PASSWORD}, format='json')
        self.assertEqual(resp.status_code, 200)
        for tokens in (self.tokens, self.other):
            self.assertEqual(_me(tokens.access), 401)
        # Re-enrolamiento (nuevo secreto e instante).
        AccountProfile.objects.filter(user=self.user).update(
            mfa_enabled=True, mfa_enrolled_at=timezone.now(), mfa_secret_encrypted=encrypt_secret(generate_totp_secret()),
        )
        for tokens in (self.tokens, self.other):
            self.assertEqual(_me(tokens.access), 401)
            self.assertEqual(_client(refresh=tokens.refresh).post(REFRESH).status_code, 401)

    def test_out_of_band_mfa_reset_and_reenroll_does_not_revive(self):
        # Reset por fuera de las vistas (shell/Django admin): nada revocado.
        AccountProfile.objects.filter(user=self.user).update(mfa_enabled=False, mfa_enrolled_at=None)
        self.assertEqual(_me(self.tokens.access), 401)
        AccountProfile.objects.filter(user=self.user).update(
            mfa_enabled=True, mfa_enrolled_at=timezone.now(),
        )
        self.assertEqual(_me(self.tokens.access), 401)  # huella cfp distinta
        resp = _client(refresh=self.tokens.refresh).post(REFRESH)
        self.assertEqual((resp.status_code, resp.data['code']), (401, 'credentials_changed'))
        self.assertTrue(_blacklisted(self.tokens.refresh))

    def test_out_of_band_password_change_kills_everything(self):
        user = User.objects.get(pk=self.user.pk)
        user.set_password(NEW_PASSWORD)
        user.save(update_fields=['password'])
        self.assertEqual(_me(self.tokens.access), 401)
        self.assertEqual(_client(refresh=self.other.refresh).post(REFRESH).status_code, 401)

    def test_change_password_kills_access_of_every_session(self):
        body = {
            'current_password': PASSWORD, 'new_password': NEW_PASSWORD,
            'new_password_confirm': NEW_PASSWORD, 'otp_code': pyotp.TOTP(self.secret).now(),
        }
        self.assertEqual(_client(self.tokens).post(CHANGE, body, format='json').status_code, 200)
        self.assertEqual(_me(self.tokens.access), 401)
        self.assertEqual(_me(self.other.access), 401)
        self.assertTrue(_no_live_admin_session(self.user))

    def test_admin_token_never_opens_commercial_context(self):
        # 01E: /auth/me ignora el token de admin (anónimo) → nunca crea HQ.
        self.assertEqual(_client(self.tokens).get(AUTH_ME).status_code, 401)
        self.assertFalse(self.user.memberships.exists())


@override_settings(**SETTINGS)
class AdminOriginTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.secret = _staff()
        self.tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)

    def _change_body(self):
        return {
            'current_password': PASSWORD, 'new_password': NEW_PASSWORD,
            'new_password_confirm': NEW_PASSWORD, 'otp_code': pyotp.TOTP(self.secret).now(),
        }

    def test_foreign_origin_post_rejected_on_admin_api(self):
        for kwargs in ({'origin': 'https://evil.mirubro.test'}, {'origin': 'null'},
                       {'referer': 'https://evil.mirubro.test/x'}):
            resp = _client(self.tokens, **kwargs).post(CHANGE, self._change_body(), format='json')
            self.assertEqual(resp.status_code, 403, kwargs)
        self.assertTrue(User.objects.get(pk=self.user.pk).check_password(PASSWORD))

    def test_panel_origin_and_non_browser_clients_allowed(self):
        self.assertEqual(
            _client(self.tokens, origin=PANEL).post(REFRESH).status_code, 200,
        )
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        self.assertEqual(_client(tokens, referer=f'{PANEL}/admin/dashboard').post(REFRESH).status_code, 200)
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        self.assertEqual(_client(tokens).post(REFRESH).status_code, 200)

    def test_safe_methods_not_origin_checked(self):
        self.assertEqual(_client(self.tokens, origin='https://evil.mirubro.test').get(ADMIN_ME).status_code, 200)

    def test_foreign_origin_refresh_and_logout_change_nothing(self):
        evil = 'https://evil.mirubro.test'
        resp = _client(self.tokens, origin=evil).post(REFRESH)
        self.assertEqual(resp.status_code, 403)
        self.assertNotIn('access_token', resp.cookies)
        self.assertFalse(_blacklisted(self.tokens.refresh))
        resp = _client(self.tokens, origin=evil).post(LOGOUT)
        self.assertEqual(resp.status_code, 403)
        self.assertNotIn('refresh_token', resp.cookies)
        self.assertEqual(_me(self.tokens.access), 200)

    def test_foreign_origin_login_rejected(self):
        resp = _client(origin='https://evil.mirubro.test').post(
            LOGIN, {'email': self.user.email, 'password': PASSWORD}, format='json',
        )
        self.assertEqual(resp.status_code, 403)
        self.assertNotIn('mfa_token', resp.data)


@override_settings(**SETTINGS)
class AdminBootstrapPolicyTests(TestCase):
    def test_deploy_check_warns_when_bootstrap_enabled_without_debug(self):
        with override_settings(MFA_BOOTSTRAP_ENABLED=True, DEBUG=False):
            self.assertEqual([w.id for w in check_admin_mfa_bootstrap()], ['accounts.W001'])
        with override_settings(MFA_BOOTSTRAP_ENABLED=False, DEBUG=False):
            self.assertEqual(check_admin_mfa_bootstrap(), [])
        with override_settings(MFA_BOOTSTRAP_ENABLED=True, DEBUG=True):
            self.assertEqual(check_admin_mfa_bootstrap(), [])

    def test_bootstrap_disabled_refuses_staff_without_mfa(self):
        user, _ = _staff(mfa=False)
        resp = APIClient().post(LOGIN, {'email': user.email, 'password': PASSWORD}, format='json')
        self.assertEqual(resp.status_code, 403)
        self.assertNotIn('access_token', resp.cookies)

    def test_bootstrap_closes_once_any_staff_has_mfa(self):
        _staff(email='enrolled@mirubro.com')
        user, _ = _staff(email='nuevo@mirubro.com', mfa=False)
        with override_settings(MFA_BOOTSTRAP_ENABLED=True):
            resp = APIClient().post(LOGIN, {'email': user.email, 'password': PASSWORD}, format='json')
        self.assertEqual(resp.status_code, 403)


@override_settings(**SETTINGS)
class AdminAuthEndToEndTests(TestCase):
    """Flujos completos por HTTP, con el Origin del panel."""

    def setUp(self):
        cache.clear()

    def test_login_totp_renew_logout(self):
        user, secret = _staff()
        client = APIClient(HTTP_ORIGIN=PANEL)
        step1 = client.post(LOGIN, {'email': user.email, 'password': PASSWORD}, format='json')
        self.assertTrue(step1.data['mfa_required'])
        self.assertNotIn('access_token', step1.cookies)
        step2 = client.post(MFA_VERIFY, {'mfa_token': step1.data['mfa_token'],
                                         'otp_code': pyotp.TOTP(secret).now()}, format='json')
        self.assertEqual(step2.status_code, 200)
        for name in ('access_token', 'refresh_token'):
            cookie = step2.cookies[name]
            self.assertTrue(cookie['httponly'])
            self.assertEqual(cookie['samesite'], settings.AUTH_COOKIE_SAMESITE)
            self.assertLessEqual(int(cookie['max-age']), 4 * 3600)
        first_access = step2.cookies['access_token'].value
        self.assertEqual(client.get(ADMIN_ME).status_code, 200)
        self.assertEqual(client.post(REFRESH).status_code, 200)
        self.assertEqual(client.get(ADMIN_ME).status_code, 200)
        self.assertEqual(client.post(LOGOUT).status_code, 200)
        self.assertEqual(_me(first_access), 401)
        self.assertIn(client.get(ADMIN_ME).status_code, (401, 403))

    def test_login_with_recovery_code(self):
        user, _ = _staff()
        codes = generate_recovery_codes()
        AccountProfile.objects.filter(user=user).update(mfa_recovery_codes=[hash_recovery_code(c) for c in codes])
        client = APIClient(HTTP_ORIGIN=PANEL)
        step1 = client.post(LOGIN, {'email': user.email, 'password': PASSWORD}, format='json')
        step2 = client.post(MFA_RECOVERY, {'mfa_token': step1.data['mfa_token'], 'recovery_code': codes[0]},
                            format='json')
        self.assertEqual(step2.status_code, 200)
        self.assertEqual(client.get(ADMIN_ME).status_code, 200)
        # Código consumido: no se reusa.
        step1 = client.post(LOGIN, {'email': user.email, 'password': PASSWORD}, format='json')
        again = client.post(MFA_RECOVERY, {'mfa_token': step1.data['mfa_token'], 'recovery_code': codes[0]},
                            format='json')
        self.assertEqual(again.status_code, 400)

    def test_first_enrollment_via_bootstrap(self):
        user, _ = _staff(mfa=False)
        client = APIClient(HTTP_ORIGIN=PANEL)
        with override_settings(MFA_BOOTSTRAP_ENABLED=True):
            login = client.post(LOGIN, {'email': user.email, 'password': PASSWORD}, format='json')
            self.assertEqual(login.status_code, 200)
            bootstrap_access = login.cookies['access_token'].value
            # El token de bootstrap solo sirve para enrolar.
            self.assertEqual(client.get(ADMIN_ME).status_code, 403)
            enroll = client.post(MFA_ENROLL)
            self.assertEqual(enroll.status_code, 200)
            confirm = client.post(MFA_CONFIRM, {'otp_code': pyotp.TOTP(enroll.data['secret']).now()}, format='json')
            self.assertEqual(confirm.status_code, 200)
        self.assertEqual(client.get(ADMIN_ME).status_code, 200)
        self.assertEqual(client.post(REFRESH).status_code, 200)
        self.assertEqual(_me(bootstrap_access), 401)
        # Con un staff ya enrolado el bootstrap queda cerrado para otros.
        other, _ = _staff(email='otro@mirubro.com', mfa=False)
        with override_settings(MFA_BOOTSTRAP_ENABLED=True):
            resp = APIClient().post(LOGIN, {'email': other.email, 'password': PASSWORD}, format='json')
        self.assertEqual(resp.status_code, 403)


def _post_in_thread(path, tokens, results, key, *, body=None, barrier=None, before=None, use_refresh_only=False):
    try:
        if barrier is not None:
            barrier.wait(timeout=10)
        if before is not None:
            before()
        client = _client(refresh=tokens.refresh) if use_refresh_only else _client(tokens)
        results[key] = client.post(path, body, format='json') if body is not None else client.post(path)
    except Exception as exc:  # pragma: no cover — visible en el assert
        results[key] = exc
    finally:
        connection.close()


@override_settings(**SETTINGS)
class AdminAuthRaceTests(TransactionTestCase):
    """Carreras reales: cada hilo usa su propia conexión a PostgreSQL."""
    available_apps = list(settings.INSTALLED_APPS)

    def setUp(self):
        cache.clear()

    def _run(self, *threads):
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
            self.assertFalse(t.is_alive())

    def _change_body(self, secret):
        return {
            'current_password': PASSWORD, 'new_password': NEW_PASSWORD,
            'new_password_confirm': NEW_PASSWORD, 'otp_code': pyotp.TOTP(secret).now(),
        }

    def test_late_refresh_response_after_logout_is_dead(self):
        user, _ = _staff()
        tokens = issue_admin_tokens(user, auth_method=AUTH_METHOD_TOTP)
        entered, results = threading.Event(), {}
        real = admin_sessions.issue_admin_tokens

        def slow(*args, **kwargs):
            entered.set()
            time.sleep(0.5)
            return real(*args, **kwargs)

        with patch.object(admin_sessions, 'issue_admin_tokens', side_effect=slow):
            self._run(
                threading.Thread(target=_post_in_thread, args=(REFRESH, tokens, results, 'refresh'),
                                 kwargs={'use_refresh_only': True}),
                threading.Thread(target=_post_in_thread, args=(LOGOUT, tokens, results, 'logout'),
                                 kwargs={'use_refresh_only': True, 'before': lambda: entered.wait(10)}),
            )
        self.assertEqual(results['refresh'].status_code, 200)
        self.assertEqual(results['logout'].status_code, 200)
        # Las cookies de la respuesta tardía no sirven: ni access ni refresh.
        self.assertEqual(_me(results['refresh'].cookies['access_token'].value), 401)
        late = _client(refresh=results['refresh'].cookies['refresh_token'].value).post(REFRESH)
        self.assertEqual(late.status_code, 401)
        self.assertTrue(_no_live_admin_session(user))

    def test_logout_vs_change_password(self):
        for i in range(3):
            user, secret = _staff(email=f'lc{i}@mirubro.com')
            tokens = issue_admin_tokens(user, auth_method=AUTH_METHOD_TOTP)
            barrier, results = threading.Barrier(2), {}
            self._run(
                threading.Thread(target=_post_in_thread, args=(LOGOUT, tokens, results, 'logout'),
                                 kwargs={'barrier': barrier}),
                threading.Thread(target=_post_in_thread, args=(CHANGE, tokens, results, 'change'),
                                 kwargs={'barrier': barrier, 'body': self._change_body(secret)}),
            )
            self.assertEqual(results['logout'].status_code, 200)
            change = results['change']
            self.assertIn(change.status_code, (200, 401, 403))
            changed = User.objects.get(pk=user.pk).check_password(NEW_PASSWORD)
            self.assertEqual(changed, change.status_code == 200)
            self.assertTrue(_no_live_admin_session(user))
            self.assertEqual(_me(tokens.access), 401)

    def test_mfa_disable_vs_change_password(self):
        for i in range(3):
            user, secret = _staff(email=f'mc{i}@mirubro.com')
            tokens = issue_admin_tokens(user, auth_method=AUTH_METHOD_TOTP)
            barrier, results = threading.Barrier(2), {}
            self._run(
                threading.Thread(target=_post_in_thread, args=(MFA_DISABLE, tokens, results, 'disable'),
                                 kwargs={'barrier': barrier, 'body': {'password': PASSWORD}}),
                threading.Thread(target=_post_in_thread, args=(CHANGE, tokens, results, 'change'),
                                 kwargs={'barrier': barrier, 'body': self._change_body(secret)}),
            )
            for r in results.values():
                self.assertNotIsInstance(r, Exception, r)
            self.assertIn(results['change'].status_code, (200, 401, 403))
            self.assertIn(results['disable'].status_code, (200, 403))
            self.assertTrue(_no_live_admin_session(user))
            self.assertEqual(_me(tokens.access), 401)

    def test_refresh_vs_mfa_disable(self):
        for i in range(3):
            user, _ = _staff(email=f'rm{i}@mirubro.com')
            tokens = issue_admin_tokens(user, auth_method=AUTH_METHOD_TOTP)
            barrier, results = threading.Barrier(2), {}
            self._run(
                threading.Thread(target=_post_in_thread, args=(REFRESH, tokens, results, 'refresh'),
                                 kwargs={'barrier': barrier, 'use_refresh_only': True}),
                threading.Thread(target=_post_in_thread, args=(MFA_DISABLE, tokens, results, 'disable'),
                                 kwargs={'barrier': barrier, 'body': {'password': PASSWORD}}),
            )
            self.assertEqual(results['disable'].status_code, 200)
            refresh = results['refresh']
            if refresh.status_code == 200:
                self.assertEqual(_me(refresh.cookies['access_token'].value), 401)
            self.assertTrue(_no_live_admin_session(user))
