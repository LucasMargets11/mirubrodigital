"""«Último ingreso» en Usuarios: `last_login` refleja ingresos reales.

authenticate() + RefreshToken.for_user() no lo actualizaban, así que la tabla
mostraba «Nunca» para todos. Datos ficticios.
"""
from __future__ import annotations

from unittest.mock import patch

from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.accounts.models import Membership
from apps.accounts.tests import test_member_permissions as base
from apps.accounts.tests.test_pr2_google_oauth import (
    FAKE_EMAIL, FAKE_SUB, _create_existing_user, _make_success_result,
)

User = get_user_model()
LOGIN = '/api/v1/auth/login/'
ACCOUNTS = '/api/v1/owner/access/accounts/?include_seat_info=1'
_THROTTLE_RATES = {**django_settings.REST_FRAMEWORK.get('DEFAULT_THROTTLE_RATES', {}), 'auth_google': '1000/minute'}
_DRF_OVERRIDE = {**django_settings.REST_FRAMEWORK, 'DEFAULT_THROTTLE_RATES': _THROTTLE_RATES}


@override_settings(CACHES=base.LOCMEM)
class PasswordLoginRecordsLastLoginTests(TestCase):

    def setUp(self):
        cache.clear()
        self.s = base.Scenario()
        self.member = self.s.member('ingreso')
        self.user = self.member.user
        self.user.set_password('Ficticia-1234')
        self.user.save(update_fields=['password'])

    def _login(self, password='Ficticia-1234'):
        return APIClient().post(LOGIN, {'username': self.user.username, 'password': password}, format='json')

    def test_successful_login_records_it_and_the_owner_sees_it(self):
        self.assertIsNone(User.objects.get(pk=self.user.pk).last_login)
        response = self._login()
        self.assertEqual(response.status_code, 200)
        recorded = User.objects.get(pk=self.user.pk).last_login
        self.assertIsNotNone(recorded)
        rows = {r['id']: r for r in self.s.owner_client.get(ACCOUNTS).data['accounts']}
        self.assertIsNotNone(rows[self.user.pk]['last_login'])

    def test_failed_or_suspended_login_does_not_record(self):
        self.assertEqual(self._login(password='otra').status_code, 400)
        Membership.objects.filter(pk=self.member.pk).update(status=Membership.Status.SUSPENDED)
        self.assertEqual(self._login().status_code, 403)
        self.assertIsNone(User.objects.get(pk=self.user.pk).last_login)

    def test_session_refresh_is_not_a_new_login(self):
        client = APIClient()
        client.post(LOGIN, {'username': self.user.username, 'password': 'Ficticia-1234'}, format='json')
        first = User.objects.get(pk=self.user.pk).last_login
        User.objects.filter(pk=self.user.pk).update(last_login=first.replace(year=first.year - 1))
        self.assertEqual(client.post('/api/v1/auth/refresh/').status_code, 200)
        self.assertEqual(User.objects.get(pk=self.user.pk).last_login.year, first.year - 1)


@override_settings(GOOGLE_OAUTH_CLIENT_ID='test-client-id.apps.googleusercontent.com', REST_FRAMEWORK=_DRF_OVERRIDE)
class GoogleLoginRecordsLastLoginTests(TestCase):

    @patch('apps.accounts.google_oauth_service.GoogleOAuthService.verify_token')
    def test_google_login_records_it(self, mock_verify):
        user, _ = _create_existing_user(email=FAKE_EMAIL, google_sub=FAKE_SUB, email_verified=True)
        mock_verify.return_value = _make_success_result()
        response = APIClient().post('/api/v1/auth/google/', {'credential': 'valid-token'})
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(User.objects.get(pk=user.pk).last_login)
