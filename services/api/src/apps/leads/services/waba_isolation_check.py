"""PROD-14 PR 3.2: chequeo programado (solo detectivo) del aislamiento por WABA.

Corre la misma regla que los triggers de la migración 0022 sobre los datos
reales. NUNCA modifica canales ni altas: deja evidencia operativa y avisa.

- Sin violaciones: log informativo con el conteo.
- Con violaciones: log de error (`waba_isolation violations=N`, la señal para
  la alerta) y un registro de auditoría de sistema
  `WHATSAPP_WABA_ISOLATION_VIOLATION` con ids y motivos (sin tokens ni datos
  de contacto), uno por corrida mientras persistan.
- PR 4.1: SIEMPRE, además, un registro `WHATSAPP_ISOLATION_CHECK_COMPLETED`
  con el conteo (latido): permite alertar si el chequeo diario deja de correr.
  Una ejecución pedida desde Platform Admin lo registra con el usuario del
  equipo que la pidió.

La resolución es manual (ver docs/PROD14_PR3_2_AISLAMIENTO_POSTGRESQL.md y el
runbook de docs/PROD14_PR4_1_PREPARACION_OPERATIVA.md).
"""
from __future__ import annotations

import logging

from apps.accounts.models import AccessAuditLog
from apps.leads.models import waba_isolation_violations

logger = logging.getLogger('apps.leads.waba_isolation')

AUDIT_ACTION = 'WHATSAPP_WABA_ISOLATION_VIOLATION'
CHECK_COMPLETED_ACTION = 'WHATSAPP_ISOLATION_CHECK_COMPLETED'
MAX_IN_AUDIT = 50


def run_waba_isolation_check(*, actor=None) -> dict:
    """`actor=None`: corrida programada (sistema). Con `actor` (equipo de la
    plataforma): corrida manual desde Platform Admin. Devuelve el conteo."""
    found = waba_isolation_violations()
    details = {'violations': len(found), 'trigger': 'scheduled' if actor is None else 'manual', 'local_effect': 'none'}
    if found:
        logger.error('waba_isolation violations=%s', len(found))
        violation = AccessAuditLog.objects.create(
            action=AUDIT_ACTION, actor=None, actor_type=AccessAuditLog.ActorType.SYSTEM, business=None,
            entity_type='waba_isolation', entity_id='scheduled_check',
            details={
                'source': 'system', 'violations': len(found), 'items': found[:MAX_IN_AUDIT],
                'truncated': len(found) > MAX_IN_AUDIT, 'local_effect': 'none',
            },
        )
        details['violation_audit_id'] = violation.pk
    else:
        logger.info('waba_isolation ok violations=0')
    if actor is None:
        AccessAuditLog.objects.create(
            action=CHECK_COMPLETED_ACTION, actor=None, actor_type=AccessAuditLog.ActorType.SYSTEM, business=None,
            entity_type='waba_isolation', entity_id='scheduled_check', details={'source': 'system', **details},
        )
    else:
        from apps.accounts.platform_audit import record_platform_action

        record_platform_action(
            action=CHECK_COMPLETED_ACTION, actor=actor, business=None, platform_scope=True,
            entity_type='waba_isolation', entity_id='manual_check', details={'source': 'platform_admin', **details},
        )
    return {'violations': len(found)}
