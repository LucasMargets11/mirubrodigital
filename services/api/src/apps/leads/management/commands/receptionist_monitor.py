"""PROD-13F — Estado funcional del recepcionista (solo lectura) para el monitor del host.

  python manage.py receptionist_monitor            # TSV: gravedad<TAB>clave<TAB>mensaje
  python manage.py receptionist_monitor --json

Lo invoca `infra/recepcionista/monitor.sh` (docker exec). Sin escrituras ni
llamadas externas; reglas y gravedades en
`apps.leads.services.receptionist_monitoring`. Sale 0 si pudo evaluar (haya o
no hallazgos) y 2 si no: el monitor lo informa como falla de la comprobación.
"""
from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError

from apps.leads.services.receptionist_monitoring import evaluate_receptionist_health


class Command(BaseCommand):
    help = 'Estado funcional del recepcionista (solo lectura) para el monitor del host (PROD-13F).'
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument('--json', action='store_true', help='Salida JSON en vez de TSV.')

    def handle(self, *args, **options):
        try:
            findings = evaluate_receptionist_health()
        except Exception as exc:  # noqa: BLE001 - solo el tipo: el mensaje puede traer valores
            raise CommandError(f'receptionist_monitor: no se pudo evaluar ({type(exc).__name__})', returncode=2)
        if options['json']:
            self.stdout.write(json.dumps([f.as_dict() for f in findings], ensure_ascii=False))
        else:
            for finding in findings:
                self.stdout.write(finding.tsv())
