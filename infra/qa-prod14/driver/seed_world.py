"""PROD-14 PR 4.3 — Mundo ficticio del entorno QA (manage.py shell). Idempotente.

Comercios (todos ficticios, serie 555 / WABA 81000…):
  A  «Consultorio QA A»  — Embedded Signup (WABA 810000000000001, número 820000000000001)
  B  «Consultorio QA B»  — Embedded Signup independiente (WABA …002, número …002)
  C  «Consultorio QA C»  — vinculación asistida de plataforma (WABA compartida …003, número …003)
Personal: qa-superadmin, qa-operations (MFA TOTP), dueños qa-owner-a/b/c.
Instancia del agente `qa-recepcionista` con credencial HMAC `qa-agent-k1`
(secreto del entorno QA). Las contraseñas y el TOTP salen de /runtime.
"""
import json
import os
import uuid
from decimal import Decimal
from datetime import timedelta

import pyotp
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from apps.accounts.admin_mfa import encrypt_secret
from apps.accounts.models import Membership
from apps.appointments.models import AppointmentProfessional, AppointmentSchedule, AppointmentService
from apps.billing.models import SubscriptionV2
from apps.business.models import Business
from apps.leads.models import ReceptionistConfig

RT = '/runtime'
secrets = dict(line.strip().split('=', 1) for line in open(f'{RT}/secrets.env') if '=' in line and not line.startswith('#'))
User = get_user_model()
state = {}

with transaction.atomic():
    totp_path = f'{RT}/qa-totp.txt'
    totp = open(totp_path).read().strip() if os.path.exists(totp_path) else pyotp.random_base32(32)
    open(totp_path, 'w').write(totp)
    for username, role in (('qa-superadmin', 'superadmin'), ('qa-operations', 'operations')):
        user, _ = User.objects.get_or_create(username=username, defaults={'email': f'{username}@qa.test'})
        user.set_password(secrets['QA_SUPERADMIN_PASSWORD' if role == 'superadmin' else 'QA_OPERATIONS_PASSWORD'])
        user.save()
        p = user.account_profile
        p.is_platform_staff, p.internal_role = True, role
        p.mfa_secret_encrypted, p.mfa_enabled = encrypt_secret(totp), True
        p.save()

    for key in ('a', 'b', 'c'):
        slug = f'qa-consultorio-{key}'
        biz, _ = Business.objects.get_or_create(slug=slug, defaults=dict(
            name=f'Consultorio QA {key.upper()}', service_type='reception', default_service='reception', status='active'))
        # Same shape as apps/billing/tests/test_reception_ai_consumption_02e2a: monthly
        # cycle, active, with a current period (AI usage needs the anchor).
        start = timezone.now().replace(microsecond=0) - timedelta(days=1)
        SubscriptionV2.objects.update_or_create(
            business=biz, service_type='reception', defaults=dict(
                plan_code='reception', usage_tier='reception_300', billing_cycle='monthly',
                provider=SubscriptionV2.Provider.MANUAL, external_reference=f'QA-{slug}',
                status=SubscriptionV2.Status.ACTIVE, is_active=True,
                current_period_start=start, current_period_end=start + timedelta(days=30)))
        ReceptionistConfig.objects.get_or_create(business=biz, defaults=dict(
            status='ready', automatic_attention_enabled=True, assistant_name='Sofía QA',
            business_category='Odontología', business_description=f'Consultorio ficticio QA {key.upper()}.',
            welcome_message='¡Hola! Soy Sofía (QA).', business_hours='Lunes a viernes de 9 a 18.',
            services=[{'name': 'Consulta', 'description': 'Consulta general (QA).'}]))
        # Turnos operativo (as in apps/appointments/tests/test_customer_core_access): AR timezone,
        # appointments_base subscription, one service, one professional, Mon–Sun 09–18 schedule.
        Business.objects.filter(pk=biz.pk).update(timezone='America/Argentina/Buenos_Aires')
        SubscriptionV2.objects.get_or_create(business=biz, service_type='appointments', defaults=dict(
            plan_code='appointments_base', provider=SubscriptionV2.Provider.MANUAL,
            external_reference=f'QA-T-{slug}', status=SubscriptionV2.Status.ACTIVE))
        service, _ = AppointmentService.objects.get_or_create(business=biz, name='Consulta QA', defaults=dict(
            duration_minutes=30, price=Decimal('1000'), deposit_type=AppointmentService.DepositType.NONE))
        pro, _ = AppointmentProfessional.objects.get_or_create(business=biz, name='Profesional QA')
        pro.services.add(service)
        for professional in (None, pro):
            for weekday in range(7):
                AppointmentSchedule.objects.get_or_create(business=biz, professional=professional, weekday=weekday,
                                                          defaults={'start_time': '09:00', 'end_time': '18:00'})
        owner, _ = User.objects.get_or_create(username=f'qa-owner-{key}', defaults={'email': f'qa-owner-{key}@qa.test'})
        owner.set_password(secrets['QA_OWNER_PASSWORD'])
        owner.save()
        Membership.objects.get_or_create(user=owner, business=biz, defaults={'role': 'owner'})
        state[key] = {'business_id': biz.pk, 'owner': owner.email, 'service_id': str(service.pk),
                      'professional_id': str(pro.pk)}

open(f'{RT}/world.json', 'w').write(json.dumps(state, indent=2))
print(json.dumps(state))
