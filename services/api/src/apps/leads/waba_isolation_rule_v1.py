"""PROD-14 PR 3.2 — regla de aislamiento por WABA y número, VERSIÓN 1. INMUTABLE.

NO EDITAR. Este módulo es la fuente versionada de la regla que instala la
migración histórica `0022_waba_isolation_triggers` (función de clasificación
ES de los triggers y validación previa). Editarlo cambiaría retroactivamente
lo que 0022 crea al aplicarse en una base nueva o al reaplicarse después de un
rollback: el resultado dependería de cuándo se corrió la migración.

PR 4.1: la prueba `test_waba_isolation_rule_versions` fija el hash del SQL que
renderiza 0022 a partir de este módulo; cualquier cambio la rompe.

Cambiar la regla = módulo nuevo `waba_isolation_rule_v2.py` + migración nueva
que redefina las funciones de los triggers con v2 + apuntar
`waba_isolation_sql` (la regla VIGENTE, que usa la detección) a v2. 0022 sigue
importando v1.

La detección (`models.waba_isolation_violations`, `check_whatsapp_waba_isolation`,
chequeo programado) no importa este módulo directamente: usa
`waba_isolation_sql`, que reexporta la versión vigente (hoy, esta).
"""

# Altas que reservan su WABA y número verificados.
RESERVING = "('exchanged', 'registering', 'registered', 'linked')"
# Altas que convierten en Embedded Signup el canal que apuntan.
CLASSIFYING = "('linked', 'completed')"


def channel_is_es(channel_id: str, evidence: str) -> str:
    """Expresión SQL: el canal es de Embedded Signup (evidencia o alta que lo apunta)."""
    return (
        f"(COALESCE({evidence} ->> 'source', '') = 'embedded_signup' "
        f"OR EXISTS (SELECT 1 FROM leads_whatsappembeddedsignup es_s "
        f"WHERE es_s.channel_id = {channel_id} AND es_s.status IN {CLASSIFYING}))"
    )


# Pares de titularidades de comercios distintos que comparten WABA (no vacía)
# o número, cuando alguna es de Embedded Signup. Solo ids y motivos.
VIOLATIONS_QUERY = f"""
SELECT 'waba_shared' AS reason, a.id AS channel_id, b.id AS other_channel_id, NULL::uuid AS signup_id,
       a.business_id::bigint AS business_id, b.business_id::bigint AS other_business_id
FROM leads_agentchannel a
JOIN leads_agentchannel b
  ON a.id < b.id AND a.business_id <> b.business_id
 AND ((a.waba_id <> '' AND a.waba_id = b.waba_id) OR (a.phone_number_id <> '' AND a.phone_number_id = b.phone_number_id))
WHERE a.is_active AND b.is_active
  AND ({channel_is_es('a.id', 'a.meta_verification')} OR {channel_is_es('b.id', 'b.meta_verification')})
UNION ALL
SELECT 'signup_in_progress', c.id, NULL::uuid, s.id, c.business_id::bigint, s.business_id::bigint
FROM leads_agentchannel c
JOIN leads_whatsappembeddedsignup s
  ON c.business_id <> s.business_id
 AND ((c.waba_id <> '' AND c.waba_id = s.verified_waba_id)
      OR (s.verified_phone_number_id <> '' AND c.phone_number_id = s.verified_phone_number_id))
WHERE c.is_active AND s.status IN {RESERVING}
UNION ALL
SELECT 'signup_in_progress', NULL::uuid, NULL::uuid, s1.id, s1.business_id::bigint, s2.business_id::bigint
FROM leads_whatsappembeddedsignup s1
JOIN leads_whatsappembeddedsignup s2
  ON s1.id < s2.id AND s1.business_id <> s2.business_id
 AND ((s1.verified_waba_id <> '' AND s1.verified_waba_id = s2.verified_waba_id)
      OR (s1.verified_phone_number_id <> '' AND s1.verified_phone_number_id = s2.verified_phone_number_id))
WHERE s1.status IN {RESERVING} AND s2.status IN {RESERVING}
"""
