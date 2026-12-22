# YC-1: YCloud como proveedor de WhatsApp en coexistencia.
#
# 1. Preflight de SOLO LECTURA dentro de la misma transacción (tablas en SHARE
#    ROW EXCLUSIVE, lock_timeout 5 s): canales activos con el mismo
#    phone_number_id o proveedores desconocidos ⇒ aborta sin modificar nada.
#    Es la misma consulta que `manage.py ycloud_connection --preflight`
#    (`apps.leads.ycloud_preflight`), ejecutable antes de aplicar.
# 2. Esquema: provider 'ycloud'; número visible E.164; unicidad de
#    phone_number_id activo SIN proveedor (reemplaza la de (provider, pnid));
#    unicidad funcional del número visible activo (54/549 unificados); forma
#    obligatoria de un canal YCloud; YCloudConnection, YCloudConnectionEvent y
#    AgentCapabilityAttestation.
# 3. Triggers (compatibles con 0022, que NO se modifica; reutilizan sus
#    funciones de lock y de nivel de aislamiento):
#    - leads_agentchannel_ycloud_guard (BEFORE UPDATE): provider inmutable en
#      todo canal; en canales YCloud, comercio/instancia/número/WABA/número
#      visible inmutables y prohibida la reactivación.
#    - leads_ycloudconnection_guard (BEFORE INSERT/UPDATE): la conexión
#      coincide con su canal YCloud (comercio, instancia); identidad
#      inmutable; `revoked` terminal; rotar secretos exige generación nueva;
#      aprobación solo de la generación actual y con la conexión activa.
#    - Diferidos (al confirmar, bajo los locks de WABA/número de 0022):
#      exclusión mutua de proveedores (WABA dedicada), canal YCloud activo con
#      conexión vigente, conexión revocada con canal inactivo, y Embedded
#      Signup en curso contra conexiones YCloud.
# 4. Reversión: SOLO sin datos YCloud. Revertir borra tablas y columnas; si
#    existe cualquier conexión, evento, atestación, canal 'ycloud' o número
#    visible cargado, la reversión ABORTA (sería destructiva). Ver
#    YCLOUD_YC1_MIRUBRO_BACKEND.md §Migraciones (procedimiento de rollback).

import django.core.validators
import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models

# Preflight CONGELADO (copia fija de apps.leads.ycloud_preflight.VALIDATE_SQL al
# crear esta migración): un cambio futuro del módulo no altera esta migración.
VALIDATE_SQL = r"""
DO $$
DECLARE n integer;
BEGIN
  SELECT count(*) INTO n FROM (
SELECT a.id::text, b.id::text
FROM leads_agentchannel a JOIN leads_agentchannel b
  ON a.id < b.id AND a.phone_number_id = b.phone_number_id
WHERE a.is_active AND b.is_active

) d;
  IF n > 0 THEN
    RAISE EXCEPTION 'ycloud_preflight: % pares de canales activos con el mismo phone_number_id '
                    '(manage.py ycloud_connection --preflight). No se modificó ningún dato.', n;
  END IF;
  SELECT count(*) INTO n FROM (
SELECT id::text FROM leads_agentchannel WHERE provider NOT IN ('whatsapp_cloud', 'ycloud') 
) u;
  IF n > 0 THEN
    RAISE EXCEPTION 'ycloud_preflight: % canales con proveedor desconocido. No se modificó ningún dato.', n;
  END IF;
END $$;
"""

LOCK = """
SET LOCAL lock_timeout = '5s';
LOCK TABLE leads_agentchannel, leads_whatsappembeddedsignup IN SHARE ROW EXCLUSIVE MODE;
"""

RESERVING = "('exchanged', 'registering', 'registered', 'linked')"

FUNCTIONS = f"""
CREATE OR REPLACE FUNCTION leads_ycloud_raise(p_reason text, p_detail text, p_code text)
RETURNS void LANGUAGE plpgsql VOLATILE AS $$
BEGIN
  RAISE EXCEPTION 'ycloud_integrity_violation: %', p_reason
    USING ERRCODE = p_code, CONSTRAINT = 'leads_ycloud_integrity', DETAIL = p_detail;
END $$;

CREATE OR REPLACE FUNCTION leads_agentchannel_ycloud_guard()
RETURNS trigger LANGUAGE plpgsql VOLATILE AS $$
BEGIN
  IF NEW.provider IS DISTINCT FROM OLD.provider THEN
    PERFORM leads_ycloud_raise('agent_channel_provider_immutable', format('channel=%s', OLD.id), '23514');
  END IF;
  IF OLD.provider = 'ycloud' THEN
    IF NEW.business_id <> OLD.business_id OR NEW.agent_instance_id <> OLD.agent_instance_id
       OR NEW.phone_number_id <> OLD.phone_number_id OR NEW.waba_id <> OLD.waba_id
       OR NEW.display_phone_e164 IS DISTINCT FROM OLD.display_phone_e164 THEN
      PERFORM leads_ycloud_raise('ycloud_channel_identity_immutable', format('channel=%s', OLD.id), '23514');
    END IF;
    IF NOT OLD.is_active AND NEW.is_active THEN
      PERFORM leads_ycloud_raise('ycloud_channel_reactivation_forbidden', format('channel=%s', OLD.id), '23514');
    END IF;
  END IF;
  RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION leads_ycloudconnection_guard()
RETURNS trigger LANGUAGE plpgsql VOLATILE AS $$
DECLARE c leads_agentchannel%ROWTYPE;
BEGIN
  IF TG_OP = 'INSERT' THEN
    SELECT * INTO c FROM leads_agentchannel WHERE id = NEW.channel_id;
    IF NOT FOUND OR c.provider <> 'ycloud' OR c.business_id <> NEW.business_id
       OR c.agent_instance_id <> NEW.agent_instance_id THEN
      PERFORM leads_ycloud_raise('ycloud_connection_channel_mismatch', format('connection=%s', NEW.id), '23514');
    END IF;
    IF NEW.status <> 'active' OR NEW.credential_generation <> 1 THEN
      PERFORM leads_ycloud_raise('ycloud_connection_initial_state', format('connection=%s', NEW.id), '23514');
    END IF;
  ELSE
    IF NEW.channel_id <> OLD.channel_id OR NEW.business_id <> OLD.business_id
       OR NEW.agent_instance_id <> OLD.agent_instance_id OR NEW.endpoint_ref <> OLD.endpoint_ref
       OR NEW.created_at <> OLD.created_at OR NEW.history_import <> OLD.history_import
       OR NEW.data_processing_authorization_ref <> OLD.data_processing_authorization_ref
       OR NEW.data_processing_reviewed_at <> OLD.data_processing_reviewed_at THEN
      PERFORM leads_ycloud_raise('ycloud_connection_identity_immutable', format('connection=%s', OLD.id), '23514');
    END IF;
    IF OLD.status = 'revoked' AND (
         NEW.status <> 'revoked' OR NEW.encrypted_api_key <> OLD.encrypted_api_key
         OR NEW.encrypted_webhook_secret <> OLD.encrypted_webhook_secret
         OR NEW.credential_generation <> OLD.credential_generation
         OR NEW.webhook_endpoint_id <> OLD.webhook_endpoint_id) THEN
      PERFORM leads_ycloud_raise('ycloud_connection_revoked_terminal', format('connection=%s', OLD.id), '23514');
    END IF;
    IF NEW.credential_generation < OLD.credential_generation THEN
      PERFORM leads_ycloud_raise('ycloud_generation_decrease', format('connection=%s', OLD.id), '23514');
    END IF;
    IF (NEW.encrypted_api_key <> OLD.encrypted_api_key OR NEW.encrypted_webhook_secret <> OLD.encrypted_webhook_secret
        OR NEW.webhook_endpoint_id <> OLD.webhook_endpoint_id)
       AND NEW.credential_generation <= OLD.credential_generation THEN
      PERFORM leads_ycloud_raise('ycloud_rotation_requires_new_generation', format('connection=%s', OLD.id), '23514');
    END IF;
  END IF;
  IF NEW.autoreply_approved_generation IS NOT NULL AND (
       NEW.autoreply_approved_generation <> NEW.credential_generation OR NEW.status <> 'active') THEN
    PERFORM leads_ycloud_raise('ycloud_approval_not_current', format('connection=%s', NEW.id), '23514');
  END IF;
  RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION leads_agentchannel_ycloud_exclusivity()
RETURNS trigger LANGUAGE plpgsql VOLATILE AS $$
DECLARE r leads_agentchannel%ROWTYPE;
BEGIN
  SELECT * INTO r FROM leads_agentchannel WHERE id = NEW.id;
  IF NOT FOUND OR NOT r.is_active THEN
    RETURN NULL;
  END IF;
  PERFORM leads_waba_isolation_require_level();
  PERFORM leads_waba_isolation_lock(r.waba_id, r.phone_number_id);
  IF r.provider = 'ycloud' THEN
    IF NOT EXISTS (SELECT 1 FROM leads_ycloudconnection y WHERE y.channel_id = r.id AND y.status <> 'revoked') THEN
      PERFORM leads_ycloud_raise('ycloud_channel_without_connection', format('channel=%s', r.id), '23P01');
    END IF;
    IF EXISTS (
      SELECT 1 FROM leads_agentchannel c
      WHERE c.is_active AND c.id <> r.id AND (c.waba_id = r.waba_id OR c.phone_number_id = r.phone_number_id)
    ) THEN
      PERFORM leads_ycloud_raise('ycloud_waba_in_use', format('channel=%s', r.id), '23P01');
    END IF;
    IF EXISTS (
      SELECT 1 FROM leads_whatsappembeddedsignup s
      WHERE s.status IN {RESERVING}
        AND ((s.verified_waba_id <> '' AND s.verified_waba_id = r.waba_id)
             OR (s.verified_phone_number_id <> '' AND s.verified_phone_number_id = r.phone_number_id))
    ) THEN
      PERFORM leads_ycloud_raise('ycloud_signup_in_progress', format('channel=%s', r.id), '23P01');
    END IF;
  ELSIF EXISTS (
    SELECT 1 FROM leads_agentchannel c
    WHERE c.is_active AND c.provider = 'ycloud' AND c.id <> r.id
      AND ((r.waba_id <> '' AND c.waba_id = r.waba_id) OR c.phone_number_id = r.phone_number_id)
  ) THEN
    PERFORM leads_ycloud_raise('ycloud_connection_active', format('channel=%s', r.id), '23P01');
  END IF;
  RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION leads_ycloudconnection_coherence()
RETURNS trigger LANGUAGE plpgsql VOLATILE AS $$
DECLARE y leads_ycloudconnection%ROWTYPE;
BEGIN
  SELECT * INTO y FROM leads_ycloudconnection WHERE id = NEW.id;
  IF FOUND AND y.status = 'revoked'
     AND EXISTS (SELECT 1 FROM leads_agentchannel c WHERE c.id = y.channel_id AND c.is_active) THEN
    PERFORM leads_ycloud_raise('ycloud_revoked_connection_channel_active', format('connection=%s', y.id), '23P01');
  END IF;
  RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION leads_whatsappembeddedsignup_ycloud_exclusivity()
RETURNS trigger LANGUAGE plpgsql VOLATILE AS $$
DECLARE s leads_whatsappembeddedsignup%ROWTYPE;
BEGIN
  SELECT * INTO s FROM leads_whatsappembeddedsignup WHERE id = NEW.id;
  IF NOT FOUND OR s.status NOT IN {RESERVING}
     OR (NULLIF(s.verified_waba_id, '') IS NULL AND NULLIF(s.verified_phone_number_id, '') IS NULL) THEN
    RETURN NULL;
  END IF;
  PERFORM leads_waba_isolation_require_level();
  PERFORM leads_waba_isolation_lock(s.verified_waba_id, s.verified_phone_number_id);
  IF EXISTS (
    SELECT 1 FROM leads_agentchannel c
    WHERE c.is_active AND c.provider = 'ycloud'
      AND ((s.verified_waba_id <> '' AND c.waba_id = s.verified_waba_id)
           OR (s.verified_phone_number_id <> '' AND c.phone_number_id = s.verified_phone_number_id))
  ) THEN
    PERFORM leads_ycloud_raise('ycloud_connection_active', format('signup=%s', s.id), '23P01');
  END IF;
  RETURN NULL;
END $$;
"""

TRIGGERS = """
CREATE TRIGGER leads_agentchannel_ycloud_guard
  BEFORE UPDATE ON leads_agentchannel
  FOR EACH ROW EXECUTE FUNCTION leads_agentchannel_ycloud_guard();

CREATE TRIGGER leads_ycloudconnection_guard
  BEFORE INSERT OR UPDATE ON leads_ycloudconnection
  FOR EACH ROW EXECUTE FUNCTION leads_ycloudconnection_guard();

CREATE CONSTRAINT TRIGGER leads_agentchannel_ycloud_exclusivity
  AFTER INSERT OR UPDATE OF is_active, provider, business_id, waba_id, phone_number_id
  ON leads_agentchannel DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW EXECUTE FUNCTION leads_agentchannel_ycloud_exclusivity();

CREATE CONSTRAINT TRIGGER leads_ycloudconnection_coherence
  AFTER INSERT OR UPDATE OF status ON leads_ycloudconnection DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW EXECUTE FUNCTION leads_ycloudconnection_coherence();

CREATE CONSTRAINT TRIGGER leads_whatsappembeddedsignup_ycloud_exclusivity
  AFTER INSERT OR UPDATE OF status, verified_waba_id, verified_phone_number_id
  ON leads_whatsappembeddedsignup DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW EXECUTE FUNCTION leads_whatsappembeddedsignup_ycloud_exclusivity();
"""

DROP_TRIGGERS = """
DROP TRIGGER IF EXISTS leads_whatsappembeddedsignup_ycloud_exclusivity ON leads_whatsappembeddedsignup;
DROP TRIGGER IF EXISTS leads_ycloudconnection_coherence ON leads_ycloudconnection;
DROP TRIGGER IF EXISTS leads_agentchannel_ycloud_exclusivity ON leads_agentchannel;
DROP TRIGGER IF EXISTS leads_ycloudconnection_guard ON leads_ycloudconnection;
DROP TRIGGER IF EXISTS leads_agentchannel_ycloud_guard ON leads_agentchannel;
"""

DROP_FUNCTIONS = """
DROP FUNCTION IF EXISTS leads_whatsappembeddedsignup_ycloud_exclusivity();
DROP FUNCTION IF EXISTS leads_ycloudconnection_coherence();
DROP FUNCTION IF EXISTS leads_agentchannel_ycloud_exclusivity();
DROP FUNCTION IF EXISTS leads_ycloudconnection_guard();
DROP FUNCTION IF EXISTS leads_agentchannel_ycloud_guard();
DROP FUNCTION IF EXISTS leads_ycloud_raise(text, text, text);
"""

ROLLBACK_BLOCKERS_SQL = """
SELECT (SELECT count(*) FROM leads_ycloudconnection),
       (SELECT count(*) FROM leads_ycloudconnectionevent),
       (SELECT count(*) FROM leads_agentcapabilityattestation),
       (SELECT count(*) FROM leads_agentchannel WHERE provider = 'ycloud'),
       (SELECT count(*) FROM leads_agentchannel WHERE display_phone_e164 IS NOT NULL)
"""


def forbid_destructive_rollback(apps, schema_editor):
    """Reversión: aborta si revertir eliminaría datos YCloud (o números visibles)."""
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(ROLLBACK_BLOCKERS_SQL)
        counts = cursor.fetchone()
    if any(counts):
        labels = ('connections', 'events', 'attestations', 'ycloud_channels', 'display_phones')
        raise RuntimeError(
            'leads.0024: la reversión eliminaría datos YCloud ('
            + ', '.join(f'{label}={count}' for label, count in zip(labels, counts))
            + '). No se modificó nada. Ver el procedimiento de rollback en YCLOUD_YC1_MIRUBRO_BACKEND.md.'
        )


class Migration(migrations.Migration):
    # Una sola transacción: preflight, esquema y triggers juntos (o nada).
    atomic = True

    dependencies = [
        ('business', '0029_reception_service_choices'),
        ('leads', '0023_pr4_2_privacy_requests'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunSQL(sql=LOCK, reverse_sql=migrations.RunSQL.noop),
        migrations.RunSQL(sql=VALIDATE_SQL, reverse_sql=migrations.RunSQL.noop),
        migrations.CreateModel(
            name='AgentCapabilityAttestation',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('capability', models.CharField(choices=[('ycloud_echo_handling', 'Manejo de echoes de coexistencia (YCloud)')], max_length=32)),
                ('contract_version', models.PositiveSmallIntegerField()),
                ('build_ref', models.CharField(max_length=120)),
                ('attested_at', models.DateTimeField()),
                ('revoked_at', models.DateTimeField(blank=True, null=True)),
            ],
            options={
                'ordering': ['-attested_at'],
            },
        ),
        migrations.CreateModel(
            name='YCloudConnection',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('endpoint_ref', models.CharField(editable=False, max_length=64, unique=True)),
                ('webhook_endpoint_id', models.CharField(max_length=64)),
                ('encrypted_api_key', models.TextField(editable=False)),
                ('encrypted_webhook_secret', models.TextField(editable=False)),
                ('credential_generation', models.PositiveIntegerField(default=1, editable=False)),
                ('status', models.CharField(choices=[('active', 'Activa'), ('restricted', 'Restringida'), ('revoked', 'Revocada')], default='active', max_length=16)),
                ('restriction_scope', models.CharField(blank=True, choices=[('', 'Sin restricción'), ('waba', 'WABA'), ('phone', 'Número')], default='', max_length=8)),
                ('restriction_code', models.CharField(blank=True, default='', max_length=48)),
                ('restricted_at', models.DateTimeField(blank=True, null=True)),
                ('restriction_cleared_at', models.DateTimeField(blank=True, null=True)),
                ('revoked_at', models.DateTimeField(blank=True, null=True)),
                ('revoked_code', models.CharField(blank=True, default='', max_length=48)),
                ('autoreply_approved_at', models.DateTimeField(blank=True, null=True)),
                ('autoreply_approved_generation', models.PositiveIntegerField(blank=True, null=True)),
                ('data_processing_authorization_ref', models.CharField(max_length=120)),
                ('data_processing_reviewed_at', models.DateTimeField()),
                ('history_import', models.CharField(default='disabled', editable=False, max_length=16)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'ordering': ['-created_at'],
            },
        ),
        migrations.CreateModel(
            name='YCloudConnectionEvent',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('provider_event_id', models.CharField(max_length=128)),
                ('kind', models.CharField(choices=[('waba_restricted', 'Restricción de la WABA'), ('waba_disabled', 'WABA deshabilitada'), ('waba_violation', 'Infracción de políticas en la WABA'), ('waba_reinstated', 'WABA rehabilitada'), ('waba_review_pending', 'Revisión pendiente'), ('waba_review_approved', 'Revisión aprobada'), ('waba_review_rejected', 'Revisión rechazada'), ('waba_deleted', 'WABA eliminada o desconectada'), ('access_removed', 'Acceso de la cuenta retirado'), ('phone_restricted', 'Restricción del número'), ('phone_deleted', 'Número eliminado'), ('phone_quality_changed', 'Cambio de calidad del número'), ('unknown', 'Evento desconocido')], max_length=32)),
                ('detail_code', models.CharField(blank=True, default='', max_length=64)),
                ('waba_id', models.CharField(max_length=32)),
                ('phone_number_id', models.CharField(blank=True, default='', max_length=32)),
                ('occurred_at', models.DateTimeField()),
                ('received_at', models.DateTimeField(auto_now_add=True)),
                ('outcome', models.CharField(choices=[('applied', 'Aplicado'), ('recorded', 'Registrado sin efecto'), ('stale', 'Atrasado o de una conexión anterior'), ('mismatch', 'No corresponde a esta conexión')], max_length=16)),
                ('effect', models.CharField(blank=True, default='', max_length=48)),
            ],
            options={
                'ordering': ['-received_at'],
            },
        ),
        migrations.RemoveConstraint(
            model_name='agentchannel',
            name='agent_channel_active_phone_number_unique',
        ),
        migrations.RemoveConstraint(
            model_name='agentchannel',
            name='agent_channel_provider_valid',
        ),
        migrations.AddField(
            model_name='agentchannel',
            name='display_phone_e164',
            field=models.CharField(blank=True, max_length=16, null=True, validators=[django.core.validators.RegexValidator('^\\+[1-9][0-9]{1,14}$', 'Número visible inválido: E.164 (+5493764123456).')]),
        ),
        migrations.AlterField(
            model_name='agentchannel',
            name='provider',
            field=models.CharField(choices=[('whatsapp_cloud', 'WhatsApp Cloud API'), ('ycloud', 'YCloud (coexistencia)')], default='whatsapp_cloud', max_length=32),
        ),
        migrations.AddConstraint(
            model_name='agentchannel',
            constraint=models.UniqueConstraint(condition=models.Q(('is_active', True)), fields=('phone_number_id',), name='agent_channel_active_pnid_any_provider_unique'),
        ),
        migrations.AddConstraint(
            model_name='agentchannel',
            constraint=models.UniqueConstraint(models.Func(models.F('display_phone_e164'), models.Value('^\\+549([0-9]{10})$'), models.Value('+54\\1'), function='regexp_replace', output_field=models.CharField()), condition=models.Q(('is_active', True), ('display_phone_e164__isnull', False)), name='agent_channel_active_display_phone_unique'),
        ),
        migrations.AddConstraint(
            model_name='agentchannel',
            constraint=models.CheckConstraint(check=models.Q(('provider__in', ['whatsapp_cloud', 'ycloud'])), name='agent_channel_provider_valid'),
        ),
        migrations.AddConstraint(
            model_name='agentchannel',
            constraint=models.CheckConstraint(check=models.Q(('display_phone_e164__isnull', True), ('display_phone_e164__regex', '^\\+[1-9][0-9]{1,14}$'), _connector='OR'), name='agent_channel_display_phone_format'),
        ),
        migrations.AddConstraint(
            model_name='agentchannel',
            constraint=models.CheckConstraint(check=models.Q(models.Q(('provider', 'ycloud'), _negated=True), models.Q(('display_phone_e164__isnull', False), models.Q(('waba_id', ''), _negated=True), ('whatsapp_authorization__isnull', True), ('meta_verification__isnull', True)), _connector='OR'), name='agent_channel_ycloud_shape'),
        ),
        migrations.AddField(
            model_name='agentcapabilityattestation',
            name='agent_instance',
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='capability_attestations', to='leads.agentinstance'),
        ),
        migrations.AddField(
            model_name='agentcapabilityattestation',
            name='attested_by',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='agentcapabilityattestation',
            name='credential',
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='capability_attestations', to='leads.agentcredential'),
        ),
        migrations.AddField(
            model_name='agentcapabilityattestation',
            name='revoked_by',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='ycloudconnection',
            name='agent_instance',
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='ycloud_connections', to='leads.agentinstance'),
        ),
        migrations.AddField(
            model_name='ycloudconnection',
            name='autoreply_approved_by',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='ycloudconnection',
            name='business',
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='ycloud_connections', to='business.business'),
        ),
        migrations.AddField(
            model_name='ycloudconnection',
            name='channel',
            field=models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name='ycloud_connection', to='leads.agentchannel'),
        ),
        migrations.AddField(
            model_name='ycloudconnection',
            name='created_by',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='ycloudconnection',
            name='data_processing_reviewed_by',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='ycloudconnection',
            name='revoked_by',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='ycloudconnectionevent',
            name='connection',
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='events', to='leads.ycloudconnection'),
        ),
        migrations.AddConstraint(
            model_name='agentcapabilityattestation',
            constraint=models.CheckConstraint(check=models.Q(('capability__in', ['ycloud_echo_handling'])), name='agent_capability_valid'),
        ),
        migrations.AddConstraint(
            model_name='agentcapabilityattestation',
            constraint=models.CheckConstraint(check=models.Q(('contract_version__gt', 0)), name='agent_capability_contract_positive'),
        ),
        migrations.AddConstraint(
            model_name='agentcapabilityattestation',
            constraint=models.CheckConstraint(check=models.Q(('build_ref__regex', '^[A-Za-z0-9][A-Za-z0-9._:@/+-]{6,119}$')), name='agent_capability_build_ref_format'),
        ),
        migrations.AddConstraint(
            model_name='agentcapabilityattestation',
            constraint=models.UniqueConstraint(condition=models.Q(('revoked_at__isnull', True)), fields=('credential', 'capability'), name='agent_capability_one_active_per_credential'),
        ),
        migrations.AddConstraint(
            model_name='ycloudconnection',
            constraint=models.CheckConstraint(check=models.Q(('status__in', ['active', 'restricted', 'revoked'])), name='ycloud_conn_status_valid'),
        ),
        migrations.AddConstraint(
            model_name='ycloudconnection',
            constraint=models.CheckConstraint(check=models.Q(('endpoint_ref__regex', '^[0-9a-f]{64}$')), name='ycloud_conn_endpoint_ref_format'),
        ),
        migrations.AddConstraint(
            model_name='ycloudconnection',
            constraint=models.CheckConstraint(check=models.Q(('webhook_endpoint_id__regex', '^[A-Za-z0-9_-]{1,64}$')), name='ycloud_conn_endpoint_id_format'),
        ),
        migrations.AddConstraint(
            model_name='ycloudconnection',
            constraint=models.CheckConstraint(check=models.Q(('encrypted_api_key__startswith', 'gAAAAA')), name='ycloud_conn_api_key_encrypted'),
        ),
        migrations.AddConstraint(
            model_name='ycloudconnection',
            constraint=models.CheckConstraint(check=models.Q(('encrypted_webhook_secret__startswith', 'gAAAAA')), name='ycloud_conn_secret_encrypted'),
        ),
        migrations.AddConstraint(
            model_name='ycloudconnection',
            constraint=models.CheckConstraint(check=models.Q(('credential_generation__gt', 0)), name='ycloud_conn_generation_positive'),
        ),
        migrations.AddConstraint(
            model_name='ycloudconnection',
            constraint=models.CheckConstraint(check=models.Q(('history_import', 'disabled')), name='ycloud_conn_history_import_disabled'),
        ),
        migrations.AddConstraint(
            model_name='ycloudconnection',
            constraint=models.CheckConstraint(check=models.Q(('data_processing_authorization_ref__regex', '^[A-Za-z0-9][A-Za-z0-9 ._:/#-]{2,119}$')), name='ycloud_conn_data_authorization_ref'),
        ),
        migrations.AddConstraint(
            model_name='ycloudconnection',
            constraint=models.CheckConstraint(check=models.Q(models.Q(('status', 'revoked'), ('revoked_at__isnull', False), models.Q(('revoked_code', ''), _negated=True)), models.Q(models.Q(('status', 'revoked'), _negated=True), ('revoked_at__isnull', True), ('revoked_code', '')), _connector='OR'), name='ycloud_conn_revoked_coherent'),
        ),
        migrations.AddConstraint(
            model_name='ycloudconnection',
            constraint=models.CheckConstraint(check=models.Q(models.Q(('status', 'restricted'), models.Q(('restriction_scope', ''), _negated=True), models.Q(('restriction_code', ''), _negated=True), ('restricted_at__isnull', False)), models.Q(models.Q(('status', 'restricted'), _negated=True), ('restriction_scope', ''), ('restriction_code', ''), ('restricted_at__isnull', True)), _connector='OR'), name='ycloud_conn_restricted_coherent'),
        ),
        migrations.AddConstraint(
            model_name='ycloudconnection',
            constraint=models.CheckConstraint(check=models.Q(('restriction_scope__in', ['', 'waba', 'phone'])), name='ycloud_conn_restriction_scope_valid'),
        ),
        migrations.AddConstraint(
            model_name='ycloudconnection',
            constraint=models.CheckConstraint(check=models.Q(models.Q(('autoreply_approved_at__isnull', True), ('autoreply_approved_generation__isnull', True)), models.Q(('autoreply_approved_at__isnull', False), ('autoreply_approved_generation__isnull', False), ('autoreply_approved_generation__lte', models.F('credential_generation'))), _connector='OR'), name='ycloud_conn_approval_coherent'),
        ),
        migrations.AddConstraint(
            model_name='ycloudconnection',
            constraint=models.UniqueConstraint(condition=models.Q(('status', 'revoked'), _negated=True), fields=('business',), name='ycloud_conn_one_open_per_business'),
        ),
        migrations.AddConstraint(
            model_name='ycloudconnection',
            constraint=models.UniqueConstraint(condition=models.Q(('status', 'revoked'), _negated=True), fields=('webhook_endpoint_id',), name='ycloud_conn_one_open_per_endpoint'),
        ),
        migrations.AddConstraint(
            model_name='ycloudconnectionevent',
            constraint=models.UniqueConstraint(fields=('connection', 'provider_event_id'), name='ycloud_event_once_per_connection'),
        ),
        migrations.AddConstraint(
            model_name='ycloudconnectionevent',
            constraint=models.CheckConstraint(check=models.Q(('outcome__in', ['applied', 'recorded', 'stale', 'mismatch'])), name='ycloud_event_outcome_valid'),
        ),
        migrations.AddConstraint(
            model_name='ycloudconnectionevent',
            constraint=models.CheckConstraint(check=models.Q(('kind__in', ['waba_restricted', 'waba_disabled', 'waba_violation', 'waba_reinstated', 'waba_review_pending', 'waba_review_approved', 'waba_review_rejected', 'waba_deleted', 'access_removed', 'phone_restricted', 'phone_deleted', 'phone_quality_changed', 'unknown'])), name='ycloud_event_kind_valid'),
        ),
        migrations.RunSQL(sql=FUNCTIONS, reverse_sql=DROP_FUNCTIONS),
        migrations.RunSQL(sql=TRIGGERS, reverse_sql=DROP_TRIGGERS),
        # Última operación: en la reversión corre PRIMERO y aborta si hay datos.
        migrations.RunPython(migrations.RunPython.noop, reverse_code=forbid_destructive_rollback),
    ]
