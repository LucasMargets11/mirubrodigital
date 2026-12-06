"""
IMP-2 — clientes candidatos del Local de SH: simulación, aplicación, repetición,
conflictos, retenidos, avisos «Datos por revisar» y fallas.

Run with: python manage.py test apps.imports.tests.test_sh_customers_import

Bases SQLite ficticias con la forma de `clientes_candidatos` y
`vinculos_clientes_sh` (mismas columnas y tipos), con los casos extremos del
paquete real: nombres repetidos, perfil con dos fichas unificadas, DNI con
cero inicial, organismos con CUIT compartido, documento pendiente, teléfonos
con varios números o texto y email inválido. Ningún dato real.
"""
import json
import shutil
import sqlite3
import tempfile
import uuid
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase
from rest_framework.test import APITestCase

from apps.appointments.services.customer_link import resolve_customer_for_appointment
from apps.appointments.tests.test_customer_core_access import _login, _turnos_business
from apps.business.models import Business
from apps.customers.models import Customer, CustomerContactPreferences, CustomerNote, CustomerReminder
from apps.imports import sh_customers
from apps.imports.models import ExternalSourceRecord, ImportBatch
from apps.inventory.models import ProductStock, StockMovement
from apps.sales.models import Order, Sale

SCHEMA = [
  """CREATE TABLE clientes_candidatos(
    clave_trabajo TEXT, id_sh INT, codigo_sh INT, nombre TEXT, direccion_propuesta TEXT,
    tipo_documento_propuesto TEXT, estado_documento TEXT, documento_para_revision TEXT,
    grupo_conflicto_documento TEXT, telefono_propuesto TEXT, correo_propuesto TEXT,
    estado_telefono TEXT, estado_correo TEXT)""",
  'CREATE TABLE vinculos_clientes_sh(id_perfil_sh INT, id_ficha_sh INT, codigo_ficha_sh INT)',
]
CAND, PEND, SHARED = 'candidate_not_identity_validated', 'hold_missing_value_or_unmapped_type', 'hold_target_unique_document_constraint'
ABSENT, KEPT = 'optional_absent', 'source_text_preserved'
MAIL_OK, MAIL_BAD = 'source_basic_format_candidate_not_deliverability_validated', 'hold_invalid_basic_format_no_automatic_correction'


def _addr(street='CALLE FICTICIA', number='100', city='CIUDAD FICTICIA', cp='7000'):
  return json.dumps({'Codigo_Postal': cp, 'Domicilio': street, 'Domicilio_Numero': number, 'Localidad': city})


def _p(id_sh, nombre, *, doc=('dni', CAND, None), phone=(None, ABSENT), mail=(None, ABSENT), addr=None, group=None, code=None):
  doc_type, doc_state, doc_value = doc
  return (
    f'k{id_sh}', id_sh, code if code is not None else id_sh + 4, nombre, addr if addr is not None else _addr(),
    doc_type, doc_state, doc_value if doc_value is not None or doc_state != CAND else f'2{id_sh:07d}',
    group, phone[0], mail[0], phone[1], mail[1],
  )


PROFILES = [
  _p(10, 'GOMEZ FICTICIO ANA', doc=('dni', CAND, '0123456'), phone=('2241 555-101', KEPT), addr=_addr(number='')),
  _p(11, 'PEREZ FICTICIO JUAN', phone=('(02241) 42-0011', KEPT), mail=('juan.ficticio@example.invalid', MAIL_OK)),
  # Dos perfiles con el mismo nombre: dos clientes.
  _p(12, 'RODRIGUEZ FICTICIO CARLOS'),
  _p(13, 'RODRIGUEZ FICTICIO CARLOS', doc=('cuit', CAND, '20111111112')),
  # Perfil con dos fichas unificadas.
  _p(20, 'UNIFICADO FICTICIO SA', doc=('cuit', CAND, '30222222223')),
  # Documento pendiente, teléfonos retenidos y email inválido.
  _p(30, 'PENDIENTE FICTICIO', doc=('cuit', PEND, None), phone=('422879 / 15410706', KEPT)),
  _p(31, 'DOS TELEFONOS FICTICIO', phone=('2241-111111 / 2241-222222', 'two_source_fields_preserved_as_text')),
  _p(32, 'POCOS DIGITOS FICTICIO', phone=(None, 'hold_too_few_digits_no_reconstruction'), mail=(None, MAIL_BAD)),
  # Organismos con CUIT compartido: retenidos completos.
  _p(40, 'ORGANISMO FICTICIO A', doc=('cuit', SHARED, None), group='cuit:30999999990'),
  _p(41, 'ORGANISMO FICTICIO B', doc=('cuit', SHARED, None), group='cuit:30999999990'),
]
CARDS = [(p[1], p[1], p[2]) for p in PROFILES] + [(20, 19, 23)]


def make_db(tmp, *, profiles=PROFILES, cards=CARDS, name='local.sqlite', raw_sql=()):
  path = tmp / name
  if path.exists():
    path.unlink()
  conn = sqlite3.connect(path)
  for sql in SCHEMA:
    conn.execute(sql)
  conn.executemany('INSERT INTO clientes_candidatos VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', profiles)
  conn.executemany('INSERT INTO vinculos_clientes_sh VALUES (?,?,?)', cards)
  for sql in raw_sql:
    conn.execute(sql)
  conn.commit()
  conn.close()
  return path


class ShCustomersTestCase(TestCase):

  def setUp(self):
    self.tmp = Path(tempfile.mkdtemp(prefix='imp2-'))
    self.addCleanup(shutil.rmtree, self.tmp, True)
    self.business = Business.objects.create(name=f'Pinturería ficticia IMP2 {uuid.uuid4().hex[:6]}')

  def _db(self, profiles=PROFILES, cards=CARDS, name='local.sqlite', raw_sql=()):
    return make_db(self.tmp, profiles=profiles, cards=cards, name=name, raw_sql=raw_sql)

  def _run(self, path, *, apply, business=None, accept_new_file=False):
    return sh_customers.run(business=business or self.business, path=path, apply=apply, accept_new_file=accept_new_file)

  def _customers(self):
    return Customer.objects.filter(business=self.business)

  def _by_source(self, source_id):
    return ExternalSourceRecord.objects.get(business=self.business, entity='customer', source_id=str(source_id)).customer

  def _state(self):
    return {
      'customers': sorted(self._customers().values_list('id', 'name', 'type', 'tax_condition', 'doc_number', 'phone', 'email', 'updated_at')),
      'records': sorted(ExternalSourceRecord.objects.filter(business=self.business).values_list('entity', 'source_id', 'content_sha256', 'customer_id')),
    }


class DryRunApplyRepeatTests(ShCustomersTestCase):

  def test_dry_run_writes_only_the_batch(self):
    batch = self._run(self._db(), apply=False)
    self.assertEqual(batch.status, ImportBatch.Status.SIMULATED)
    self.assertEqual(batch.counts['create'], 8)
    self.assertEqual(batch.counts['held'], 2)
    self.assertEqual(batch.counts['cards_create'], 9)
    self.assertEqual(batch.counts['cards_held'], 2)
    self.assertEqual(batch.counts['blocking'], 0)
    self.assertFalse(self._customers().exists())
    self.assertFalse(ExternalSourceRecord.objects.exists())

  def test_apply_maps_without_inventing_values_and_traces_profiles_and_cards(self):
    batch = self._run(self._db(), apply=True)
    self.assertEqual(batch.status, ImportBatch.Status.APPLIED, batch.error_message)
    self.assertEqual(self._customers().count(), 8)
    self.assertEqual(ExternalSourceRecord.objects.filter(business=self.business, entity='customer').count(), 8)
    self.assertEqual(ExternalSourceRecord.objects.filter(business=self.business, entity='customer_card').count(), 9)

    # Tipo y condición fiscal: sin informar en todos.
    self.assertEqual(set(self._customers().values_list('type', 'tax_condition')), {('', '')})
    # Documento exacto, con el cero inicial; teléfono y dirección sin espacio sobrante.
    ana = self._by_source(10)
    self.assertEqual((ana.doc_type, ana.doc_number, ana.phone), ('dni', '0123456', '2241 555-101'))
    self.assertEqual((ana.address_line, ana.city, ana.postal_code, ana.province, ana.country), ('CALLE FICTICIA', 'CIUDAD FICTICIA', '7000', '', ''))
    self.assertEqual((ana.tags, ana.note, ana.is_active), ([], '', True))
    self.assertEqual(self._by_source(11).email, 'juan.ficticio@example.invalid')
    # Mismo nombre: dos clientes separados.
    self.assertEqual(self._customers().filter(name='RODRIGUEZ FICTICIO CARLOS').count(), 2)
    # Unificación: un cliente con sus dos fichas.
    unified = self._by_source(20)
    self.assertEqual(
      sorted(ExternalSourceRecord.objects.filter(customer=unified, entity='customer_card').values_list('source_id', flat=True)),
      ['19', '20'],
    )
    # Pendientes: nada inventado, motivo y original en la traza.
    pending = self._by_source(30)
    self.assertEqual((pending.doc_type, pending.doc_number, pending.phone), ('', '', ''))
    review = ExternalSourceRecord.objects.get(customer=pending, entity='customer').raw['review']
    self.assertEqual([(i['field'], i['code']) for i in review], [('document', 'document_pending'), ('phone', 'phone_not_normalizable')])
    self.assertEqual(review[1]['original'], '422879 / 15410706')
    self.assertEqual(self._by_source(31).phone, '')
    self.assertEqual(self._by_source(32).email, '')
    # Retenidos: ni cliente ni ficha.
    self.assertFalse(ExternalSourceRecord.objects.filter(source_id__in=['40', '41']).exists())
    self.assertFalse(self._customers().filter(name__startswith='ORGANISMO').exists())
    # Sin consentimientos, notas, recordatorios, stock ni ventas.
    self.assertFalse(CustomerContactPreferences.objects.filter(customer__business=self.business).exists())
    self.assertFalse(CustomerNote.objects.filter(business=self.business).exists())
    self.assertFalse(CustomerReminder.objects.filter(business=self.business).exists())
    for model in (ProductStock, StockMovement, Sale, Order):
      self.assertFalse(model.objects.filter(business=self.business).exists(), model.__name__)

  def test_repeating_the_same_file_changes_nothing_even_after_local_edits(self):
    path = self._db()
    self._run(path, apply=True)
    ana = self._by_source(10)
    ana.name = 'Ana Gómez (editada en Mi Rubro)'
    ana.type = Customer.CustomerType.INDIVIDUAL
    ana.save()
    before = self._state()
    batch = self._run(path, apply=True)
    self.assertEqual(batch.status, ImportBatch.Status.NO_CHANGES)
    self.assertEqual(batch.counts['noop'], 8)
    self.assertEqual(batch.counts['held'], 2)
    self.assertEqual(self._state(), before)
    ana.refresh_from_db()
    self.assertEqual((ana.name, ana.type), ('Ana Gómez (editada en Mi Rubro)', 'individual'))

  def test_command_simulates_by_default_and_apply_requires_database_name(self):
    path = self._db()
    out = StringIO()
    call_command('import_sh_customers', business=str(self.business.pk), sqlite=str(path), stdout=out)
    self.assertIn('simulación', out.getvalue())
    self.assertIn('Retenidos (no bloquean, no se crean): 2', out.getvalue())
    self.assertIn('Bloqueantes (impiden aplicar): 0', out.getvalue())
    self.assertFalse(self._customers().exists())
    with self.assertRaises(CommandError):
      call_command('import_sh_customers', business=str(self.business.pk), sqlite=str(path), apply=True, confirm_database='otra', stdout=StringIO())
    self.assertFalse(self._customers().exists())
    report = self.tmp / 'reporte.json'
    call_command(
      'import_sh_customers', business=str(self.business.pk), sqlite=str(path), apply=True,
      confirm_database=connection.settings_dict['NAME'], report=str(report), stdout=StringIO(),
    )
    data = json.loads(report.read_text(encoding='utf-8'))
    self.assertEqual([i['source_id'] for i in data['held']], ['40', '41'])
    self.assertEqual(data['blocking'], [])
    self.assertEqual(self._customers().count(), 8)

  def test_imported_phone_links_a_new_appointment_and_a_retained_one_does_not(self):
    self._run(self._db(), apply=True)
    linked = resolve_customer_for_appointment(business=self.business, customer_name='Turno ficticio', customer_phone='2241555101')
    self.assertEqual(linked, self._by_source(10))
    # El número retenido no está en el cliente: no se vincula con él.
    retained = resolve_customer_for_appointment(business=self.business, customer_name='Otro', customer_phone='15410706')
    self.assertNotEqual(retained, self._by_source(30))

  def test_account_tables_are_never_read(self):
    accounts_sql = [
      'CREATE TABLE cuentas_por_conciliar(id_sh INT, saldo_texto TEXT)',
      "INSERT INTO cuentas_por_conciliar VALUES (10, 'no-numero')",
    ]
    with_accounts = self._run(self._db(name='con_cuentas.sqlite', raw_sql=accounts_sql), apply=False)
    without = self._run(self._db(name='sin_cuentas.sqlite'), apply=False)
    self.assertEqual(with_accounts.counts, without.counts)
    self.assertEqual(with_accounts.content_sha256, without.content_sha256)
    # El lector no puede leer otras tablas aunque lo intente.
    conn = sqlite3.connect(self._db(name='auth.sqlite', raw_sql=accounts_sql))
    conn.set_authorizer(sh_customers._authorizer)
    with self.assertRaises(sqlite3.DatabaseError):
      conn.execute('SELECT * FROM cuentas_por_conciliar').fetchall()
    self.assertEqual(len(conn.execute('SELECT * FROM clientes_candidatos').fetchall()), len(PROFILES))
    conn.close()


class ConflictAndErrorTests(ShCustomersTestCase):

  def _assert_rejected(self, batch, status):
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertGreaterEqual(batch.counts.get(status, 0), 1, batch.counts)
    self.assertIn('Los retenidos (held) no bloquean', batch.error_message)
    statuses = {i['status'] for i in batch.issues}
    self.assertIn('held', statuses)

  def test_existing_customer_with_same_document_email_or_phone_blocks_without_writes(self):
    cases = [
      ({'doc_type': 'dni', 'doc_number': '0123456'}, 'conflict_document'),
      ({'email': 'JUAN.FICTICIO@example.invalid'}, 'conflict_email'),
      ({'phone': '2241-555101'}, 'conflict_phone'),
    ]
    path = self._db()
    for fields, status in cases:
      with self.subTest(status=status):
        existing = Customer.objects.create(business=self.business, name='Preexistente ficticio', **fields)
        before = self._state()
        batch = self._run(path, apply=True)
        self._assert_rejected(batch, status)
        self.assertEqual(self._state(), before)
        existing.refresh_from_db()
        self.assertFalse(existing.external_source_records.exists())
        existing.delete()

  def test_inactive_customer_with_same_phone_does_not_block(self):
    Customer.objects.create(business=self.business, name='Inactivo', phone='2241555101', is_active=False)
    batch = self._run(self._db(), apply=True)
    self.assertEqual(batch.status, ImportBatch.Status.APPLIED, batch.issues)

  def test_same_name_is_only_a_notice(self):
    existing = Customer.objects.create(business=self.business, name='gomez  ficticio ana')
    batch = self._run(self._db(), apply=True)
    self.assertEqual(batch.status, ImportBatch.Status.APPLIED)
    self.assertEqual(batch.counts['notice_same_name'], 1)
    self.assertEqual(self._customers().filter(name__iexact='GOMEZ FICTICIO ANA').count(), 1)
    self.assertNotEqual(self._by_source(10), existing)

  def test_invalid_rows_and_in_file_duplicates_reject_the_whole_file(self):
    cases = {
      'nombre vacío': PROFILES + [_p(50, '   ')],
      'estado desconocido': PROFILES + [_p(51, 'X FICTICIO', doc=('dni', 'otro_estado', None))],
      'dirección inválida': PROFILES + [_p(52, 'Y FICTICIO', addr='{no json')],
      'teléfono repetido': PROFILES + [_p(53, 'Z FICTICIO', phone=('2241555101', KEPT))],
      'documento repetido': PROFILES + [_p(54, 'W FICTICIO', doc=('dni', CAND, '0123456'))],
    }
    for label, profiles in cases.items():
      with self.subTest(label):
        cards = [(p[1], p[1], p[2]) for p in profiles] + [(20, 19, 23)]
        batch = self._run(self._db(profiles=profiles, cards=cards), apply=True)
        self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
        self.assertEqual(batch.counts['error'], 2 if 'repetido' in label else 1, batch.issues)
        self.assertFalse(self._customers().exists())

  def test_wrong_file_is_rejected(self):
    path = self.tmp / 'otra.sqlite'
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE catalogo_candidato(sku TEXT)')
    conn.commit()
    conn.close()
    batch = self._run(path, apply=True)
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertIn('clientes_candidatos', batch.error_message)

  def test_orphan_card_is_rejected(self):
    batch = self._run(self._db(cards=CARDS + [(999, 999, 1003)]), apply=True)
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertIn('perfiles inexistentes 999', batch.error_message)


class NewFileTests(ShCustomersTestCase):

  def setUp(self):
    super().setUp()
    self._run(self._db(), apply=True)

  def test_changed_profile_blocks(self):
    profiles = [_p(10, 'GOMEZ FICTICIO ANA CAMBIADA', doc=('dni', CAND, '0123456'), phone=('2241 555-101', KEPT), addr=_addr(number=''))] + PROFILES[1:]
    batch = self._run(self._db(profiles=profiles, name='v2.sqlite'), apply=True, accept_new_file=True)
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertEqual(batch.counts['changed'], 1)

  def test_new_card_on_an_imported_profile_is_a_change(self):
    batch = self._run(self._db(cards=CARDS + [(11, 9, 13)], name='v2.sqlite'), apply=True, accept_new_file=True)
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertEqual(batch.counts['changed'], 1)

  def test_removed_profile_blocks(self):
    profiles = [p for p in PROFILES if p[1] != 12]
    cards = [c for c in CARDS if c[0] != 12]
    batch = self._run(self._db(profiles=profiles, cards=cards, name='v2.sqlite'), apply=True, accept_new_file=True)
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertEqual(batch.counts['missing'], 1)

  def test_added_profiles_need_explicit_acceptance(self):
    profiles = PROFILES + [_p(60, 'NUEVO FICTICIO')]
    cards = CARDS + [(60, 60, 64)]
    path = self._db(profiles=profiles, cards=cards, name='v2.sqlite')
    batch = self._run(path, apply=True)
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertIn('--accept-new-file', batch.error_message)
    batch = self._run(path, apply=True, accept_new_file=True)
    self.assertEqual(batch.status, ImportBatch.Status.APPLIED)
    self.assertEqual((batch.counts['create'], batch.counts['noop'], batch.counts['held']), (1, 8, 2))

  def test_failure_in_the_middle_rolls_back_everything_and_keeps_a_failed_batch(self):
    profiles = PROFILES + [_p(60, 'NUEVO FICTICIO'), _p(61, 'OTRO FICTICIO')]
    cards = CARDS + [(60, 60, 64), (61, 61, 65)]
    before = self._state()
    original = ExternalSourceRecord.objects.bulk_create

    def failing(records, **kwargs):
      original(records[:1], **kwargs)
      raise RuntimeError('falla simulada')

    with patch.object(ExternalSourceRecord.objects, 'bulk_create', side_effect=failing):
      with self.assertRaises(RuntimeError):
        self._run(self._db(profiles=profiles, cards=cards, name='v3.sqlite'), apply=True, accept_new_file=True)
    self.assertEqual(self._state(), before)
    self.assertEqual(ImportBatch.objects.filter(business=self.business, stage='customers').first().status, ImportBatch.Status.FAILED)


class DataReviewApiTests(APITestCase):
  """«Datos por revisar» en la ficha y conservación al editar solo el nombre."""

  def setUp(self):
    self.tmp = Path(tempfile.mkdtemp(prefix='imp2-api-'))
    self.addCleanup(shutil.rmtree, self.tmp, True)
    self.business = _turnos_business(slug=f'imp2-{uuid.uuid4().hex[:6]}')
    sh_customers.run(business=self.business, path=make_db(self.tmp), apply=True)
    record = ExternalSourceRecord.objects.get(business=self.business, entity='customer', source_id='30')
    self.customer = record.customer
    self.url = f'/api/v1/customers/{self.customer.pk}/'

  def test_detail_shows_readable_reasons_without_original_values(self):
    _login(self.client, self.business, 'viewer')
    response = self.client.get(self.url)
    self.assertEqual(response.status_code, 200, response.data)
    review = response.data['data_review']
    self.assertEqual([i['field'] for i in review], ['document', 'phone'])
    self.assertTrue(all(i['reason'] for i in review))
    self.assertNotIn('15410706', json.dumps(review, ensure_ascii=False))
    self.assertEqual(self.client.get(f'{self.url}data-review/').status_code, 403)

  def test_manager_sees_original_values_for_review(self):
    _login(self.client, self.business, 'owner')
    response = self.client.get(f'{self.url}data-review/')
    self.assertEqual(response.status_code, 200, response.data)
    self.assertEqual(response.data['source']['source_id'], '30')
    phone = next(i for i in response.data['items'] if i['field'] == 'phone')
    self.assertEqual((phone['original'], phone['source_status']), ('422879 / 15410706', 'source_text_preserved'))

  def test_editing_only_the_name_keeps_unspecified_values_and_pending_review(self):
    _login(self.client, self.business, 'owner')
    detail = self.client.get(self.url).data
    # Como el formulario: reenvía todos los campos tal como vinieron (los null se omiten).
    fields = ('type', 'doc_type', 'doc_number', 'tax_condition', 'email', 'phone', 'address_line', 'city', 'province', 'postal_code', 'country', 'note', 'is_active')
    payload = {k: detail[k] for k in fields if detail[k] is not None}
    self.assertEqual((payload['type'], payload['tax_condition']), ('', ''))
    payload['name'] = 'Pendiente ficticio (renombrado)'
    response = self.client.patch(self.url, payload, format='json')
    self.assertEqual(response.status_code, 200, response.data)
    self.customer.refresh_from_db()
    self.assertEqual((self.customer.name, self.customer.type, self.customer.tax_condition), ('Pendiente ficticio (renombrado)', '', ''))
    self.assertEqual([i['field'] for i in self.client.get(self.url).data['data_review']], ['document', 'phone'])
    # Cargar el teléfono resuelve solo ese aviso.
    self.client.patch(self.url, {'phone': '2241-410706'}, format='json')
    self.assertEqual([i['field'] for i in self.client.get(self.url).data['data_review']], ['document'])

  def test_manual_create_still_defaults_to_individual(self):
    _login(self.client, self.business, 'owner')
    response = self.client.post('/api/v1/customers/', {'name': 'Alta manual ficticia'}, format='json')
    self.assertEqual(response.status_code, 201, response.data)
    self.assertEqual(response.data['type'], 'individual')
    self.assertEqual(self.client.get(f'/api/v1/customers/{response.data["id"]}/').data['data_review'], [])
