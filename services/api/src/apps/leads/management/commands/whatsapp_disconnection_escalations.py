"""Escalamiento de desconexiones de WhatsApp — PROD-14 PR 3.1.

Desconexiones cuya desuscripción remota no se confirmó y ya no tienen reintento
automático (`escalated_at`), o que siguen abiertas. No llama a Meta. Cada
acción manual exige un usuario del equipo de la plataforma y una nota, y queda
auditada.

    manage.py whatsapp_disconnection_escalations list [--all]
    manage.py whatsapp_disconnection_escalations retry <id> --reviewer <email> --note "..."
    manage.py whatsapp_disconnection_escalations close <id> --reviewer <email> --note "..."

`close` descarta el token propio y deja `webhook=unconfirmed`: no afirma que
Meta haya dejado de enviar avisos ni revoca permisos en Meta. Sin acción
manual, el token se descarta igual al vencer `CREDENTIAL_MAX_PENDING`.

`retry` solo usa la credencial propia de esa desconexión. Si ya fue
descartada o es ilegible (`whatsapp_credential_unreadable`), o es de
plataforma o de otro comercio (`whatsapp_credential_not_owned`), se rechaza:
no se recupera ni se reemplaza por otra. Corresponde `close`; retirar la
suscripción requiere que el comercio deje de compartir la cuenta en Meta o
una autorización nueva otorgada por el comercio.
"""
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from apps.leads.models import WhatsAppDisconnection
from apps.leads.services import whatsapp_disconnection as wd


class Command(BaseCommand):
    help = 'Lista y resuelve manualmente desconexiones de WhatsApp con la limpieza remota pendiente.'

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest='action', required=True)
        listing = sub.add_parser('list')
        listing.add_argument('--all', action='store_true', help='También las abiertas sin escalar.')
        for name in ('retry', 'close'):
            action = sub.add_parser(name)
            action.add_argument('disconnection_id')
            action.add_argument('--reviewer', required=True)
            action.add_argument('--note', required=True)

    def handle(self, *args, **options):
        if options['action'] == 'list':
            qs = WhatsAppDisconnection.objects.exclude(status=WhatsAppDisconnection.Status.COMPLETED)
            if not options['all']:
                qs = qs.filter(escalated_at__isnull=False)
            for item in qs.order_by('created_at')[:500]:
                self.stdout.write(self._line(item))
            return
        reviewer = get_user_model().objects.filter(email__iexact=options['reviewer'], is_active=True).first()
        try:
            if options['action'] == 'retry':
                item = wd.request_manual_retry(options['disconnection_id'], reviewer=reviewer, note=options['note'])
            else:
                item = wd.close_unconfirmed(
                    options['disconnection_id'], reason='manual', reviewer=reviewer, note=options['note'],
                )
        except wd.EscalationError as exc:
            raise CommandError(exc.code) from None
        except WhatsAppDisconnection.DoesNotExist:
            raise CommandError('not_found') from None
        self.stdout.write(self._line(item))

    @staticmethod
    def _line(item: WhatsAppDisconnection) -> str:
        # Sin tokens ni datos de contacto: ids, estados, códigos y fechas.
        due = (item.created_at + wd.CREDENTIAL_MAX_PENDING).isoformat()
        return (
            f'{item.pk} business={item.business_id} status={item.status} webhook={item.webhook} '
            f'code={item.last_error_code or "-"} attempts={item.attempts} '
            f'escalated={item.escalated_at.isoformat() if item.escalated_at else "-"} credential_discard_due={due}'
        )
