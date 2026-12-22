"""PROD-14 PR 4.3 — Datos de Turnos/Clientes del comercio C para comprobar que
la eliminación de la Recepcionista IA no los toca (manage.py shell).
Cliente y turno ficticios con el MISMO teléfono que el contacto P1 a eliminar."""
import datetime as dt
import json

from django.utils import timezone

from apps.appointments.models import Appointment, AppointmentProfessional, AppointmentService
from apps.customers.models import Customer

world = json.load(open('/runtime/world.json'))
biz_id = world['c']['business_id']
service = AppointmentService.objects.get(business_id=biz_id, name='Consulta QA')
pro = AppointmentProfessional.objects.get(business_id=biz_id, name='Profesional QA')
customer, _ = Customer.objects.get_or_create(business_id=biz_id, name='Cliente QA P1',
                                             defaults={'phone': '5491155556001', 'tags': ['qa']})
start = (timezone.now() + dt.timedelta(days=3)).replace(hour=14, minute=0, second=0, microsecond=0)
appt, _ = Appointment.objects.get_or_create(
    business_id=biz_id, customer=customer, start_at=start, defaults=dict(
        service=service, professional=pro, customer_name=customer.name, customer_phone=customer.phone,
        end_at=start + dt.timedelta(minutes=30), status='confirmed', service_name=service.name,
        service_duration_minutes=30, service_price=service.price, deposit_type=service.deposit_type,
        deposit_value=service.deposit_value))
print(json.dumps({'customer': customer.pk, 'appointment': str(appt.pk)}))
