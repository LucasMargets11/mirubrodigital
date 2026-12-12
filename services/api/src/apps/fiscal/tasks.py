"""Tareas de Celery de facturación. Solo despiertan al proceso: el trabajo
pendiente vive en PostgreSQL (`DevEmissionRequest`, campos de conciliación)."""
from __future__ import annotations

from celery import shared_task
from django.conf import settings


@shared_task(name='fiscal.process_dev_queue')
def process_dev_queue_task():
    if not settings.DEBUG:
        return {'skipped': 'debug_required'}
    from .dev_operations import process_dev_queue

    return vars(process_dev_queue(worker='celery'))
