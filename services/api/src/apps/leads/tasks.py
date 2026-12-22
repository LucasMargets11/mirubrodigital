"""Tareas Celery de apps.leads (MIRUBRO TAKEOVER 05A).

La política de reintentos de los comandos takeover/release vive en la DB
(`TakeoverCommand.attempts` / `next_attempt_at`, ver `services.takeover`), no
en Celery: sin autoretry. Un redelivery de la task (acks_late) ve el comando
`delivering`/final y no reenvía; el Beat recupera kicks perdidos.
"""
from __future__ import annotations

from celery import shared_task


@shared_task(name='leads.deliver_takeover_command', acks_late=True)
def deliver_takeover_command(command_id):
    from apps.leads.services.takeover import deliver_takeover_command as deliver

    return deliver(command_id)


@shared_task(name='leads.retry_due_takeover_commands', acks_late=True)
def retry_due_takeover_commands():
    from apps.leads.services.takeover import retry_due_takeover_commands as sweep

    return sweep()


@shared_task(name='leads.deliver_staff_message', acks_late=True)
def deliver_staff_message(message_id):
    from apps.leads.services.human_messages import deliver_staff_message as deliver

    return deliver(message_id)


@shared_task(name='leads.retry_due_staff_messages', acks_late=True)
def retry_due_staff_messages():
    from apps.leads.services.human_messages import retry_due_staff_messages as sweep

    return sweep()


@shared_task(name='leads.purge_whatsapp_signup_secrets', acks_late=True)
def purge_whatsapp_signup_secrets():
    from apps.leads.services.whatsapp_embedded_signup import purge_expired_signups

    return purge_expired_signups()


@shared_task(name='leads.retry_whatsapp_disconnections', acks_late=True)
def retry_whatsapp_disconnections():
    from apps.leads.services.whatsapp_disconnection import retry_pending_disconnections

    return retry_pending_disconnections()


@shared_task(name='leads.confirm_whatsapp_credential_rejection', acks_late=True)
def confirm_whatsapp_credential_rejection(rejection_id):
    from apps.leads.services.whatsapp_credential_rejections import confirm_rejection

    return confirm_rejection(rejection_id)


@shared_task(name='leads.check_whatsapp_waba_isolation', acks_late=True)
def check_whatsapp_waba_isolation():
    """PROD-14 PR 3.2: solo detecta y deja evidencia; nunca modifica canales."""
    from apps.leads.services.waba_isolation_check import run_waba_isolation_check

    return run_waba_isolation_check()


@shared_task(name='leads.retry_whatsapp_credential_rejections', acks_late=True)
def retry_whatsapp_credential_rejections():
    from apps.leads.services.whatsapp_credential_rejections import retry_due_rejections

    return retry_due_rejections()


@shared_task(name='leads.sync_whatsapp_ops_alerts', acks_late=True)
def sync_whatsapp_ops_alerts():
    """PROD-14 PR 4.1: notificaciones del panel (deduplicadas) para las señales
    operativas de WhatsApp. No hace nada con WHATSAPP_OPS_ALERTS_ENABLED=false."""
    from apps.leads.services.whatsapp_ops_alerts import sync_admin_notifications

    return sync_admin_notifications()
