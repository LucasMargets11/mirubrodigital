"""
ADMIN-AUTH-01D — Renovación y revocación de sesiones de Platform Admin.

- POST /platform-admin/auth/refresh/ rota el refresh (mismo sid/auth_time,
  tope absoluto de 4 h, access ≤ 15 min) y revoca el anterior.
- Replay, tokens comerciales/legacy/bootstrap/sin sid: 401 sin tocar cookies.
- Sesión muerta (usuario inactivo, rol revocado, MFA reseteado, tope
  absoluto): 401, sesión revocada y cookies limpias.
- Logout revoca la sesión entera (también un refresh emitido por una
  renovación concurrente), limpia cookies y es idempotente.
- Concurrencia real sobre PostgreSQL: lock del perfil compartido.
"""
import threading
import time
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.state import token_backend
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from apps.accounts import admin_sessions
from apps.accounts.admin_tokens import (
    AUTH_METHOD_BOOTSTRAP,
    AUTH_METHOD_RECOVERY_CODE,
    AUTH_METHOD_TOTP,
    issue_admin_tokens,
    read_admin_identity,
)
from apps.accounts.models import AccountProfile

User = get_user_model()

REFRESH = '/api/v1/platform-admin/auth/refresh/'
LOGOUT = '/api/v1/platform-admin/auth/logout/'
MFA_DISABLE = '/api/v1/platform-admin/auth/mfa-disable/'
ADMIN_ME = '/api/v1/platform-admin/me/'
AUTH_REFRESH = '/api/v1/auth/refresh/'
PASSWORD = 'SecurePass123!'
FOUR_HOURS = 4 * 3600

SETTINGS = dict(
    ADMIN_LOGIN_FAILURE_DELAY_SECONDS=0,
    MFA_BOOTSTRAP_ENABLED=True,
    MFA_ENCRYPTION_KEY='7JfNO8sPUPPSnXJOi2zIZqCBGmmGfgfSfzLfnHzxU0I=',
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)


def _staff(email='admin@mirubro.com', role='superadmin', mfa=True):
    user = User.objects.create_user(username=email, email=email, password=PASSWORD)
    AccountProfile.objects.filter(user=user).update(
        is_platform_staff=True, internal_role=role, mfa_enabled=mfa,
    )
    return User.objects.get(pk=user.pk)


def _client(tokens=None, *, refresh=None, access=None) -> APIClient:
    client = APIClient()
    if tokens is not None:
        refresh, access = tokens.refresh, tokens.access
    if refresh is not None:
        client.cookies['refresh_token'] = str(refresh)
    if access is not None:
        client.cookies['access_token'] = str(access)
    return client


def _blacklisted(token) -> bool:
    return BlacklistedToken.objects.filter(token__jti=token['jti']).exists()


def _live_session_tokens(user, sid) -> list[str]:
    jtis = []
    for ot in OutstandingToken.objects.filter(user=user, blacklistedtoken__isnull=True):
        payload = token_backend.decode(ot.token, verify=False)
        if payload.get('sid') == sid:
            jtis.append(ot.jti)
    return jtis


def _cleared(response, name) -> bool:
    return name in response.cookies and response.cookies[name].value == '' \
        and int(response.cookies[name]['max-age']) == 0


def _untouched(response) -> bool:
    return 'access_token' not in response.cookies and 'refresh_token' not in response.cookies


@override_settings(**SETTINGS)
class AdminRefreshTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = _staff()

    def test_rotation_keeps_session_and_revokes_previous_refresh(self):
        first = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        client = _client(first)
        resp = client.post(REFRESH)
        self.assertEqual(resp.status_code, 200)

        new_refresh = RefreshToken(resp.cookies['refresh_token'].value)
        new_access = AccessToken(resp.cookies['access_token'].value)
        old_id, new_id = read_admin_identity(first.refresh), read_admin_identity(new_refresh)
        self.assertEqual(new_id.session_id, first.refresh['jti'])
        self.assertEqual(new_id.session_id, old_id.session_id)
        self.assertEqual(new_id.auth_time, old_id.auth_time)
        self.assertEqual(new_id.auth_method, AUTH_METHOD_TOTP)
        self.assertNotEqual(new_refresh['jti'], first.refresh['jti'])
        # Tope absoluto conservado, access ≤ 15 min.
        self.assertEqual(new_refresh['exp'], old_id.auth_time + FOUR_HOURS)
        self.assertLessEqual(new_access['exp'] - time.time(), 15 * 60 + 1)
        self.assertEqual(read_admin_identity(new_access).session_id, new_id.session_id)
        self.assertEqual(resp.data['session_expires_at'], old_id.auth_time + FOUR_HOURS)
        self.assertEqual(resp.data['access_expires_at'], new_access['exp'])
        self.assertLessEqual(int(resp.cookies['refresh_token']['max-age']), FOUR_HOURS)

        self.assertTrue(_blacklisted(first.refresh))
        self.assertFalse(_blacklisted(new_refresh))
        # El access renovado abre el panel; la cadena sigue rotando.
        self.assertEqual(client.get(ADMIN_ME).status_code, 200)
        self.assertEqual(client.post(REFRESH).status_code, 200)
        current = RefreshToken(client.cookies['refresh_token'].value)
        self.assertEqual(_live_session_tokens(self.user, new_id.session_id), [current['jti']])

    def test_recovery_code_session_renews_with_same_method(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_RECOVERY_CODE)
        resp = _client(tokens).post(REFRESH)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            read_admin_identity(RefreshToken(resp.cookies['refresh_token'].value)).auth_method,
            AUTH_METHOD_RECOVERY_CODE,
        )

    def test_replay_of_rotated_refresh_is_rejected_without_touching_cookies(self):
        first = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        self.assertEqual(_client(first).post(REFRESH).status_code, 200)
        replay = _client(first).post(REFRESH)
        self.assertEqual(replay.status_code, 401)
        self.assertEqual(replay.data['code'], 'revoked')
        self.assertTrue(_untouched(replay))
        # El replay no mata la sesión: el refresh ganador sigue vivo.
        self.assertEqual(len(_live_session_tokens(self.user, first.refresh['jti'])), 1)

    def test_access_is_capped_at_absolute_expiry(self):
        auth_time = int(time.time()) - FOUR_HOURS + 120
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP, auth_time=auth_time)
        resp = _client(tokens).post(REFRESH)
        self.assertEqual(resp.status_code, 200)
        access = AccessToken(resp.cookies['access_token'].value)
        self.assertEqual(access['exp'], auth_time + FOUR_HOURS)
        self.assertLessEqual(int(resp.cookies['access_token']['max-age']), 120)

    def test_expired_refresh_is_rejected(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        tokens.refresh['exp'] = int(time.time()) - 1
        resp = _client(refresh=tokens.refresh).post(REFRESH)
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.data['code'], 'invalid_token')

    def test_absolute_limit_enforced_even_if_token_exp_were_longer(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        tokens.refresh['auth_time'] = int(time.time()) - FOUR_HOURS - 1  # re-firmado al serializar
        resp = _client(refresh=tokens.refresh).post(REFRESH)
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.data['code'], 'session_expired')
        self.assertTrue(_cleared(resp, 'refresh_token'))
        self.assertTrue(_blacklisted(tokens.refresh))

    def test_commercial_refresh_rejected_and_left_alone(self):
        merchant = User.objects.create_user(username='m@x.com', email='m@x.com', password=PASSWORD)
        commercial = RefreshToken.for_user(merchant)
        resp = _client(refresh=commercial).post(REFRESH)
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.data['code'], 'invalid_token')
        self.assertTrue(_untouched(resp))
        self.assertFalse(_blacklisted(commercial))

    def test_legacy_admin_refresh_without_claims_rejected(self):
        legacy = RefreshToken.for_user(self.user)
        resp = _client(refresh=legacy).post(REFRESH)
        self.assertEqual((resp.status_code, resp.data['code']), (401, 'invalid_token'))
        self.assertTrue(_untouched(resp))

    def test_pre_01d_refresh_without_sid_rejected(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        del tokens.refresh['sid']
        resp = _client(refresh=tokens.refresh).post(REFRESH)
        self.assertEqual((resp.status_code, resp.data['code']), (401, 'invalid_token'))

    def test_bootstrap_refresh_rejected_without_revoking(self):
        AccountProfile.objects.filter(user=self.user).update(mfa_enabled=False)
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_BOOTSTRAP)
        resp = _client(refresh=tokens.refresh).post(REFRESH)
        self.assertEqual((resp.status_code, resp.data['code']), (401, 'mfa_incomplete'))
        self.assertTrue(_untouched(resp))
        self.assertFalse(_blacklisted(tokens.refresh))

    def test_access_token_cannot_be_used_as_refresh(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        resp = _client(refresh=tokens.access).post(REFRESH)
        self.assertEqual((resp.status_code, resp.data['code']), (401, 'invalid_token'))

    def test_missing_cookie(self):
        resp = APIClient().post(REFRESH)
        self.assertEqual((resp.status_code, resp.data['code']), (401, 'missing_cookie'))
        self.assertTrue(_untouched(resp))

    def _assert_dead(self, tokens, code):
        resp = _client(tokens).post(REFRESH)
        self.assertEqual((resp.status_code, resp.data['code']), (401, code))
        self.assertTrue(_cleared(resp, 'refresh_token'))
        self.assertTrue(_cleared(resp, 'access_token'))
        self.assertTrue(_blacklisted(tokens.refresh))
        return resp

    def test_revoked_staff_role_kills_session(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        AccountProfile.objects.filter(user=self.user).update(internal_role='')
        self._assert_dead(tokens, 'role_revoked')
        # Restituir el rol no revive la sesión revocada.
        AccountProfile.objects.filter(user=self.user).update(internal_role='superadmin')
        self.assertEqual(_client(tokens).post(REFRESH).data['code'], 'revoked')

    def test_removed_platform_staff_kills_session(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        AccountProfile.objects.filter(user=self.user).update(is_platform_staff=False)
        self._assert_dead(tokens, 'role_revoked')

    def test_role_change_between_internal_roles_renews(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        AccountProfile.objects.filter(user=self.user).update(internal_role='support_agent')
        client = _client(tokens)
        self.assertEqual(client.post(REFRESH).status_code, 200)
        # Los permisos de rol se leen vigentes en cada request.
        self.assertEqual(client.get(ADMIN_ME).data['internal_role'], 'support_agent')

    def test_inactive_user_kills_session(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self._assert_dead(tokens, 'inactive_user')

    def test_mfa_reset_kills_session(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        AccountProfile.objects.filter(user=self.user).update(mfa_enabled=False)
        self._assert_dead(tokens, 'mfa_reset')

    def test_mfa_disable_revokes_every_admin_session_even_after_reenroll(self):
        own = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        other_device = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        resp = _client(own).post(MFA_DISABLE, {'password': PASSWORD}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(_cleared(resp, 'refresh_token'))
        self.assertTrue(_blacklisted(own.refresh))
        self.assertTrue(_blacklisted(other_device.refresh))
        AccountProfile.objects.filter(user=self.user).update(mfa_enabled=True)
        for tokens in (own, other_device):
            self.assertEqual(_client(tokens).post(REFRESH).data['code'], 'revoked')

    def test_commercial_refresh_endpoint_still_rejects_admin_refresh(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        resp = _client(tokens).post(AUTH_REFRESH)
        self.assertEqual(resp.status_code, 401)
        self.assertFalse(_blacklisted(tokens.refresh))
        self.assertEqual(_client(tokens).post(REFRESH).status_code, 200)


@override_settings(**SETTINGS)
class AdminLogoutTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = _staff()

    def test_logout_revokes_and_clears_cookies(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        resp = _client(tokens).post(LOGOUT)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(_cleared(resp, 'refresh_token'))
        self.assertTrue(_cleared(resp, 'access_token'))
        self.assertTrue(_blacklisted(tokens.refresh))
        self.assertEqual(_client(tokens).post(REFRESH).data['code'], 'revoked')

    def test_logout_with_rotated_refresh_revokes_the_newer_one(self):
        first = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        winner = _client(first).post(REFRESH)
        newer = RefreshToken(winner.cookies['refresh_token'].value)
        # Otra pestaña cierra sesión con la cookie vieja.
        self.assertEqual(_client(first).post(LOGOUT).status_code, 200)
        self.assertTrue(_blacklisted(newer))
        self.assertEqual(_live_session_tokens(self.user, first.refresh['jti']), [])

    def test_logout_is_idempotent(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        for _ in range(2):
            resp = _client(tokens).post(LOGOUT)
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(_cleared(resp, 'refresh_token'))
        resp = APIClient().post(LOGOUT)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(_cleared(resp, 'refresh_token'))

    def test_logout_with_only_access_cookie_revokes_session(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        self.assertEqual(_client(access=tokens.access).post(LOGOUT).status_code, 200)
        self.assertTrue(_blacklisted(tokens.refresh))

    def test_logout_only_closes_its_own_session(self):
        mine = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        other_device = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        _client(mine).post(LOGOUT)
        self.assertFalse(_blacklisted(other_device.refresh))
        self.assertEqual(_client(other_device).post(REFRESH).status_code, 200)

    def test_residual_access_until_exp_but_no_renewal(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        _client(tokens).post(LOGOUT)
        # Vigencia residual documentada: el access (≤ 15 min) es stateless.
        self.assertEqual(_client(access=tokens.access).get(ADMIN_ME).status_code, 200)
        self.assertEqual(_client(tokens).post(REFRESH).status_code, 401)

    def test_logout_does_not_revoke_commercial_tokens(self):
        merchant = User.objects.create_user(username='m@x.com', email='m@x.com', password=PASSWORD)
        commercial = RefreshToken.for_user(merchant)
        resp = _client(refresh=commercial).post(LOGOUT)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(_blacklisted(commercial))


def _post_in_thread(path, refresh, results, key, barrier=None, before=None):
    try:
        if barrier is not None:
            barrier.wait(timeout=10)
        if before is not None:
            before()
        results[key] = _client(refresh=refresh).post(path)
    except Exception as exc:  # pragma: no cover — visible en el assert
        results[key] = exc
    finally:
        connection.close()


@override_settings(**SETTINGS)
class AdminSessionConcurrencyTests(TransactionTestCase):
    """Concurrencia real: cada hilo usa su propia conexión a PostgreSQL."""
    available_apps = list(settings.INSTALLED_APPS)

    def setUp(self):
        cache.clear()
        self.user = _staff()
        self.tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        self.sid = self.tokens.refresh['jti']

    def _run(self, *threads):
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
            self.assertFalse(t.is_alive())

    def _slow_issue(self, entered: threading.Event, delay=0.5):
        real = admin_sessions.issue_admin_tokens

        def slow(*args, **kwargs):
            entered.set()  # la renovación ya tiene el lock del perfil
            time.sleep(delay)
            return real(*args, **kwargs)
        return patch.object(admin_sessions, 'issue_admin_tokens', side_effect=slow)

    def test_simultaneous_refreshes_one_winner_loser_leaves_cookies(self):
        for _ in range(3):
            refresh = self.tokens.refresh
            barrier, results = threading.Barrier(4), {}
            self._run(*[
                threading.Thread(target=_post_in_thread, args=(REFRESH, refresh, results, i, barrier))
                for i in range(4)
            ])
            responses = [results[i] for i in range(4)]
            for r in responses:
                self.assertNotIsInstance(r, Exception, r)
            winners = [r for r in responses if r.status_code == 200]
            losers = [r for r in responses if r.status_code != 200]
            self.assertEqual(len(winners), 1)
            for loser in losers:
                self.assertEqual((loser.status_code, loser.data['code']), (401, 'revoked'))
                self.assertTrue(_untouched(loser))
            live = _live_session_tokens(self.user, self.sid)
            new_refresh = RefreshToken(winners[0].cookies['refresh_token'].value)
            self.assertEqual(live, [new_refresh['jti']])
            self.tokens = type(self.tokens)(refresh=new_refresh, access=self.tokens.access)

    def test_second_refresh_waits_for_lock_and_is_rejected(self):
        entered, results = threading.Event(), {}
        with self._slow_issue(entered):
            first = threading.Thread(target=_post_in_thread, args=(REFRESH, self.tokens.refresh, results, 'a'))
            second = threading.Thread(
                target=_post_in_thread, args=(REFRESH, self.tokens.refresh, results, 'b'),
                kwargs={'before': lambda: entered.wait(10)},
            )
            self._run(first, second)
        self.assertEqual(results['a'].status_code, 200)
        self.assertEqual((results['b'].status_code, results['b'].data['code']), (401, 'revoked'))
        self.assertTrue(_untouched(results['b']))

    def test_logout_during_refresh_revokes_the_refresh_being_issued(self):
        entered, results = threading.Event(), {}
        with self._slow_issue(entered):
            refresher = threading.Thread(target=_post_in_thread, args=(REFRESH, self.tokens.refresh, results, 'refresh'))
            logout = threading.Thread(
                target=_post_in_thread, args=(LOGOUT, self.tokens.refresh, results, 'logout'),
                kwargs={'before': lambda: entered.wait(10)},
            )
            self._run(refresher, logout)
        self.assertEqual(results['refresh'].status_code, 200)
        self.assertEqual(results['logout'].status_code, 200)
        issued = RefreshToken(results['refresh'].cookies['refresh_token'].value, verify=False)
        self.assertTrue(_blacklisted(issued))
        self.assertEqual(_live_session_tokens(self.user, self.sid), [])
        self.assertEqual(_client(refresh=issued).post(REFRESH).status_code, 401)

    def test_refresh_during_logout_is_rejected(self):
        entered, results = threading.Event(), {}
        real = admin_sessions._revoke_locked

        def slow_revoke(*args, **kwargs):
            entered.set()  # el logout ya tiene el lock del perfil
            time.sleep(0.5)
            return real(*args, **kwargs)

        with patch.object(admin_sessions, '_revoke_locked', side_effect=slow_revoke):
            logout = threading.Thread(target=_post_in_thread, args=(LOGOUT, self.tokens.refresh, results, 'logout'))
            refresher = threading.Thread(
                target=_post_in_thread, args=(REFRESH, self.tokens.refresh, results, 'refresh'),
                kwargs={'before': lambda: entered.wait(10)},
            )
            self._run(logout, refresher)
        self.assertEqual(results['logout'].status_code, 200)
        self.assertEqual((results['refresh'].status_code, results['refresh'].data['code']), (401, 'revoked'))
        self.assertEqual(_live_session_tokens(self.user, self.sid), [])

    def test_unsynchronised_refresh_and_logout_never_leave_a_live_session(self):
        for _ in range(5):
            user = _staff(email=f'a{time.monotonic_ns()}@mirubro.com')
            tokens = issue_admin_tokens(user, auth_method=AUTH_METHOD_TOTP)
            barrier, results = threading.Barrier(2), {}
            self._run(
                threading.Thread(target=_post_in_thread, args=(REFRESH, tokens.refresh, results, 'r', barrier)),
                threading.Thread(target=_post_in_thread, args=(LOGOUT, tokens.refresh, results, 'l', barrier)),
            )
            self.assertEqual(results['l'].status_code, 200)
            self.assertIn(results['r'].status_code, (200, 401))
            self.assertEqual(_live_session_tokens(user, tokens.refresh['jti']), [])
