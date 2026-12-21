"""PROD-14 PR 3.2: chequeo programado (solo detectivo) del aislamiento por WABA.

Corre la misma regla que los triggers de la migración 0022 sobre los datos
reales. NUNCA modifica canales ni altas: deja evidencia operativa y avisa.

- Sin violaciones: log informativo con el conteo.
- Con violaciones: log de error (`waba_isolation violations=N`, la señal para
  la alerta) y un registro de auditoría de sistema
  `WHATSAPP_WABA_ISOLATION_VIOLATION` con ids y motivos (sin tokens ni datos
  de contacto), uno por corrida mientras persistan.

La resolución es manual (ver docs/PROD14_PR3_2_AISLAMIENTO_POSTGRESQL.md).
"""
from __future__ import annotations

import logging

from apps.accounts.models import AccessAuditLog
from apps.leads.models import waba_isolation_violations

logger = logging.getLogger('apps.leads.waba_isolation')

AUDIT_ACTION = 'WHATSAPP_WABA_ISOLATION_VIOLATION'
MAX_IN_AUDIT = 50


def run_waba_isolation_check() -> dict:
    found = waba_isolation_violations()
    if not found:
        logger.info('waba_isolation ok violations=0')
        return {'violations': 0}
    logger.error('waba_isolation violations=%s', len(found))
    AccessAuditLog.objects.create(
        action=AUDIT_ACTION, actor=None, actor_type=AccessAuditLog.ActorType.SYSTEM, business=None,
        entity_type='waba_isolation', entity_id='scheduled_check',
        details={
            'source': 'system', 'violations': len(found), 'items': found[:MAX_IN_AUDIT],
            'truncated': len(found) > MAX_IN_AUDIT, 'local_effect': 'none',
        },
    )
    return {'violations': len(found)}
