"""
IMP-1 — catálogo candidato del Local de SH: simulación, aplicación, repetición y fallas.

Run with: python manage.py test apps.imports.tests.test_sh_catalog_import

Bases SQLite ficticias con la forma de `catalogo_candidato` (mismas columnas y
tipos), incluidos los casos extremos del paquete real: SKU con ceros
iniciales y espacios internos, dos selladores con el mismo nombre y
discontinuados. Ningún dato real.
"""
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

from apps.business.models import Business
from apps.catalog.models import Product
from apps.imports import sh_catalog
from apps.imports.models import ExternalSourceRecord, ImportBatch
from apps.inventory.models import ProductStock, StockMovement

SCHEMA = """
CREATE TABLE catalogo_candidato(
  sku TEXT, nombre TEXT, estado_catalogo TEXT, excluir_de_ventas_nuevas INT, barras_propuesto TEXT,
  estado_barras, fabricante_sh, rubro_sh, subrubro_sh, id_sh INT
)
"""
CANDIDATE = 'candidate_local_catalog_not_import_approved'
DISCONTINUED = 'history_only_discontinued_confirmed'
ROWS = [
  # sku, nombre, estado, excluir, barras, estado_barras, fabricante, rubro, subrubro, id_sh
  ('001/00.50', 'ESMALTE FICTICIO BLANCO 500CC', CANDIDATE, 0, '0655250000001', 'unique_documentary_lookup_candidate', 'marca', 'esmalte', '0,5', 2),
  ('0001.0000.004001', 'ESMALTE FICTICIO BLANCO 4 L', CANDIDATE, 0, None, 'no_usable_barcode_preserve_without_inventing', 'marca', 'esmalte', '4', 3),
  ('SEL 25 T', 'Sellador ficticio - multiuso - blanco', CANDIDATE, 0, None, 'no_usable_barcode_preserve_without_inventing', 'x', 'selladores', '', 10),
  ('SEL 50', 'Sellador ficticio - multiuso - blanco', CANDIDATE, 0, None, 'no_usable_barcode_preserve_without_inventing', 'x', 'selladores', '', 11),
  ('ACC X99 ZZ', 'ACCESORIO FICTICIO', CANDIDATE, 0, None, 'ambiguous_in_local_master', '', '', '', 12),
  ('SF0000', 'ACIDO FICTICIO DISCONTINUADO', DISCONTINUED, 1, None, 'no_usable_barcode_preserve_without_inventing', 'x', 'quimicos', '', 13),
  ('690099', 'COLORANTE FICTICIO KX', CANDIDATE, 0, None, 'deferred_colorant_or_filter_unit_review', 'x', 'colorantes', '', 14),
]


class ShCatalogTestCase(TestCase):

  def setUp(self):
    self.tmp = Path(tempfile.mkdtemp(prefix='imp1-'))
    self.addCleanup(shutil.rmtree, self.tmp, True)
    self.business = Business.objects.create(name=f'Pinturería ficticia IMP1 {uuid.uuid4().hex[:6]}')

  def _db(self, rows=ROWS, name='local.sqlite', raw_sql=(), schema=SCHEMA):
    path = self.tmp / name
    if path.exists():
      path.unlink()
    conn = sqlite3.connect(path)
    conn.execute(schema)
    conn.executemany('INSERT INTO catalogo_candidato VALUES (?,?,?,?,?,?,?,?,?,?)', rows)
    for sql in raw_sql:
      conn.execute(sql)
    conn.commit()
    conn.close()
    return path

  def _run(self, path, *, apply, business=None, accept_new_file=False):
    return sh_catalog.run(business=business or self.business, path=path, apply=apply, accept_new_file=accept_new_file)

  def _products(self, business=None):
    return Product.objects.filter(business=business or self.business)

  def _state(self, business=None):
    business = business or self.business
    return {
      'products': sorted(self._products(business).values_list('sku', 'name', 'is_active', 'price', 'cost', 'price_pending', 'cost_pending', 'barcode', 'updated_at')),
      'records': sorted(ExternalSourceRecord.objects.filter(business=business).values_list('source_id', 'source_code', 'content_sha256', 'product_id')),
      'stocks': ProductStock.objects.filter(business=business).count(),
      'movements': StockMovement.objects.filter(business=business).count(),
    }


class DryRunApplyRepeatTests(ShCatalogTestCase):

  def test_dry_run_writes_only_the_batch(self):
    batch = self._run(self._db(), apply=False)
    self.assertEqual(batch.status, ImportBatch.Status.SIMULATED)
    self.assertEqual(batch.mode, ImportBatch.Mode.DRY_RUN)
    self.assertEqual(batch.counts, {'create': len(ROWS)})
    self.assertEqual(batch.row_count, len(ROWS))
    self.assertEqual(len(batch.file_sha256), 64)
    self.assertFalse(self._products().exists())
    self.assertFalse(ExternalSourceRecord.objects.exists())

  def test_apply_creates_inactive_pending_products_with_exact_skus_and_trace(self):
    path = self._db()
    batch = self._run(path, apply=True)
    self.assertEqual(batch.status, ImportBatch.Status.APPLIED, batch.error_message)
    self.assertEqual(batch.counts, {'create': len(ROWS)})

    products = {p.sku: p for p in self._products()}
    self.assertEqual(sorted(products), sorted(r[0] for r in ROWS))  # byte a byte: ceros, barras, espacios
    for product in products.values():
      self.assertFalse(product.is_active)
      self.assertTrue(product.price_pending)
      self.assertTrue(product.cost_pending)
      self.assertEqual(product.barcode, '')  # barras propuestas no se escriben
      self.assertIsNone(product.category_id)
    # Los dos selladores: mismo nombre, dos productos.
    sellador = self._products().filter(name='Sellador ficticio - multiuso - blanco')
    self.assertEqual(sorted(sellador.values_list('sku', flat=True)), ['SEL 25 T', 'SEL 50'])
    # Sin saldos ni movimientos.
    self.assertFalse(ProductStock.objects.filter(business=self.business).exists())
    self.assertFalse(StockMovement.objects.filter(business=self.business).exists())

    record = ExternalSourceRecord.objects.get(business=self.business, source_id='2')
    self.assertEqual((record.system, record.source_db, record.entity, record.source_code), ('sh', 'local', 'product', '001/00.50'))
    self.assertEqual(record.product, products['001/00.50'])
    self.assertEqual(record.first_batch, batch)
    self.assertEqual(record.raw['values']['barras_propuesto'], '0655250000001')  # conservada solo en la traza
    discontinued = ExternalSourceRecord.objects.get(business=self.business, source_code='SF0000')
    self.assertEqual(discontinued.raw['values']['estado_catalogo'], DISCONTINUED)

  def test_repeating_the_same_file_changes_nothing_even_after_local_edits(self):
    path = self._db()
    self._run(path, apply=True)
    # Cambios posteriores en Mi Rubro: precio cargado y activación, renombre.
    product = self._products().get(sku='001/00.50')
    product.price, product.price_pending, product.is_active, product.name = 1500, False, True, 'Renombrado en Mi Rubro'
    product.save()
    before = self._state()

    batch = self._run(path, apply=True)
    self.assertEqual(batch.status, ImportBatch.Status.NO_CHANGES)
    self.assertEqual(batch.counts, {'noop': len(ROWS)})
    self.assertEqual(self._state(), before)
    simulated = self._run(path, apply=False)
    self.assertEqual(simulated.counts, {'noop': len(ROWS)})
    self.assertEqual(self._state(), before)

  def test_command_simulates_by_default_and_apply_requires_database_name(self):
    path = self._db()
    out = StringIO()
    call_command('import_sh_catalog', business=str(self.business.pk), sqlite=str(path), stdout=out)
    self.assertIn('simulación', out.getvalue())
    self.assertFalse(self._products().exists())
    with self.assertRaises(CommandError):
      call_command('import_sh_catalog', business=str(self.business.pk), sqlite=str(path), apply=True, confirm_database='otra', stdout=StringIO())
    self.assertFalse(self._products().exists())
    call_command(
      'import_sh_catalog', business=str(self.business.pk), sqlite=str(path), apply=True,
      confirm_database=connection.settings_dict['NAME'], stdout=StringIO(),
    )
    self.assertEqual(self._products().count(), len(ROWS))


class ConflictTests(ShCatalogTestCase):

  def test_preexisting_product_with_same_sku_or_name_is_a_conflict_and_nothing_is_written(self):
    manual_sku = Product.objects.create(business=self.business, name='Otro nombre', sku='sel 50', price=10)
    manual_name = Product.objects.create(business=self.business, name='esmalte ficticio  blanco 4 l', sku='MANUAL-1', price=20)
    before = self._state()
    batch = self._run(self._db(), apply=True)
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertEqual(batch.counts.get('conflict_sku'), 1)
    self.assertEqual(batch.counts.get('conflict_name'), 1)
    self.assertEqual(self._state(), before)
    for product in (manual_sku, manual_name):
      product.refresh_from_db()
    self.assertEqual((manual_sku.sku, manual_sku.name, manual_sku.price), ('sel 50', 'Otro nombre', 10))
    self.assertEqual(manual_name.sku, 'MANUAL-1')
    self.assertFalse(ExternalSourceRecord.objects.exists())

  def test_invalid_rows_reject_the_whole_file(self):
    rows = list(ROWS) + [(None, 'SIN SKU', CANDIDATE, 0, None, 'x', '', '', '', 20)]
    path = self._db(rows=rows, raw_sql=[
      # Duplicado sin distinguir mayúsculas.
      "INSERT INTO catalogo_candidato VALUES ('acc x99 zz', 'DUPLICADO', '%s', 0, NULL, 'x', '', '', '', 22)" % CANDIDATE,
      "INSERT INTO catalogo_candidato VALUES ('NUEVO', 'ESTADO RARO', 'otro_estado', 0, NULL, 'x', '', '', '', 23)",
    ])
    batch = self._run(path, apply=True)
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertEqual(batch.counts['error'], 4)  # vacío, estado desconocido y los dos ACC
    self.assertFalse(self._products().exists())

  def test_numeric_sku_in_a_column_without_text_affinity_is_an_error(self):
    # Con afinidad TEXT (esquema real) SQLite guarda 123 como '123'. Sin
    # afinidad queda entero: sus ceros iniciales pudieron perderse; no se repara.
    path = self._db(schema=SCHEMA.replace('sku TEXT', 'sku'), raw_sql=[
      "INSERT INTO catalogo_candidato VALUES (123, 'SKU NUMERICO', '%s', 0, NULL, 'x', '', '', '', 21)" % CANDIDATE,
    ])
    batch = self._run(path, apply=True)
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertEqual(batch.counts['error'], 1)
    self.assertIn('sku no es texto', str(batch.issues))
    self.assertFalse(self._products().exists())

  def test_stock_tables_are_never_read(self):
    # Criterio 10: con o sin las tablas de stock (y aunque tengan basura), el
    # resultado de la simulación es el mismo.
    stock_sql = [
      'CREATE TABLE stock_historico_local(id_sh INT, sku TEXT, descripcion_sh, cantidad_sh_texto TEXT, en_catalogo_candidato INT, fecha_respaldo)',
      "INSERT INTO stock_historico_local VALUES (2, '001/00.50', 'x', 'no-numero', 1, NULL)",
      'CREATE TABLE stock_historico_deposito(id_sh INT, sku TEXT, cantidad_sh_texto TEXT, fecha_corte_certificada TEXT)',
    ]
    with_stock = self._run(self._db(name='con_stock.sqlite', raw_sql=stock_sql), apply=False)
    without_stock = self._run(self._db(name='sin_stock.sqlite'), apply=False)
    self.assertEqual(with_stock.counts, without_stock.counts)
    self.assertEqual(with_stock.content_sha256, without_stock.content_sha256)
    self.assertNotEqual(with_stock.file_sha256, without_stock.file_sha256)

  def test_wrong_file_is_rejected(self):
    path = self.tmp / 'deposito.sqlite'
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE articulos_referencia_deposito(id_sh INT, sku TEXT)')
    conn.commit()
    conn.close()
    batch = self._run(path, apply=True)
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertIn('catalogo_candidato', batch.error_message)

  def test_businesses_are_isolated(self):
    other = Business.objects.create(name=f'Otro ficticio {uuid.uuid4().hex[:6]}')
    path = self._db()
    self._run(path, apply=True)
    batch = self._run(path, apply=True, business=other)
    self.assertEqual(batch.status, ImportBatch.Status.APPLIED)
    self.assertEqual(self._products(other).count(), len(ROWS))
    self.assertEqual(self._products().count(), len(ROWS))
    self.assertEqual(ExternalSourceRecord.objects.filter(business=other).count(), len(ROWS))


class ModifiedFileTests(ShCatalogTestCase):

  def setUp(self):
    super().setUp()
    self._run(self._db(name='v1.sqlite'), apply=True)
    self.before = self._state()

  def test_changed_row_is_detected_and_blocks(self):
    rows = list(ROWS)
    rows[0] = ('001/00.50', 'ESMALTE FICTICIO BLANCO 500 CC (editado)') + rows[0][2:]
    batch = self._run(self._db(rows=rows, name='v2.sqlite'), apply=True, accept_new_file=True)
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertEqual(batch.counts.get('changed'), 1)
    self.assertEqual(self._state(), self.before)

  def test_removed_row_is_detected_and_blocks(self):
    batch = self._run(self._db(rows=ROWS[1:], name='v2.sqlite'), apply=True, accept_new_file=True)
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertEqual(batch.counts.get('missing'), 1)
    self.assertEqual(self._state(), self.before)

  def test_added_rows_need_explicit_acceptance(self):
    rows = list(ROWS) + [('NUEVO-01', 'PRODUCTO FICTICIO NUEVO', CANDIDATE, 0, None, 'x', '', '', '', 30)]
    path = self._db(rows=rows, name='v2.sqlite')
    batch = self._run(path, apply=True)
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertIn('--accept-new-file', batch.error_message)
    self.assertEqual(self._state(), self.before)

    batch = self._run(path, apply=True, accept_new_file=True)
    self.assertEqual(batch.status, ImportBatch.Status.APPLIED)
    self.assertEqual(batch.counts, {'create': 1, 'noop': len(ROWS)})
    self.assertTrue(self._products().filter(sku='NUEVO-01', is_active=False, price_pending=True).exists())

  def test_same_content_in_a_repackaged_file_is_not_a_new_file(self):
    path = self._db(name='copia.sqlite', raw_sql=['CREATE TABLE extra(x)'])  # otro archivo, mismas filas
    batch = self._run(path, apply=True)
    self.assertEqual(batch.status, ImportBatch.Status.NO_CHANGES)
    self.assertEqual(self._state(), self.before)


class MidLoadFailureTests(ShCatalogTestCase):

  def test_failure_in_the_middle_rolls_back_everything_and_keeps_a_failed_batch(self):
    real = sh_catalog._create_product
    calls = {'n': 0}

    def flaky(business, row):
      calls['n'] += 1
      if calls['n'] == 4:
        raise RuntimeError('corte ficticio a mitad de la carga')
      return real(business, row)

    path = self._db()
    with patch.object(sh_catalog, '_create_product', side_effect=flaky):
      with self.assertRaises(RuntimeError):
        self._run(path, apply=True)
    self.assertEqual(calls['n'], 4)
    self.assertFalse(self._products().exists())
    self.assertFalse(ExternalSourceRecord.objects.exists())
    batch = ImportBatch.objects.get(business=self.business)
    self.assertEqual(batch.status, ImportBatch.Status.FAILED)
    self.assertIn('corte ficticio', batch.error_message)

    # El reintento sin falla aplica todo desde cero (el lote fallido no cuenta como aplicado).
    retry = self._run(path, apply=True)
    self.assertEqual(retry.status, ImportBatch.Status.APPLIED)
    self.assertEqual(self._products().count(), len(ROWS))
