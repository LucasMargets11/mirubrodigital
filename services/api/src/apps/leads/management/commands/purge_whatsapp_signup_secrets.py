"""PROD-14: cierra intentos de Embedded Signup vencidos y borra sus secretos.

Idempotente y sin llamadas a Meta. Lo mismo corre cada hora en Celery beat;
este comando sirve para correrlo a mano (p. ej. sin beat).
"""
from django.core.management.base import BaseCommand

from apps.leads.services.whatsapp_embedded_signup import purge_expired_signups


class Command(BaseCommand):
    help = 'Cierra intentos de Embedded Signup vencidos y borra sus secretos temporales.'

    def handle(self, *args, **options):
        counts = purge_expired_signups()
        self.stdout.write(' '.join(f'{key}={value}' for key, value in sorted(counts.items())))
