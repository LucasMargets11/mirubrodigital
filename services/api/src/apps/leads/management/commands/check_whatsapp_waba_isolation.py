"""PROD-14 PR 3 / 3.2: verifica la regla de aislamiento por WABA sobre los datos reales.

Solo lectura y sin llamadas a Meta. Detecta violaciones escritas por vías que no
pasan por los servicios ni por `AgentChannel.save()` (SQL directo, `update()`,
`bulk_create`, fixtures, migraciones) o con los triggers de 0022 deshabilitados.
Misma regla que los triggers. Sale con código 1 si encuentra alguna,
para poder usarlo en un chequeo programado o antes de un despliegue.
"""
from django.core.management.base import BaseCommand, CommandError

from apps.leads.models import waba_isolation_violations


class Command(BaseCommand):
    help = 'Verifica (solo lectura) que ninguna WABA de Embedded Signup se comparta con otro comercio.'

    def handle(self, *args, **options):
        found = waba_isolation_violations()
        if not found:
            self.stdout.write('waba_isolation ok violations=0')
            return
        for item in found:
            self.stdout.write(
                f"violation reason={item['reason']} channel={item['channel_id'] or '-'} "
                f"other_channel={item['other_channel_id'] or '-'} signup={item['signup_id'] or '-'} "
                f"business={item['business_id']} other_business={item['other_business_id']}"
            )
        raise CommandError(f'waba_isolation violations={len(found)}')
