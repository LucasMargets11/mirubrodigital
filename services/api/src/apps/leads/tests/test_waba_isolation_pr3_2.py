"""PROD-14 PR 3.2 — aislamiento por WABA y número en PostgreSQL (migración 0022).

TransactionTestCase: los triggers son DEFERRABLE INITIALLY DEFERRED y solo se
evalúan al confirmar (un TestCase nunca confirma). Cada escenario confirma de
verdad contra PostgreSQL. Las pruebas de concurrencia usan dos conexiones
reales (hilos) y comprueban que dos transacciones incompatibles no pueden
confirmar ambas.
"""
from __future__ import annotations

import datetime as dt
import threading
import uuid
from io import StringIO

from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.utils import DatabaseError
from django.test import TransactionTestCase
from django.utils import timezone

from apps.accounts.models import AccessAuditLog
from apps.leads.models import AgentChannel, WhatsAppEmbeddedSignup, waba_isolation_violations
from apps.leads.services.waba_isolation_check import AUDIT_ACTION, run_waba_isolation_check

from .factories import make_business, make_instance

ES = {'source': 'embedded_signup'}
W1, W2, W3, PLATFORM = '1000000001', '1000000002', '1000000003', '1999999999'


def _has_display_phone_column() -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM information_schema.columns WHERE table_name = 'leads_agentchannel' "
                       "AND column_name = 'display_phone_e164'")
        return cursor.fetchone() is not None


def _sfx():
    return uuid.uuid4().hex[:8]


class _Base(TransactionTestCase):
    available_apps = list(__import__('django.conf', fromlist=['settings']).settings.INSTALLED_APPS)

    def setUp(self):
        self.a = make_business(f'iso-a-{_sfx()}')
        self.b = make_business(f'iso-b-{_sfx()}')
        self.c = make_business(f'iso-c-{_sfx()}')
        self.instance = make_instance(f'iso-{_sfx()}')

    # Altas sin pasar por AgentChannel.save() (que ya valida en Python): así se
    # prueba la red de la base, la que cubre update/bulk/SQL directo.
    def channel(self, business, phone, waba='', *, es=False, active=True):
        obj = AgentChannel(
            agent_instance=self.instance, business=business, phone_number_id=phone, waba_id=waba,
            meta_verification=ES if es else None, is_active=active,
            deactivated_at=None if active else timezone.now(),
        )
        if _has_display_phone_column():
            [created] = AgentChannel.objects.bulk_create([obj])
            return created
        # YC-1: con el esquema revertido a 0021 la columna de 0024 no existe;
        # el mismo INSERT sin ella (sigue sin pasar por save()).
        AgentChannel.objects._insert([obj], fields=[
            f for f in AgentChannel._meta.local_concrete_fields if f.column != 'display_phone_e164'
        ])
        return obj

    def signup(self, business, *, status='registered', waba=W1, phone='', channel=None):
        return WhatsAppEmbeddedSignup.objects.create(
            business=business, attempt_token_digest=uuid.uuid4().hex * 2, status=status,
            verified_waba_id=waba, verified_phone_number_id=phone, channel=channel,
            expires_at=timezone.now() + dt.timedelta(hours=1),
        )

    def assertViolation(self, fn):
        with self.assertRaises(IntegrityError) as ctx:
            with transaction.atomic():
                fn()
        self.assertIn('waba_isolation_violation', str(ctx.exception))

    def committed(self, fn):
        with transaction.atomic():
            return fn()


class WritePathTests(_Base):
    def setUp(self):
        super().setUp()
        self.es_a = self.committed(lambda: self.channel(self.a, '5550001', W1, es=True))

    def test_orm_create_still_validates_in_python_first(self):
        from django.core.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            AgentChannel.objects.create(agent_instance=self.instance, business=self.b, phone_number_id='5550002',
                                        waba_id=W1)

    def test_bulk_create(self):
        self.assertViolation(lambda: self.channel(self.b, '5550002', W1))
        self.assertFalse(AgentChannel.objects.filter(business=self.b).exists())

    def test_update(self):
        other = self.committed(lambda: self.channel(self.b, '5550002', W2))
        self.assertViolation(lambda: AgentChannel.objects.filter(pk=other.pk).update(waba_id=W1))
        other.refresh_from_db()
        self.assertEqual(other.waba_id, W2)

    def test_bulk_update(self):
        other = self.committed(lambda: self.channel(self.b, '5550002', W2))
        other.waba_id = W1
        self.assertViolation(lambda: AgentChannel.objects.bulk_update([other], ['waba_id']))

    def test_direct_sql(self):
        other = self.committed(lambda: self.channel(self.b, '5550002', W2))

        def raw():
            with connection.cursor() as cursor:
                cursor.execute('UPDATE leads_agentchannel SET waba_id = %s WHERE id = %s', [W1, other.pk])
        self.assertViolation(raw)

    def test_reactivating_an_old_channel_on_a_taken_waba(self):
        old = self.committed(lambda: self.channel(self.b, '5550002', W1, active=False))
        self.assertViolation(lambda: AgentChannel.objects.filter(pk=old.pk).update(is_active=True,
                                                                                 deactivated_at=None))

    def test_deactivating_never_fails(self):
        self.committed(lambda: AgentChannel.objects.filter(pk=self.es_a.pk).update(
            is_active=False, deactivated_at=timezone.now()))

    def test_converting_a_shared_assisted_channel_to_es_is_refused(self):
        shared_a = self.committed(lambda: self.channel(self.a, '5550010', PLATFORM))
        self.committed(lambda: self.channel(self.b, '5550011', PLATFORM))
        self.assertViolation(lambda: AgentChannel.objects.filter(pk=shared_a.pk).update(meta_verification=ES))
        # También cuando lo marca un alta completada que lo apunta.
        self.assertViolation(lambda: self.signup(self.a, status='completed', waba=PLATFORM, channel=shared_a))


class CompatibilityTests(_Base):
    def test_platform_waba_shared_by_assisted_channels(self):
        self.committed(lambda: [self.channel(biz, f'55520{i}', PLATFORM) for i, biz in
                                enumerate((self.a, self.b, self.c))])
        self.assertEqual(AgentChannel.objects.filter(waba_id=PLATFORM, is_active=True).count(), 3)
        # Y por el ORM (vinculación asistida, admin de Django, provision_agent).
        extra = make_business(f'iso-d-{_sfx()}')
        self.committed(lambda: AgentChannel.objects.create(agent_instance=self.instance, business=extra,
                                                           phone_number_id='5552099', waba_id=PLATFORM))

    def test_same_business_may_mix_es_and_assisted_on_its_waba(self):
        self.committed(lambda: (self.channel(self.a, '5553001', W1, es=True), self.channel(self.a, '5553002', W1)))

    def test_provision_agent_still_creates_channels(self):
        call_command('provision_agent', '--external-id', self.instance.external_id, '--business-id', str(self.b.pk),
                     '--phone-number-id', '5553999', stdout=StringIO())
        self.assertTrue(AgentChannel.objects.filter(business=self.b, phone_number_id='5553999').exists())

    def test_historic_completed_signup_on_an_inactive_channel_does_not_block(self):
        old = self.committed(lambda: self.channel(self.a, '5554001', W1, es=True))
        self.committed(lambda: self.signup(self.a, status='completed', waba=W1, phone='5554001', channel=old))
        # Desconexión (canal inactivo) y nueva vinculación legítima de otro comercio.
        self.committed(lambda: AgentChannel.objects.filter(pk=old.pk).update(
            is_active=False, deactivated_at=timezone.now()))
        self.committed(lambda: self.channel(self.b, '5554001', W1, es=True))

    def test_reconnection_of_the_same_business(self):
        old = self.committed(lambda: self.channel(self.a, '5554101', W1, es=True))
        self.committed(lambda: AgentChannel.objects.filter(pk=old.pk).update(
            is_active=False, deactivated_at=timezone.now()))
        self.committed(lambda: self.channel(self.a, '5554101', W1, es=True))

    def test_finished_reservation_no_longer_blocks(self):
        reservation = self.committed(lambda: self.signup(self.a, waba=W1, phone='5554201'))
        self.assertViolation(lambda: self.channel(self.b, '5554202', W1))
        self.committed(lambda: WhatsAppEmbeddedSignup.objects.filter(pk=reservation.pk).update(status='expired'))
        self.committed(lambda: self.channel(self.b, '5554202', W1))


class FinalStateTests(_Base):
    """Se evalúa el estado FINAL de la transacción, no los intermedios."""

    def setUp(self):
        super().setUp()
        self.es_a = self.committed(lambda: self.channel(self.a, '5560001', W1, es=True))

    def test_activation_then_deactivation(self):
        def flip():
            ch = self.channel(self.b, '5560002', W1)
            AgentChannel.objects.filter(pk=ch.pk).update(is_active=False, deactivated_at=timezone.now())
        self.committed(flip)

    def test_several_updates_of_one_row_end_valid(self):
        other = self.committed(lambda: self.channel(self.b, '5560002', W2))

        def moves():
            AgentChannel.objects.filter(pk=other.pk).update(waba_id=W1)   # intermedio inválido
            AgentChannel.objects.filter(pk=other.pk).update(waba_id=W3)   # final válido
        self.committed(moves)

    def test_several_updates_of_one_row_end_invalid(self):
        other = self.committed(lambda: self.channel(self.b, '5560002', W2))

        def moves():
            AgentChannel.objects.filter(pk=other.pk).update(waba_id=W3)
            AgentChannel.objects.filter(pk=other.pk).update(waba_id=W1)
        self.assertViolation(moves)

    def test_valid_transfer_between_businesses_in_one_transaction(self):
        def transfer():
            AgentChannel.objects.filter(pk=self.es_a.pk).update(is_active=False, deactivated_at=timezone.now())
            self.channel(self.b, '5560001', W1, es=True)
        self.committed(transfer)

    def test_row_deleted_before_commit(self):
        def create_and_delete():
            ch = self.channel(self.b, '5560003', W1)
            AgentChannel.objects.filter(pk=ch.pk).delete()
        self.committed(create_and_delete)

    def test_es_mark_removed_before_commit(self):
        shared = self.committed(lambda: self.channel(self.b, '5560010', PLATFORM))

        def mark_and_unmark():
            AgentChannel.objects.filter(pk=shared.pk).update(meta_verification=ES)
            AgentChannel.objects.filter(pk=shared.pk).update(meta_verification=None)
        self.committed(lambda: (self.channel(self.c, '5560011', PLATFORM), mark_and_unmark()))


class ReservationTests(_Base):
    def setUp(self):
        super().setUp()
        self.reservation = self.committed(lambda: self.signup(self.a, waba=W1, phone='5570001'))

    def test_channel_on_the_reserved_waba(self):
        self.assertViolation(lambda: self.channel(self.b, '5570002', W1))

    def test_channel_on_the_reserved_number_with_another_waba(self):
        self.assertViolation(lambda: self.channel(self.b, '5570001', W2))

    def test_channel_on_the_reserved_number_without_waba(self):
        self.assertViolation(lambda: self.channel(self.b, '5570001', ''))

    def test_reservation_over_a_foreign_assisted_channel(self):
        self.committed(lambda: self.channel(self.b, '5570010', W2))
        self.assertViolation(lambda: self.signup(self.a, waba=W2, phone='5570011'))


def _race(test, first, second):
    """Dos transacciones reales en paralelo: ambas escriben, después ambas
    intentan confirmar. Devuelve los resultados ('ok' o la excepción)."""
    barrier = threading.Barrier(2, timeout=20)
    results = {}

    def run(name, fn):
        try:
            with transaction.atomic():
                fn()
                barrier.wait()
            results[name] = 'ok'
        except Exception as exc:  # noqa: BLE001
            results[name] = exc
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
        finally:
            connections.close_all()

    threads = [threading.Thread(target=run, args=('first', first)), threading.Thread(target=run, args=('second', second))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    oks = [k for k, v in results.items() if v == 'ok']
    errors = [v for v in results.values() if v != 'ok']
    test.assertEqual(len(oks), 1, results)
    test.assertIsInstance(errors[0], (IntegrityError, DatabaseError), results)
    return results


def _set_level(level):
    with connection.cursor() as cursor:
        cursor.execute(f'SET TRANSACTION ISOLATION LEVEL {level}')


def _sequenced(test, late, early):
    """Orden determinista con dos conexiones: `late` abre su transacción y
    escribe (snapshot tomado); `early` corre y confirma completa; recién
    entonces `late` intenta confirmar. Devuelve {'early': ..., 'late': ...}."""
    ready, go = threading.Event(), threading.Event()
    results = {}

    def run_late():
        try:
            with transaction.atomic():
                late()
                ready.set()
                go.wait(30)
            results['late'] = 'ok'
        except Exception as exc:  # noqa: BLE001
            results['late'] = exc
        finally:
            ready.set()
            connections.close_all()

    thread = threading.Thread(target=run_late)
    thread.start()
    test.assertTrue(ready.wait(30))
    try:
        with transaction.atomic():
            early()
        results['early'] = 'ok'
    except Exception as exc:  # noqa: BLE001
        results['early'] = exc
    go.set()
    thread.join(30)
    return results


class MixedIsolationTests(_Base):
    """Niveles mixtos: nunca se confirman dos titularidades incompatibles."""

    def _check(self, results, refused):
        ok = [k for k, v in results.items() if v == 'ok']
        test_refused = results[refused]
        self.assertEqual(ok, [k for k in results if k != refused], results)
        self.assertIsInstance(test_refused, DatabaseError, results)
        self.assertEqual(waba_isolation_violations(), [])

    def _serializable(self, fn):
        def run():
            _set_level('SERIALIZABLE')
            fn()
        return run

    def test_read_committed_commits_before_serializable(self):
        # El caso que SSI no cubre: la SERIALIZABLE tomó su snapshot antes del
        # commit de la READ COMMITTED. Se rechaza por nivel (falla cerrada).
        results = _sequenced(
            self,
            late=self._serializable(lambda: self.channel(self.a, '5581001', W1, es=True)),
            early=lambda: self.channel(self.b, '5581002', W1),
        )
        self._check(results, refused='late')

    def test_serializable_commits_before_read_committed(self):
        results = _sequenced(
            self,
            late=lambda: self.channel(self.b, '5581012', W1),
            early=self._serializable(lambda: self.channel(self.a, '5581011', W1, es=True)),
        )
        self._check(results, refused='early')
        # La READ COMMITTED confirmó sola: es válida sin la otra.
        self.assertTrue(AgentChannel.objects.filter(business=self.b, waba_id=W1, is_active=True).exists())

    def test_race_read_committed_against_serializable(self):
        _race(self, lambda: self.channel(self.a, '5581021', W1, es=True),
              self._serializable(lambda: self.channel(self.b, '5581022', W1)))
        self.assertEqual(waba_isolation_violations(), [])


class ChannelSignupRaceTests(_Base):
    """Carreras entre leads_agentchannel y leads_whatsappembeddedsignup. Cada
    transacción es válida sola; juntas formarían dos titularidades
    incompatibles. Exactamente una confirma."""

    def failed_signup(self, business):
        return self.committed(lambda: self.signup(business, status='failed', waba='', phone=''))

    def classify(self, signup, channel):
        return lambda: WhatsAppEmbeddedSignup.objects.filter(pk=signup.pk).update(status='completed',
                                                                                  channel=channel)

    def activate(self, channel):
        return lambda: AgentChannel.objects.filter(pk=channel.pk).update(is_active=True, deactivated_at=None)

    def test_activation_while_a_signup_classifies_the_channel_as_es(self):
        # El trigger del alta bloquea el canal antes de leerlo: si no, leería
        # el canal inactivo (activación sin confirmar) y no lo revisaría.
        self.committed(lambda: self.channel(self.b, '5582001', W1))
        inactive_a = self.committed(lambda: self.channel(self.a, '5582002', W1, active=False))
        signup = self.failed_signup(self.a)
        _race(self, self.activate(inactive_a), self.classify(signup, inactive_a))
        self.assertEqual(waba_isolation_violations(), [])

    def test_es_evidence_set_while_a_foreign_channel_is_created(self):
        assisted_a = self.committed(lambda: self.channel(self.a, '5582011', W1))
        _race(self, lambda: AgentChannel.objects.filter(pk=assisted_a.pk).update(meta_verification=ES),
              lambda: self.channel(self.b, '5582012', W1))
        self.assertEqual(waba_isolation_violations(), [])

    def test_signup_channel_id_moved_while_a_foreign_channel_is_activated(self):
        old_a = self.committed(lambda: self.channel(self.a, '5582021', W2, active=False))
        current_a = self.committed(lambda: self.channel(self.a, '5582022', W1))
        foreign = self.committed(lambda: self.channel(self.b, '5582023', W1, active=False))
        signup = self.committed(lambda: self.signup(self.a, status='completed', waba='', phone='', channel=old_a))
        _race(self, self.activate(foreign),
              lambda: WhatsAppEmbeddedSignup.objects.filter(pk=signup.pk).update(channel=current_a))
        self.assertEqual(waba_isolation_violations(), [])

    def test_waba_changed_while_a_signup_classifies_a_channel(self):
        foreign = self.committed(lambda: self.channel(self.b, '5582031', W2))
        assisted_a = self.committed(lambda: self.channel(self.a, '5582032', W1))
        signup = self.failed_signup(self.a)
        _race(self, lambda: AgentChannel.objects.filter(pk=foreign.pk).update(waba_id=W1),
              self.classify(signup, assisted_a))
        self.assertEqual(waba_isolation_violations(), [])

    def test_number_changed_while_a_reservation_takes_it(self):
        foreign = self.committed(lambda: self.channel(self.b, '5582041', W2))
        _race(self, lambda: AgentChannel.objects.filter(pk=foreign.pk).update(phone_number_id='5582049'),
              lambda: self.signup(self.a, waba=W3, phone='5582049'))
        self.assertEqual(waba_isolation_violations(), [])

    def test_business_changed_while_an_es_channel_is_activated(self):
        moving = self.committed(lambda: self.channel(self.a, '5582051', W1))
        es_a = self.committed(lambda: self.channel(self.a, '5582052', W1, es=True, active=False))
        _race(self, lambda: AgentChannel.objects.filter(pk=moving.pk).update(business=self.b),
              self.activate(es_a))
        self.assertEqual(waba_isolation_violations(), [])


class ConcurrencyTests(_Base):
    def test_two_businesses_activating_es_on_the_same_waba(self):
        _race(self, lambda: self.channel(self.a, '5580001', W1, es=True),
              lambda: self.channel(self.b, '5580002', W1, es=True))
        self.assertEqual(waba_isolation_violations(), [])

    def test_es_channel_and_foreign_assisted_channel_on_the_same_waba(self):
        _race(self, lambda: self.channel(self.a, '5580011', W1, es=True), lambda: self.channel(self.b, '5580012', W1))
        self.assertEqual(waba_isolation_violations(), [])

    def test_same_number_with_different_wabas(self):
        # Reserva de A (W1, número) y canal de B (W2, mismo número): solo el lock
        # por número los serializa (los de WABA son distintos).
        _race(self, lambda: self.signup(self.a, waba=W1, phone='5580021'),
              lambda: self.channel(self.b, '5580021', W2))
        self.assertEqual(waba_isolation_violations(), [])

    def test_same_number_without_waba(self):
        _race(self, lambda: self.signup(self.a, waba=W1, phone='5580031'),
              lambda: self.channel(self.b, '5580031', ''))
        self.assertEqual(waba_isolation_violations(), [])

    def test_direct_sql_against_orm(self):
        def raw():
            with connection.cursor() as cursor:
                cursor.execute(
                    'INSERT INTO leads_agentchannel (id, provider, phone_number_id, agent_instance_id, business_id, '
                    "is_active, created_at, waba_id, meta_verification) VALUES (%s, 'whatsapp_cloud', %s, %s, %s, "
                    "true, now(), %s, %s::jsonb)",
                    [uuid.uuid4(), '5580051', self.instance.pk, self.a.pk, W1, '{"source": "embedded_signup"}'],
                )
        _race(self, raw, lambda: self.channel(self.b, '5580052', W1))
        self.assertEqual(waba_isolation_violations(), [])

    def test_serializable_writer_of_a_titularity_is_refused(self):
        # SERIALIZABLE lee con un snapshot anterior al lock (y SSI no cubre a
        # una escritora READ COMMITTED): las titularidades solo en READ COMMITTED.
        with self.assertRaises(DatabaseError) as ctx:
            with transaction.atomic():
                _set_level('SERIALIZABLE')
                self.channel(self.a, '5580061', W1, es=True)
        self.assertIn('waba_isolation_unsupported_isolation_level', str(ctx.exception))

    def test_serializable_may_still_release_titularities(self):
        es_a = self.committed(lambda: self.channel(self.a, '5580062', W1, es=True))

        def deactivate():
            _set_level('SERIALIZABLE')
            AgentChannel.objects.filter(pk=es_a.pk).update(is_active=False, deactivated_at=timezone.now())
        self.committed(deactivate)

    def test_repeatable_read_is_refused(self):
        with self.assertRaises(DatabaseError) as ctx:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
                self.channel(self.a, '5580071', W1, es=True)
        self.assertIn('waba_isolation_unsupported_isolation_level', str(ctx.exception))


class DetectionTests(_Base):
    def _without_triggers(self, fn):
        with connection.cursor() as cursor:
            cursor.execute('ALTER TABLE leads_agentchannel DISABLE TRIGGER leads_agentchannel_waba_isolation')
        try:
            self.committed(fn)
        finally:
            with connection.cursor() as cursor:
                cursor.execute('ALTER TABLE leads_agentchannel ENABLE TRIGGER leads_agentchannel_waba_isolation')

    def test_preexisting_violation_is_detected_and_nothing_is_modified(self):
        es_a = self.committed(lambda: self.channel(self.a, '5590001', W1, es=True))
        foreign = []
        self._without_triggers(lambda: foreign.append(self.channel(self.b, '5590002', W1)))
        [violation] = waba_isolation_violations()
        self.assertEqual(violation['reason'], 'waba_shared')
        self.assertEqual({violation['channel_id'], violation['other_channel_id']}, {str(es_a.pk), str(foreign[0].pk)})
        self.assertEqual(run_waba_isolation_check(), {'violations': 1})
        audit = AccessAuditLog.objects.get(action=AUDIT_ACTION)
        self.assertEqual(audit.details['local_effect'], 'none')
        # Evidencia sin secretos ni datos personales: solo ids, motivos y conteos.
        self.assertEqual(set(audit.details), {'source', 'violations', 'items', 'truncated', 'local_effect'})
        self.assertEqual(set(audit.details['items'][0]),
                         {'reason', 'channel_id', 'other_channel_id', 'signup_id', 'business_id', 'other_business_id'})
        self.assertEqual(AgentChannel.objects.filter(is_active=True).count(), 2)
        with self.assertRaises(CommandError):
            call_command('check_whatsapp_waba_isolation', stdout=StringIO())

    def test_clean_data_reports_zero(self):
        self.committed(lambda: self.channel(self.a, '5590011', PLATFORM))
        self.assertEqual(run_waba_isolation_check(), {'violations': 0})
        self.assertFalse(AccessAuditLog.objects.filter(action=AUDIT_ACTION).exists())


class MigrationTests(_Base):
    def _triggers(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT tgname FROM pg_trigger WHERE tgname LIKE '%%waba_isolation' ORDER BY tgname")
            return [row[0] for row in cursor.fetchall()]

    def _migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(target or executor.loader.graph.leaf_nodes())

    def _functions(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM pg_proc WHERE proname LIKE 'leads_%%waba_isolation%%' "
                           "OR proname = 'leads_channel_is_es'")
            return cursor.fetchone()[0]

    def _command(self):
        out = StringIO()
        try:
            call_command('check_whatsapp_waba_isolation', stdout=out)
            return 'ok', out.getvalue()
        except CommandError:
            return 'violations', out.getvalue()

    def test_detection_works_with_0022_applied_absent_and_reverted(self):
        # Con 0022 aplicada.
        self.assertEqual(self._command()[0], 'ok')
        try:
            # Sin 0022 (igual que antes de aplicarla: no existen sus funciones).
            self._migrate([('leads', '0021_pr3_1_connection_ref_rejections_deletion_review')])
            self.assertEqual((self._triggers(), self._functions()), ([], 0))
            self.assertEqual(self._command()[0], 'ok')
            self.assertEqual(run_waba_isolation_check(), {'violations': 0})
            self.committed(lambda: self.channel(self.a, '5592001', W1, es=True))
            foreign = self.committed(lambda: self.channel(self.b, '5592002', W1))
            status, output = self._command()
            self.assertEqual(status, 'violations')
            self.assertIn(str(foreign.pk), output)
            self.assertEqual(run_waba_isolation_check(), {'violations': 1})
            self.assertEqual(AgentChannel.objects.filter(is_active=True).count(), 2)  # solo detecta
            AgentChannel.objects.filter(pk=foreign.pk).update(is_active=False, deactivated_at=timezone.now())
        finally:
            self._migrate(None)
        # Reaplicada.
        self.assertEqual(len(self._triggers()), 2)
        self.assertEqual(self._command()[0], 'ok')

    def test_installed_classification_matches_the_single_rule_source(self):
        # Deriva: la función que instaló 0022 usa la expresión de waba_isolation_sql.
        from apps.leads.waba_isolation_sql import channel_is_es

        with connection.cursor() as cursor:
            cursor.execute("SELECT prosrc FROM pg_proc WHERE proname = 'leads_channel_is_es'")
            [source] = [row[0] for row in cursor.fetchall()]
        self.assertIn(channel_is_es('p_channel', 'p_evidence'), source)

    def test_apply_and_reverse(self):
        self.assertEqual(self._triggers(), ['leads_agentchannel_waba_isolation',
                                            'leads_whatsappembeddedsignup_waba_isolation'])
        try:
            self._migrate([('leads', '0021_pr3_1_connection_ref_rejections_deletion_review')])
            self.assertEqual(self._triggers(), [])
            self.assertEqual(self._functions(), 0)
        finally:
            self._migrate(None)
        self.assertEqual(len(self._triggers()), 2)

    def test_preexisting_violations_abort_the_migration_without_touching_data(self):
        try:
            self._migrate([('leads', '0021_pr3_1_connection_ref_rejections_deletion_review')])
            es_a = self.committed(lambda: self.channel(self.a, '5591001', W1, es=True))
            foreign = self.committed(lambda: self.channel(self.b, '5591002', W1))
            with self.assertRaises(DatabaseError) as ctx:
                self._migrate(None)
            self.assertIn('violaciones preexistentes', str(ctx.exception))
            self.assertEqual(self._triggers(), [])
            active = AgentChannel.objects.filter(pk__in=[foreign.pk, es_a.pk]).values_list('is_active', flat=True)
            self.assertEqual(list(active), [True, True])
            # Resuelta a mano, la migración aplica.
            AgentChannel.objects.filter(pk=foreign.pk).update(is_active=False, deactivated_at=timezone.now())
        finally:
            self._migrate(None)
        self.assertEqual(len(self._triggers()), 2)
