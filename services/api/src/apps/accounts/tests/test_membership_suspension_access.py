"""Una membresía suspendida o inactiva bloquea el acceso a SU negocio.

Antes de este cambio `list_user_memberships` no filtraba por estado y
`request_has_permission` solo lo miraba para `professional`: «Suspender» en
Usuarios no tenía efecto. Reglas que se prueban acá:

* sesión existente (cookie JWT emitida antes) → 403 en ese negocio;
* sesión nueva (login con contraseña) → 403 si no queda ninguna activa, sin
  crear un negocio «HQ» nuevo;
* con otra membresía activa: el acceso a ese otro negocio sigue intacto y un
  pedido dirigido al negocio suspendido NO cae en silencio en el otro;
* reactivar devuelve el acceso; el owner no se ve afectado.
"""
from __future__ import annotations

import uuid

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from apps.accounts.models import Membership
from apps.appointments.tests.test_customer_core_access import _gestion_business
from apps.business.models import Business
from apps.customers.models import Customer

User = get_user_model()

LOGIN_URL = '/api/v1/auth/login/'
ME_URL = '/api/v1/auth/me/'
SWITCH_URL = '/api/v1/auth/switch-business/'
CUSTOMERS_URL = '/api/v1/customers/'
SUSPEND_URL = '/api/v1/owner/access/accounts/{user_id}/suspend/'
PASSWORD = 'clave-de-prueba-123'
# El throttle de login cuenta por IP: caché local y limpia por prueba.
LOCMEM = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}


def _user(prefix: str):
    return User.objects.create_user(username=f'{prefix}-{uuid.uuid4().hex[:8]}', password=PASSWORD)


def _cookie_client(user, business) -> APIClient:
    """Login real por contraseña: deja las cookies JWT como un navegador."""
    cache.clear()
    client = APIClient()
    response = client.post(LOGIN_URL, {'username': user.username, 'password': PASSWORD}, format='json')
    assert response.status_code == 200, response.data
    client.cookies['bid'] = str(business.id)
    return client


@override_settings(CACHES=LOCMEM)
class SuspendedMembershipAccessTests(APITestCase):

    def setUp(self):
        self.biz = _gestion_business('business', f'susp-a-{uuid.uuid4().hex[:6]}')
        self.other = _gestion_business('business', f'susp-b-{uuid.uuid4().hex[:6]}')
        self.owner = _user('owner')
        Membership.objects.create(user=self.owner, business=self.biz, role='owner')
        self.owner_client = _cookie_client(self.owner, self.biz)
        self.member = _user('staff')
        self.membership = Membership.objects.create(user=self.member, business=self.biz, role='staff')

    def _suspend_via_owner(self):
        response = self.owner_client.post(SUSPEND_URL.format(user_id=self.member.pk))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.membership.refresh_from_db()
        return self.membership.status

    def test_existing_session_is_blocked_after_suspension(self):
        client = _cookie_client(self.member, self.biz)
        self.assertEqual(client.get(CUSTOMERS_URL).status_code, status.HTTP_200_OK)

        self.assertEqual(self._suspend_via_owner(), Membership.Status.SUSPENDED)

        response = client.get(CUSTOMERS_URL)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.data['code'], 'membership_inactive')
        # Escritura también rechazada, sin efectos.
        before = Customer.objects.filter(business=self.biz).count()
        response = client.post(CUSTOMERS_URL, {'name': 'No debe crearse'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(Customer.objects.filter(business=self.biz).count(), before)

    def test_new_session_is_rejected_without_creating_a_business(self):
        self._suspend_via_owner()
        businesses_before = Business.objects.count()
        client = APIClient()
        cache.clear()
        response = client.post(LOGIN_URL, {'username': self.member.username, 'password': PASSWORD}, format='json')
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.data['code'], 'membership_inactive')
        self.assertNotIn('access_token', response.cookies)
        self.assertEqual(Business.objects.count(), businesses_before)
        self.assertEqual(Membership.objects.filter(user=self.member).count(), 1)

    def test_me_with_existing_cookie_is_rejected_without_creating_a_business(self):
        client = _cookie_client(self.member, self.biz)
        self._suspend_via_owner()
        businesses_before = Business.objects.count()
        response = client.get(ME_URL)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(Business.objects.count(), businesses_before)

    def test_inactive_status_blocks_like_suspended(self):
        client = _cookie_client(self.member, self.biz)
        Membership.objects.filter(pk=self.membership.pk).update(status=Membership.Status.INACTIVE)
        self.assertEqual(client.get(CUSTOMERS_URL).status_code, status.HTTP_403_FORBIDDEN)

    def test_reactivation_restores_access(self):
        client = _cookie_client(self.member, self.biz)
        self._suspend_via_owner()
        self.assertEqual(client.get(CUSTOMERS_URL).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self._suspend_via_owner(), Membership.Status.ACTIVE)  # el endpoint alterna
        self.assertEqual(client.get(CUSTOMERS_URL).status_code, status.HTTP_200_OK)

    def test_owner_is_not_affected(self):
        self._suspend_via_owner()
        self.assertEqual(self.owner_client.get(CUSTOMERS_URL).status_code, status.HTTP_200_OK)


@override_settings(CACHES=LOCMEM)
class SuspendedMembershipWithOtherBusinessTests(APITestCase):
    """El mismo usuario sigue operando donde su membresía está activa."""

    def setUp(self):
        self.suspended_biz = _gestion_business('business', f'susp-c-{uuid.uuid4().hex[:6]}')
        self.active_biz = _gestion_business('business', f'susp-d-{uuid.uuid4().hex[:6]}')
        self.user = _user('multi')
        # La suspendida es la más antigua: sería la elegida por defecto antes del fix.
        self.suspended = Membership.objects.create(
            user=self.user, business=self.suspended_biz, role='staff', status=Membership.Status.SUSPENDED,
        )
        self.active = Membership.objects.create(user=self.user, business=self.active_biz, role='staff')

    def test_login_lands_on_the_active_business(self):
        client = APIClient()
        cache.clear()
        response = client.post(LOGIN_URL, {'username': self.user.username, 'password': PASSWORD}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.cookies['bid'].value, str(self.active_biz.id))

    def test_requests_to_suspended_business_do_not_fall_back(self):
        client = _cookie_client(self.user, self.suspended_biz)
        response = client.get(CUSTOMERS_URL)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.data['code'], 'membership_inactive')
        response = client.get(CUSTOMERS_URL, HTTP_X_BUSINESS_ID=str(self.suspended_biz.id))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_active_business_keeps_working(self):
        client = _cookie_client(self.user, self.active_biz)
        self.assertEqual(client.get(CUSTOMERS_URL).status_code, status.HTTP_200_OK)

    def test_me_moves_the_session_to_the_active_business(self):
        client = _cookie_client(self.user, self.suspended_biz)
        response = client.get(ME_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['current']['business']['id'], self.active_biz.id)
        self.assertEqual([m['business']['id'] for m in response.data['memberships']], [self.active_biz.id])
        self.assertEqual(response.cookies['bid'].value, str(self.active_biz.id))

    def test_switch_to_suspended_business_is_forbidden(self):
        client = _cookie_client(self.user, self.active_biz)
        response = client.post(SWITCH_URL, {'business_id': self.suspended_biz.id}, format='json')
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_branch_of_suspended_hq_is_blocked(self):
        branch = Business.objects.create(
            name='Sucursal', slug=f'susp-br-{uuid.uuid4().hex[:6]}', default_service='gestion',
            parent=self.suspended_biz,
        )
        client = _cookie_client(self.user, self.active_biz)
        response = client.get(CUSTOMERS_URL, HTTP_X_BUSINESS_ID=str(branch.id))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
