"""Revisión manual de solicitudes de eliminación de datos de Meta — PROD-14 PR 3.1.

Solo LEE y REGISTRA decisiones: no busca datos de personas ni de comercios y
no borra nada. Lo que se decide afuera (identidad del solicitante, qué
comercio tiene sus datos, la eliminación misma) sigue el procedimiento
aprobado; acá queda el resultado, quién lo registró y cuándo (auditado).

    manage.py review_meta_data_deletion list [--status review_pending]
    manage.py review_meta_data_deletion show <codigo>
    manage.py review_meta_data_deletion resolve <codigo> --outcome no_data_confirmed \\
        --reviewer <email del equipo> --note "texto operativo sin datos personales" \\
        [--identification identified|unidentifiable]

`deleted` no se registra por esta vía (falta el procedimiento aprobado, PR 4).
"""
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from apps.leads.models import MetaDataDeletionRequest
from apps.leads.services import meta_callbacks as mc


class Command(BaseCommand):
    help = 'Lista y registra la revisión manual de solicitudes de eliminación de datos de Meta (sin borrar nada).'

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest='action', required=True)
        listing = sub.add_parser('list')
        listing.add_argument('--status', choices=MetaDataDeletionRequest.Status.values)
        show = sub.add_parser('show')
        show.add_argument('code')
        resolve = sub.add_parser('resolve')
        resolve.add_argument('code')
        resolve.add_argument('--outcome', required=True, choices=[str(o) for o in mc.REVIEW_OUTCOMES])
        resolve.add_argument('--reviewer', required=True, help='Email de un usuario del equipo de la plataforma.')
        resolve.add_argument('--note', required=True)
        resolve.add_argument('--identification', choices=MetaDataDeletionRequest.Identification.values)

    def handle(self, *args, **options):
        action = options['action']
        if action == 'list':
            qs = MetaDataDeletionRequest.objects.order_by('created_at')
            if options.get('status'):
                qs = qs.filter(status=options['status'])
            for item in qs[:500]:
                self.stdout.write(self._line(item))
            return
        code = (options['code'] or '').strip().upper()
        if action == 'show':
            item = MetaDataDeletionRequest.objects.filter(confirmation_code=code).first()
            if item is None:
                raise CommandError('not_found')
            self.stdout.write(self._line(item))
            return
        reviewer = get_user_model().objects.filter(email__iexact=options['reviewer'], is_active=True).first()
        try:
            item = mc.record_review(
                code, outcome=options['outcome'], reviewer=reviewer, note=options['note'],
                identification=options.get('identification'),
            )
        except mc.ReviewError as exc:
            raise CommandError(exc.code) from None
        self.stdout.write(self._line(item))

    @staticmethod
    def _line(item: MetaDataDeletionRequest) -> str:
        # Sin digest ni nota: solo código, estados y fechas.
        return (
            f'{item.confirmation_code} status={item.status} identification={item.identification} '
            f'requests={item.requests_count} received={item.created_at.date().isoformat()} '
            f'reviewed={item.reviewed_at.date().isoformat() if item.reviewed_at else "-"}'
        )
