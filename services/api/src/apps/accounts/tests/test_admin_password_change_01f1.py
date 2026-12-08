"""
ADMIN-AUTH-01F.1 — Cambio de contraseña propia de Platform Admin.

POST /platform-admin/auth/change-password/:
- Solo identidad de admin vigente con MFA (IsPlatformStaff): tokens
  comerciales, bootstrap, legacy y no staff quedan afuera.
- Exige contraseña actual + TOTP nuevo (sin replay) en la misma request.
- Validadores de Django (AUTH_PASSWORD_VALIDATORS), confirmación y
  contraseña distinta de la actual.
- Éxito: contraseña cambiada, TODAS las sesiones de admin revocadas
  (refresh en blacklist y access anteriores inválidos por la huella `cfp`),
  auditoría sin secretos, cookies limpias, email de aviso al confirmar.
- Atomicidad: si la auditoría falla no cambia nada.
- Intentos: contraseña/TOTP incorrectos suman al lockout de MFA → 429.
- Concurrencia real sobre PostgreSQL (lock del perfil compartido).
"""
import json
import threading
import time
from unittest.mock import patch

import pyotp
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts.admin_mfa import encrypt_secret, generate_totp_secret
from apps.accounts.admin_tokens import (
    AUTH_METHOD_BOOTSTRAP,
    AUTH_METHOD_RECOVERY_CODE,
    AUTH_METHOD_TOTP,
    CREDENTIAL_CLAIM,
    issue_admin_tokens,
)
from apps.accounts.models import AccessAuditLog, AccountProfile

User = get_user_model()

CHANGE = '/api/v1/platform-admin/auth/change-password/'
REFRESH = '/api/v1/platform-admin/auth/refresh/'
ADMIN_ME = '/api/v1/platform-admin/me/'
PASSWORD = 'SecurePass123!'
NEW_PASSWORD = 'Otra-Clave-Larga-2026'
MFA_KEY = '7JfNO8sPUPPSnXJOi2zIZqCBGmmGfgfSfzLfnHzxU0I='

SETTINGS = dict(
    ADMIN_LOGIN_FAILURE_DELAY_SECONDS=0,
    MFA_BOOTSTRAP_ENABLED=True,
    MFA_ENCRYPTION_KEY=MFA_KEY,
    MFA_OTP_MAX_ATTEMPTS=5,
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)


def _staff(email='admin@mirubro.com', role='superadmin', mfa=True, staff=True):
    user = User.objects.create_user(username=email, email=email, password=PASSWORD)
    secret = generate_totp_secret()
    with override_settings(MFA_ENCRYPTION_KEY=MFA_KEY):
        encrypted = encrypt_secret(secret)
    AccountProfile.objects.filter(user=user).update(
        is_platform_staff=staff, internal_role=role if staff else None, mfa_enabled=mfa,
        mfa_secret_encrypted=encrypted if mfa else None,
    )
    return User.objects.get(pk=user.pk), secret


def _client(tokens=None, *, access=None, refresh=None) -> APIClient:
    client = APIClient()
    if tokens is not None:
        access, refresh = tokens.access, tokens.refresh
    if access is not None:
        client.cookies['access_token'] = str(access)
    if refresh is not None:
        client.cookies['refresh_token'] = str(refresh)
    return client


def _body(secret, **overrides):
    body = {
        'current_password': PASSWORD,
        'new_password': NEW_PASSWORD,
        'new_password_confirm': NEW_PASSWORD,
        'otp_code': pyotp.TOTP(secret).now(),
    }
    body.update(overrides)
    return body


def _blacklisted(token) -> bool:
    return BlacklistedToken.objects.filter(token__jti=token['jti']).exists()


def _cleared(response, name) -> bool:
    return name in response.cookies and response.cookies[name].value == '' \
        and int(response.cookies[name]['max-age']) == 0


def _password_is(user, raw) -> bool:
    return User.objects.get(pk=user.pk).check_password(raw)


@override_settings(**SETTINGS)
class AdminChangePasswordSuccessTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.secret = _staff()
        self.tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        self.other = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)  # otro dispositivo

    def _change(self, **overrides):
        with patch('apps.accounts.platform_auth_views.EmailService.send_password_changed_email') as email:
            with self.captureOnCommitCallbacks(execute=True):
                resp = _client(self.tokens).post(CHANGE, _body(self.secret, **overrides), format='json')
        return resp, email

    def test_tokens_carry_credential_fingerprint_not_the_hash(self):
        cfp = self.tokens.access[CREDENTIAL_CLAIM]
        self.assertEqual(cfp, self.tokens.refresh[CREDENTIAL_CLAIM])
        self.assertEqual(len(cfp), 32)
        self.assertNotIn(cfp, self.user.password)

    def test_success_changes_password_revokes_everything_and_clears_cookies(self):
        resp, email = self._change()
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data['status'], 'ok')
        self.assertTrue(resp.data['sessions_revoked'])
        self.assertTrue(_cleared(resp, 'access_token'))
        self.assertTrue(_cleared(resp, 'refresh_token'))
        self.assertTrue(_password_is(self.user, NEW_PASSWORD))
        self.assertFalse(_password_is(self.user, PASSWORD))
        # Todos los refresh de admin del usuario (ambas sesiones) revocados.
        self.assertTrue(_blacklisted(self.tokens.refresh))
        self.assertTrue(_blacklisted(self.other.refresh))
        email.assert_called_once()

    def test_previous_access_tokens_stop_working_immediately(self):
        self.assertEqual(_client(access=self.other.access).get(ADMIN_ME).status_code, 200)
        self.assertEqual(self._change()[0].status_code, 200)
        for tokens in (self.tokens, self.other):
            self.assertIn(_client(access=tokens.access).get(ADMIN_ME).status_code, (401, 403))

    def test_previous_refresh_cannot_renew(self):
        self.assertEqual(self._change()[0].status_code, 200)
        for tokens in (self.tokens, self.other):
            resp = _client(refresh=tokens.refresh).post(REFRESH)
            self.assertEqual(resp.status_code, 401)
            self.assertEqual(resp.data['code'], 'revoked')

    def test_new_login_session_works_after_change(self):
        self.assertEqual(self._change()[0].status_code, 200)
        fresh = issue_admin_tokens(User.objects.get(pk=self.user.pk), auth_method=AUTH_METHOD_TOTP)
        self.assertEqual(_client(fresh).get(ADMIN_ME).status_code, 200)
        self.assertEqual(_client(fresh).post(REFRESH).status_code, 200)

    def test_audit_records_change_without_secrets(self):
        self.assertEqual(self._change()[0].status_code, 200)
        log = AccessAuditLog.objects.get(action='ADMIN_PASSWORD_CHANGED')
        self.assertEqual(log.actor_id, self.user.pk)
        self.assertEqual(log.target_user_id, self.user.pk)
        self.assertIsNone(log.business_id)
        self.assertGreaterEqual(log.details['revoked_refresh_tokens'], 2)
        self.assertTrue(log.details['all_admin_sessions_revoked'])
        dumped = json.dumps(log.details)
        for secret in (PASSWORD, NEW_PASSWORD, self.secret):
            self.assertNotIn(secret, dumped)

    def test_clears_must_change_password(self):
        AccountProfile.objects.filter(user=self.user).update(must_change_password=True)
        self.assertEqual(self._change()[0].status_code, 200)
        self.assertFalse(AccountProfile.objects.get(user=self.user).must_change_password)

    def test_recovery_code_session_can_change_with_totp(self):
        self.tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_RECOVERY_CODE)
        self.assertEqual(self._change()[0].status_code, 200)

    def test_used_totp_cannot_be_replayed_on_next_change(self):
        code = pyotp.TOTP(self.secret).now()
        self.assertEqual(self._change(otp_code=code)[0].status_code, 200)
        user = User.objects.get(pk=self.user.pk)
        self.tokens = issue_admin_tokens(user, auth_method=AUTH_METHOD_TOTP)
        resp, _ = self._change(current_password=NEW_PASSWORD, new_password='Tercera-Clave-2026',
                               new_password_confirm='Tercera-Clave-2026', otp_code=code)
        self.assertEqual((resp.status_code, resp.data['code']), (400, 'invalid_credentials'))
        self.assertTrue(_password_is(self.user, NEW_PASSWORD))


@override_settings(**SETTINGS)
class AdminChangePasswordRejectionTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.secret = _staff()
        self.tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)

    def _post(self, client=None, **overrides):
        client = client or _client(self.tokens)
        return client.post(CHANGE, _body(self.secret, **overrides), format='json')

    def _assert_nothing_changed(self):
        self.assertTrue(_password_is(self.user, PASSWORD))
        self.assertFalse(_blacklisted(self.tokens.refresh))
        self.assertEqual(_client(self.tokens).get(ADMIN_ME).status_code, 200)
        self.assertFalse(AccessAuditLog.objects.filter(action='ADMIN_PASSWORD_CHANGED').exists())

    def test_wrong_current_password(self):
        resp = self._post(current_password='Incorrecta-123')
        self.assertEqual((resp.status_code, resp.data['code']), (400, 'invalid_credentials'))
        self.assertNotIn('access_token', resp.cookies)
        self._assert_nothing_changed()
        log = AccessAuditLog.objects.get(action='ADMIN_PASSWORD_CHANGE_FAILED')
        self.assertEqual(log.details['reason'], 'invalid_password')
        self.assertNotIn('Incorrecta-123', json.dumps(log.details))

    def test_invalid_otp(self):
        code = pyotp.TOTP(self.secret).now()
        wrong = f'{(int(code) + 500000) % 1000000:06d}'
        resp = self._post(otp_code=wrong)
        self.assertEqual((resp.status_code, resp.data['code']), (400, 'invalid_credentials'))
        self._assert_nothing_changed()
        log = AccessAuditLog.objects.get(action='ADMIN_PASSWORD_CHANGE_FAILED')
        self.assertEqual(log.details['reason'], 'invalid_otp')
        self.assertNotIn(wrong, json.dumps(log.details))

    def test_malformed_otp_and_missing_fields(self):
        for body in ({'otp_code': '12ab56'}, {'otp_code': ''}, {'current_password': ''}):
            resp = self._post(**body)
            self.assertEqual((resp.status_code, resp.data['code']), (400, 'invalid_request'))
        resp = _client(self.tokens).post(CHANGE, {}, format='json')
        self.assertEqual(resp.data['code'], 'invalid_request')
        self._assert_nothing_changed()

    def test_replayed_otp_rejected(self):
        from apps.accounts.admin_mfa import mark_otp_used
        code = pyotp.TOTP(self.secret).now()
        mark_otp_used(self.user.pk, code)
        resp = self._post(otp_code=code)
        self.assertEqual((resp.status_code, resp.data['code']), (400, 'invalid_credentials'))
        self._assert_nothing_changed()

    def test_weak_passwords_use_django_validators(self):
        for weak in ('corta1', '12345678901', 'password123', 'admin@mirubro.com'):
            resp = self._post(new_password=weak, new_password_confirm=weak)
            self.assertEqual((resp.status_code, resp.data['code']), (400, 'weak_password'), weak)
            self.assertTrue(resp.data['errors'])
        self._assert_nothing_changed()

    def test_weak_password_does_not_consume_otp_or_attempts(self):
        code = pyotp.TOTP(self.secret).now()
        self._post(new_password='corta1', new_password_confirm='corta1', otp_code=code)
        self.assertEqual(self._post(otp_code=code).status_code, 200)

    def test_confirmation_mismatch(self):
        resp = self._post(new_password_confirm='Otra-Distinta-2026')
        self.assertEqual((resp.status_code, resp.data['code']), (400, 'password_mismatch'))
        self._assert_nothing_changed()

    def test_new_equal_to_current(self):
        resp = self._post(new_password=PASSWORD, new_password_confirm=PASSWORD)
        self.assertEqual((resp.status_code, resp.data['code']), (400, 'password_unchanged'))
        self._assert_nothing_changed()

    def test_repeated_failures_lock_out(self):
        for _ in range(5):
            self.assertEqual(self._post(current_password='Incorrecta-123').status_code, 400)
        resp = self._post()
        self.assertEqual((resp.status_code, resp.data['code']), (429, 'too_many_attempts'))
        self.assertIn('Retry-After', resp)
        self._assert_nothing_changed()

    def test_success_resets_attempt_counter(self):
        from apps.accounts.admin_mfa import check_otp_attempts
        self._post(current_password='Incorrecta-123')
        self.assertEqual(self._post().status_code, 200)
        self.assertEqual(check_otp_attempts(self.user.pk), (True, 0))

    def test_audit_failure_rolls_back_everything(self):
        real_create = AccessAuditLog.objects.create

        def failing(**kwargs):
            if kwargs.get('action') == 'ADMIN_PASSWORD_CHANGED':
                raise RuntimeError('audit down')
            return real_create(**kwargs)

        with patch.object(AccessAuditLog.objects, 'create', side_effect=failing):
            with self.assertRaises(RuntimeError):
                self._post()
        self.assertTrue(_password_is(self.user, PASSWORD))
        self.assertFalse(_blacklisted(self.tokens.refresh))
        self.assertEqual(_client(self.tokens).get(ADMIN_ME).status_code, 200)

    def test_missing_mfa_secret(self):
        AccountProfile.objects.filter(user=self.user).update(mfa_secret_encrypted=None)
        resp = self._post()
        self.assertEqual((resp.status_code, resp.data['code']), (400, 'mfa_unavailable'))
        self.assertTrue(_password_is(self.user, PASSWORD))


@override_settings(**SETTINGS)
class AdminChangePasswordPermissionTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.secret = _staff()

    def _post(self, client):
        return client.post(CHANGE, _body(self.secret), format='json')

    def _assert_denied(self, resp):
        self.assertIn(resp.status_code, (401, 403))
        self.assertTrue(_password_is(self.user, PASSWORD))

    def test_unauthenticated(self):
        self._assert_denied(self._post(APIClient()))

    def test_commercial_token(self):
        refresh = RefreshToken.for_user(self.user)
        self._assert_denied(self._post(_client(access=refresh.access_token)))

    def test_bootstrap_session_without_mfa(self):
        AccountProfile.objects.filter(user=self.user).update(mfa_enabled=False)
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_BOOTSTRAP)
        self._assert_denied(self._post(_client(tokens)))

    def test_mfa_reset_after_login(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        AccountProfile.objects.filter(user=self.user).update(mfa_enabled=False)
        self._assert_denied(self._post(_client(tokens)))

    def test_revoked_staff_role(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        AccountProfile.objects.filter(user=self.user).update(is_platform_staff=False)
        self._assert_denied(self._post(_client(tokens)))

    def test_pre_01f1_token_without_fingerprint(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        access = tokens.access
        del access[CREDENTIAL_CLAIM]
        self.assertIn(_client(access=access).get(ADMIN_ME).status_code, (401, 403))
        self._assert_denied(self._post(_client(access=access)))

    def test_cannot_target_another_user(self):
        other, _ = _staff(email='otro@mirubro.com')
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        body = _body(self.secret, user_id=other.pk, email=other.email)
        self.assertEqual(_client(tokens).post(CHANGE, body, format='json').status_code, 200)
        self.assertTrue(_password_is(other, PASSWORD))
        self.assertTrue(_password_is(self.user, NEW_PASSWORD))

    def test_get_not_allowed(self):
        tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)
        self.assertEqual(_client(tokens).get(CHANGE).status_code, 405)


def _post_in_thread(path, tokens, body, results, key, barrier=None):
    try:
        if barrier is not None:
            barrier.wait(timeout=10)
        client = _client(tokens) if body is not None else _client(refresh=tokens.refresh)
        results[key] = client.post(path, body, format='json') if body is not None else client.post(path)
    except Exception as exc:  # pragma: no cover — visible en el assert
        results[key] = exc
    finally:
        connection.close()


@override_settings(**SETTINGS)
class AdminChangePasswordConcurrencyTests(TransactionTestCase):
    """Concurrencia real: cada hilo usa su propia conexión a PostgreSQL."""
    available_apps = list(settings.INSTALLED_APPS)

    def setUp(self):
        cache.clear()
        self.user, self.secret = _staff()
        self.tokens = issue_admin_tokens(self.user, auth_method=AUTH_METHOD_TOTP)

    def _run(self, *threads):
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
            self.assertFalse(t.is_alive())

    def test_simultaneous_changes_apply_once(self):
        # Mismo TOTP aceptado por ambos (sin replay) para forzar la carrera en el lock.
        passwords = ['Primera-Clave-2026', 'Segunda-Clave-2026']
        barrier, results = threading.Barrier(2), {}
        with patch('apps.accounts.platform_auth_views.is_otp_used', return_value=False):
            self._run(*[
                threading.Thread(target=_post_in_thread, args=(
                    CHANGE, self.tokens,
                    _body(self.secret, new_password=pw, new_password_confirm=pw),
                    results, i, barrier,
                ))
                for i, pw in enumerate(passwords)
            ])
        responses = [results[0], results[1]]
        for r in responses:
            self.assertNotIsInstance(r, Exception, r)
        winners = [i for i, r in enumerate(responses) if r.status_code == 200]
        self.assertEqual(len(winners), 1, [r.status_code for r in responses])
        loser = responses[1 - winners[0]]
        # Bajo el lock ve la huella nueva (401 session_revoked) o, si llegó
        # después del commit, ya no pasa IsPlatformStaff (403).
        if loser.status_code == 401:
            self.assertEqual(loser.data['code'], 'session_revoked')
        else:
            self.assertEqual(loser.status_code, 403)
        self.assertTrue(_password_is(self.user, passwords[winners[0]]))
        self.assertEqual(AccessAuditLog.objects.filter(action='ADMIN_PASSWORD_CHANGED').count(), 1)

    def test_refresh_racing_a_change_never_leaves_a_live_session(self):
        for i in range(3):
            user = User.objects.get(pk=self.user.pk)
            current = PASSWORD if i == 0 else f'Clave-Ronda-{i - 1}-2026'
            new = f'Clave-Ronda-{i}-2026'
            tokens = issue_admin_tokens(user, auth_method=AUTH_METHOD_TOTP)
            barrier, results = threading.Barrier(2), {}
            with patch('apps.accounts.platform_auth_views.is_otp_used', return_value=False):
                self._run(
                    threading.Thread(target=_post_in_thread, args=(
                        CHANGE, tokens,
                        _body(self.secret, current_password=current, new_password=new,
                              new_password_confirm=new),
                        results, 'change', barrier,
                    )),
                    threading.Thread(target=_post_in_thread, args=(REFRESH, tokens, None, results, 'refresh', barrier)),
                )
            self.assertEqual(results['change'].status_code, 200, results['change'].data)
            refresh_resp = results['refresh']
            if refresh_resp.status_code == 200:
                # Ganó la renovación: el cambio (que esperó el lock) la revocó.
                issued = RefreshToken(refresh_resp.cookies['refresh_token'].value, verify=False)
                self.assertTrue(_blacklisted(issued))
                access = refresh_resp.cookies['access_token'].value
                self.assertIn(_client(access=access).get(ADMIN_ME).status_code, (401, 403))
            else:
                self.assertEqual(refresh_resp.status_code, 401)
            self.assertTrue(_blacklisted(tokens.refresh))
            time.sleep(0.01)
