"""Proceso aparte de la emisión simulada en API DEV (incremento 3).

Ejecuta las `DevEmissionRequest` pendientes (una llamada cada una, nunca
reintenta un envío que pudo haber salido), recupera procesos caídos y concilia
dentro de los límites. Puede correr en varias instancias a la vez.

    python manage.py fiscal_dev_worker --once
    python manage.py fiscal_dev_worker --interval 15
"""
from __future__ import annotations

import os
import socket
import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = 'Procesa solicitudes de emisión DEV y conciliaciones (solo con DEBUG).'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true', help='Una sola pasada.')
        parser.add_argument('--interval', type=float, default=15.0, help='Segundos entre pasadas.')

    def handle(self, *args, once=False, interval=15.0, **options):
        if not settings.DEBUG:
            raise CommandError('Solo desarrollo: requiere DEBUG=True.')
        from apps.fiscal.dev_operations import process_dev_queue

        worker = f'{socket.gethostname()}:{os.getpid()}'
        while True:
            report = process_dev_queue(worker=worker)
            self.stdout.write(' '.join(f'{k}={v}' for k, v in vars(report).items()))
            if once:
                return
            time.sleep(max(interval, 1.0))
