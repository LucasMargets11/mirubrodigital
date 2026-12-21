"""PROD-14 PR 3.2: SQL ÚNICO de la regla de aislamiento por WABA y número.

Lo usan la migración 0022 (función de clasificación ES de los triggers y
validación previa) y la detección (`models.waba_isolation_violations`,
`check_whatsapp_waba_isolation`, chequeo programado). La detección ejecuta
`VIOLATIONS_QUERY` directamente: es una consulta de solo lectura que no
depende de ninguna función creada por 0022, así que funciona antes de aplicar
0022, después y con 0022 revertida.

Cambiar la regla exige una migración nueva que redefina las funciones de los
triggers: las bases existentes conservan lo que instaló la migración que ya
corrió. La prueba de deriva de `test_waba_isolation_pr3_2` compara la función
instalada con este módulo.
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
