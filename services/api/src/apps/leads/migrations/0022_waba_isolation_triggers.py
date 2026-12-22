# PROD-14 PR 3.2: aislamiento por WABA y número en PostgreSQL (alternativa A).
#
# Regla (la misma que aplican las vías de servicio con `require_waba_isolation`
# y `embedded_signup_claim`): dos «titularidades» de comercios DISTINTOS que
# comparten WABA (no vacía) o número no pueden coexistir si alguna es de
# Embedded Signup. Titularidades:
#   - canal ACTIVO (ES si su evidencia dice source=embedded_signup o un alta
#     linked/completed lo apunta);
#   - alta de Embedded Signup que reserva (exchanged, registering, registered,
#     linked): siempre ES, por su WABA y número verificados.
# Canales asistidos de varios comercios en una WABA de plataforma: permitido.
# Canales inactivos y altas terminadas no son titularidad (no bloquean).
#
# Mecanismo: triggers de restricción DEFERRABLE INITIALLY DEFERRED por fila.
# Al confirmar, cada evento:
#   1. relee su propia fila (estado FINAL de la transacción, nunca NEW). La
#      fila está bloqueada por esta transacción (la escribió): nadie la cambia;
#   2. si es un alta que clasifica un canal, bloquea ese canal (FOR SHARE) y lo
#      lee recién entonces: espera a quien lo esté modificando;
#   3. toma los locks consultivos de WABA y número (mismo namespace y hash que
#      `lock_waba`; orden fijo WABA → número);
#   4. con esos locks, busca conflictos con sentencias nuevas: en READ
#      COMMITTED cada sentencia toma un snapshot nuevo y ve lo confirmado por
#      quien tuvo el lock antes (PostgreSQL libera los locks después de hacer
#      visible el commit).
# Solo READ COMMITTED (el nivel de Django): REPEATABLE READ y SERIALIZABLE leen
# con un snapshot anterior al lock y se rechazan al escribir titularidades.
#
# Aplicación: valida los datos existentes y crea los triggers en la misma
# transacción, con ambas tablas en SHARE ROW EXCLUSIVE y lock_timeout de 5 s.
# No modifica datos. Con violaciones preexistentes la migración aborta.
# Reversible (DROP TRIGGER / FUNCTION). Ver
# docs/PROD14_PR3_2_AISLAMIENTO_POSTGRESQL.md.

from django.db import migrations

# PR 4.1: versión FIJA de la regla (inmutable). No importar `waba_isolation_sql`
# (regla vigente): un cambio futuro de la regla no debe alterar esta migración.
from apps.leads.waba_isolation_rule_v1 import CLASSIFYING, RESERVING, VIOLATIONS_QUERY, channel_is_es

FUNCTIONS = f"""
CREATE OR REPLACE FUNCTION leads_channel_is_es(p_channel uuid, p_evidence jsonb)
RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT {channel_is_es('p_channel', 'p_evidence')}
$$;

-- Orden fijo: WABA (el que ya toman las vías de servicio) y después número.
CREATE OR REPLACE FUNCTION leads_waba_isolation_lock(p_waba text, p_phone text)
RETURNS void LANGUAGE plpgsql VOLATILE AS $$
BEGIN
  IF NULLIF(p_waba, '') IS NOT NULL THEN
    PERFORM pg_advisory_xact_lock(1463894593, hashtext(p_waba));   -- 'WABA' = lock_waba()
  END IF;
  IF NULLIF(p_phone, '') IS NOT NULL THEN
    PERFORM pg_advisory_xact_lock(1346915909, hashtext(p_phone));  -- 'PHNE'
  END IF;
END $$;

-- El chequeo depende de leer, DESPUÉS del lock, lo que confirmó la otra
-- transacción. REPEATABLE READ y SERIALIZABLE leen con el snapshot del inicio
-- de la transacción (anterior al lock); SSI no detecta el conflicto cuando la
-- otra transacción es READ COMMITTED. Solo se admite READ COMMITTED (READ
-- UNCOMMITTED es idéntico en PostgreSQL). Falla cerrada.
CREATE OR REPLACE FUNCTION leads_waba_isolation_require_level()
RETURNS void LANGUAGE plpgsql VOLATILE AS $$
BEGIN
  IF current_setting('transaction_isolation') NOT IN ('read committed', 'read uncommitted') THEN
    RAISE EXCEPTION 'waba_isolation_unsupported_isolation_level'
      USING ERRCODE = '0A000', HINT = 'Las titularidades de WhatsApp se escriben en READ COMMITTED.';
  END IF;
END $$;

CREATE OR REPLACE FUNCTION leads_waba_isolation_conflict(
  p_business bigint, p_waba text, p_phone text, p_es boolean, p_channel uuid, p_signup uuid
) RETURNS text LANGUAGE plpgsql VOLATILE AS $$
DECLARE
  w text := NULLIF(p_waba, '');
  p text := NULLIF(p_phone, '');
BEGIN
  IF w IS NULL AND p IS NULL THEN
    RETURN NULL;
  END IF;
  IF EXISTS (
    SELECT 1 FROM leads_agentchannel c
    WHERE c.is_active AND c.business_id <> p_business
      AND (p_channel IS NULL OR c.id <> p_channel)
      AND ((w IS NOT NULL AND c.waba_id = w) OR (p IS NOT NULL AND c.phone_number_id = p))
      AND (p_es OR leads_channel_is_es(c.id, c.meta_verification))
  ) THEN
    RETURN 'waba_shared';
  END IF;
  IF EXISTS (
    SELECT 1 FROM leads_whatsappembeddedsignup s
    WHERE s.status IN {RESERVING} AND s.business_id <> p_business
      AND (p_signup IS NULL OR s.id <> p_signup)
      AND ((w IS NOT NULL AND s.verified_waba_id = w) OR (p IS NOT NULL AND s.verified_phone_number_id = p))
  ) THEN
    RETURN 'signup_in_progress';
  END IF;
  RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION leads_waba_isolation_raise(p_reason text, p_detail text)
RETURNS void LANGUAGE plpgsql VOLATILE AS $$
BEGIN
  RAISE EXCEPTION 'waba_isolation_violation: %', p_reason
    USING ERRCODE = '23P01', CONSTRAINT = 'leads_waba_isolation', DETAIL = p_detail;
END $$;

CREATE OR REPLACE FUNCTION leads_agentchannel_waba_isolation()
RETURNS trigger LANGUAGE plpgsql VOLATILE AS $$
DECLARE
  r leads_agentchannel%ROWTYPE;
  reason text;
BEGIN
  -- Estado final de la fila (NEW puede ser intermedio). La fila está bloqueada
  -- por esta transacción: sus valores no cambian hasta el commit.
  SELECT * INTO r FROM leads_agentchannel WHERE id = NEW.id;
  IF NOT FOUND OR NOT r.is_active THEN
    RETURN NULL;
  END IF;
  PERFORM leads_waba_isolation_require_level();
  PERFORM leads_waba_isolation_lock(r.waba_id, r.phone_number_id);
  -- Clasificación ES y conflictos: sentencia nueva, después de los locks.
  reason := leads_waba_isolation_conflict(
    r.business_id, r.waba_id, r.phone_number_id, leads_channel_is_es(r.id, r.meta_verification), r.id, NULL);
  IF reason IS NOT NULL THEN
    PERFORM leads_waba_isolation_raise(reason, format('channel=%s', r.id));
  END IF;
  RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION leads_whatsappembeddedsignup_waba_isolation()
RETURNS trigger LANGUAGE plpgsql VOLATILE AS $$
DECLARE
  s leads_whatsappembeddedsignup%ROWTYPE;
  c leads_agentchannel%ROWTYPE;
  classifies boolean;
  reason text;
BEGIN
  SELECT * INTO s FROM leads_whatsappembeddedsignup WHERE id = NEW.id;
  IF NOT FOUND THEN
    RETURN NULL;
  END IF;
  classifies := s.channel_id IS NOT NULL AND s.status IN {CLASSIFYING};
  -- 0. El alta convierte su canal en ES. El canal puede estar cambiando en otra
  -- transacción (activación, WABA, número, comercio, evidencia): se bloquea
  -- ANTES de leerlo y de tomar locks consultivos, y se usa la versión vigente.
  IF classifies THEN
    SELECT * INTO c FROM leads_agentchannel WHERE id = s.channel_id FOR SHARE;
  END IF;
  -- 1. La reserva del alta (WABA y número verificados).
  IF s.status IN {RESERVING}
     AND (NULLIF(s.verified_waba_id, '') IS NOT NULL OR NULLIF(s.verified_phone_number_id, '') IS NOT NULL) THEN
    PERFORM leads_waba_isolation_require_level();
    PERFORM leads_waba_isolation_lock(s.verified_waba_id, s.verified_phone_number_id);
    reason := leads_waba_isolation_conflict(
      s.business_id, s.verified_waba_id, s.verified_phone_number_id, TRUE, NULL, s.id);
    IF reason IS NOT NULL THEN
      PERFORM leads_waba_isolation_raise(reason, format('signup=%s', s.id));
    END IF;
  END IF;
  -- 2. Titularidad del canal clasificado (versión vigente, ya bloqueada).
  IF classifies AND c.id IS NOT NULL AND c.is_active THEN
    PERFORM leads_waba_isolation_require_level();
    PERFORM leads_waba_isolation_lock(c.waba_id, c.phone_number_id);
    reason := leads_waba_isolation_conflict(c.business_id, c.waba_id, c.phone_number_id, TRUE, c.id, NULL);
    IF reason IS NOT NULL THEN
      PERFORM leads_waba_isolation_raise(reason, format('channel=%s signup=%s', c.id, s.id));
    END IF;
  END IF;
  RETURN NULL;
END $$;
"""

LOCK = """
-- Sin escrituras concurrentes entre la validación y la instalación (lecturas
-- y SELECT ... FOR UPDATE/SHARE permitidos). Espera a lo sumo 5 s a que
-- terminen las escrituras en curso; si no, aborta y se reintenta el despliegue.
SET LOCAL lock_timeout = '5s';
LOCK TABLE leads_agentchannel, leads_whatsappembeddedsignup IN SHARE ROW EXCLUSIVE MODE;
"""

VALIDATE = f"""
DO $$
DECLARE n integer;
BEGIN
  SELECT count(*) INTO n FROM ({VIOLATIONS_QUERY}) v;
  IF n > 0 THEN
    RAISE EXCEPTION 'waba_isolation: % violaciones preexistentes (manage.py check_whatsapp_waba_isolation). '
                    'No se modificó ningún dato.', n;
  END IF;
END $$;
"""

TRIGGERS = """
CREATE CONSTRAINT TRIGGER leads_agentchannel_waba_isolation
  AFTER INSERT OR UPDATE OF is_active, business_id, waba_id, phone_number_id, meta_verification
  ON leads_agentchannel DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW EXECUTE FUNCTION leads_agentchannel_waba_isolation();

CREATE CONSTRAINT TRIGGER leads_whatsappembeddedsignup_waba_isolation
  AFTER INSERT OR UPDATE OF status, business_id, verified_waba_id, verified_phone_number_id, channel_id
  ON leads_whatsappembeddedsignup DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW EXECUTE FUNCTION leads_whatsappembeddedsignup_waba_isolation();
"""

DROP_TRIGGERS = """
DROP TRIGGER IF EXISTS leads_agentchannel_waba_isolation ON leads_agentchannel;
DROP TRIGGER IF EXISTS leads_whatsappembeddedsignup_waba_isolation ON leads_whatsappembeddedsignup;
"""

DROP_FUNCTIONS = """
DROP FUNCTION IF EXISTS leads_agentchannel_waba_isolation();
DROP FUNCTION IF EXISTS leads_whatsappembeddedsignup_waba_isolation();
DROP FUNCTION IF EXISTS leads_waba_isolation_raise(text, text);
DROP FUNCTION IF EXISTS leads_waba_isolation_conflict(bigint, text, text, boolean, uuid, uuid);
DROP FUNCTION IF EXISTS leads_waba_isolation_require_level();
DROP FUNCTION IF EXISTS leads_waba_isolation_lock(text, text);
DROP FUNCTION IF EXISTS leads_channel_is_es(uuid, jsonb);
"""


class Migration(migrations.Migration):
    # Una sola transacción: lock, validación y triggers juntos (o nada).
    atomic = True

    dependencies = [
        ('leads', '0021_pr3_1_connection_ref_rejections_deletion_review'),
    ]

    # Reversión (orden inverso): DROP TRIGGER, después DROP FUNCTION. No toca datos.
    operations = [
        migrations.RunSQL(sql=LOCK, reverse_sql=migrations.RunSQL.noop),
        migrations.RunSQL(sql=VALIDATE, reverse_sql=migrations.RunSQL.noop),
        migrations.RunSQL(sql=FUNCTIONS, reverse_sql=DROP_FUNCTIONS),
        migrations.RunSQL(sql=TRIGGERS, reverse_sql=DROP_TRIGGERS),
    ]
