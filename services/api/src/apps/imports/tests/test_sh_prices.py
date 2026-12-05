"""
Precios y costos aprobados sobre el catálogo SH (contrato §19).

Run with: python manage.py test apps.imports.tests.test_sh_prices

El catálogo se arma con el comando real de IMP-1 sobre una SQLite ficticia
(mismas filas que test_sh_catalog_import: SKU con cero inicial, discontinuado,
colorante). Precios y costos ficticios. Ningún dato real.
"""
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from decimal import Decimal
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase

from apps.accounts.models import Membership
from apps.business.models import Business, Subscription
from apps.catalog.models import Product
from apps.catalog.serializers import ProductSerializer
from apps.imports import sh_catalog, sh_prices
from apps.imports.models import ImportBatch, ProductPriceApproval
from apps.inventory.models import ProductStock, StockMovement

SCHEMA = """
CREATE TABLE catalogo_candidato(
  sku TEXT, nombre TEXT, estado_catalogo TEXT, excluir_de_ventas_nuevas INT, barras_propuesto TEXT,
  estado_barras, fabricante_sh, rubro_sh, subrubro_sh, id_sh INT
)
"""
C = 'candidate_local_catalog_not_import_approved'
D = 'history_only_discontinued_confirmed'
N = 'no_usable_barcode_preserve_without_inventing'
CATALOG = [
  ('001/00.50', 'ESMALTE FICTICIO BLANCO 500CC', C, 0, '0655250000001', 'unique_documentary_lookup_candidate', 2),
  ('SEL 25 T', 'Sellador ficticio - multiuso - blanco', C, 0, None, N, 10),
  ('SEL 50', 'Sellador ficticio - multiuso - blanco', C, 0, None, N, 11),
  ('SF0000', 'ACIDO FICTICIO DISCONTINUADO', D, 1, None, N, 13),
  ('SF0001', 'SOLVENTE FICTICIO DISCONTINUADO', D, 1, None, N, 15),
  ('690099', 'COLORANTE FICTICIO KX', C, 0, None, 'deferred_colorant_or_filter_unit_review', 14),
]
META = {
  'formato': sh_prices.FORMAT, 'sistema': 'sh', 'origen': 'local', 'moneda': 'ARS', 'vigencia': '2026-11-20',
  'referencia_aprobacion': 'Lista Público ficticia nov-2026', 'aprobado_por': 'Encargado ficticio',
  'aprobado_el': '2026-11-20T18:00:00-03:00',
}


class _Fixture:

  def make(self):
    suffix = uuid.uuid4().hex[:6]
    self.tmp = Path(tempfile.mkdtemp(prefix='precios-'))
    self.business = Business.objects.create(name=f'Pinturería ficticia precios {suffix}')
    Subscription.objects.create(business=self.business, plan='pro', status='active')
    self.user = get_user_model().objects.create_user(username=f'precios-{suffix}', email=f'precios-{suffix}@example.invalid', password='x')
    Membership.objects.create(user=self.user, business=self.business, role='owner')
    db = self.tmp / 'local.sqlite'
    con = sqlite3.connect(db)
    con.execute(SCHEMA)
    for sku, name, state, exclude, barcode, barcode_state, source_id in CATALOG:
      con.execute('insert into catalogo_candidato values (?,?,?,?,?,?,?,?,?,?)',
                  (sku, name, state, exclude, barcode, barcode_state, 'x', 'x', '', source_id))
    con.commit()
    con.close()
    batch = sh_catalog.run(business=self.business, path=db, apply=True)
    assert batch.status == ImportBatch.Status.APPLIED, batch.error_message
    self.p = {p.sku: p for p in Product.objects.filter(business=self.business)}

  def list_file(self, rows, name=None, **meta):
    header = {**META, **meta}
    lines = [f'# {k}: {v}' for k, v in header.items()]
    lines.append(','.join(sh_prices.COLUMNS))
    lines += [','.join(r) for r in rows]
    path = self.tmp / (name or f'lista-{uuid.uuid4().hex[:6]}.csv')
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return path

  def simulate(self, path):
    return sh_prices.run(business=self.business, path=path, apply=False)

  def apply(self, path, simulation=None, user=None):
    simulation = simulation or self.simulate(path)
    return sh_prices.run(business=self.business, path=path, apply=True, simulation_id=simulation.pk, user=user or self.user)

  def refresh(self):
    self.p = {p.sku: p for p in Product.objects.filter(business=self.business)}
    return self.p

  def identity(self):
    return sorted(Product.objects.filter(business=self.business).values_list('id', 'sku', 'name', 'barcode', 'category_id', 'is_active'))

  def snapshot(self):
    return {
      'products': sorted(Product.objects.filter(business=self.business).values_list(
        'id', 'sku', 'name', 'barcode', 'is_active', 'price', 'cost', 'price_pending', 'cost_pending', 'price_confirmed_at', 'updated_at')),
      'approvals': ProductPriceApproval.objects.filter(business=self.business).count(),
      'stock': ProductStock.objects.filter(business=self.business).count(),
      'movements': StockMovement.objects.filter(business=self.business).count(),
    }


def row(source_id, sku, price='', cost='', name='x', state=''):
  return [source_id, sku, name, state, price, cost, '']


class PriceTemplateTests(_Fixture, TestCase):

  def setUp(self):
    self.make()
    self.addCleanup(shutil.rmtree, self.tmp, True)

  def test_template_has_stable_id_informative_data_and_empty_values(self):
    before = self.snapshot()
    text = sh_prices.build_template(self.business)
    lines = text.splitlines()
    self.assertIn('# formato: mirubro-precios-v1', lines)
    self.assertIn('# moneda: ARS', lines)
    self.assertIn('# vigencia: ', lines)  # se completa al aprobar
    self.assertIn('# referencia_aprobacion: ', lines)
    body = [l for l in lines if not l.startswith('#')]
    self.assertEqual(body[0], ','.join(sh_prices.COLUMNS))
    self.assertEqual(body[1], '2,001/00.50,ESMALTE FICTICIO BLANCO 500CC,candidate_local_catalog_not_import_approved,,,')
    self.assertIn('13,SF0000,ACIDO FICTICIO DISCONTINUADO,history_only_discontinued_confirmed,,,', body)
    self.assertEqual(len(body), 1 + len(CATALOG))
    # Precio y costo vacíos en todas las filas: nunca 0 ni valores de SH.
    self.assertTrue(all(line.endswith(',,,') for line in body[1:]))
    # La plantilla sin completar no se puede aplicar.
    path = self.tmp / 'plantilla.csv'
    path.write_text(text, encoding='utf-8')
    batch = sh_prices.run(business=self.business, path=path, apply=False)
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertIn('vigencia', batch.error_message)
    self.assertEqual(self.snapshot(), before)


class PriceListTests(_Fixture, TestCase):

  def setUp(self):
    self.make()
    self.addCleanup(shutil.rmtree, self.tmp, True)

  def test_pending_price_becomes_approved_and_product_stays_inactive(self):
    identity = self.identity()
    path = self.list_file([
      row('2', '001/00.50', price='2500', cost='1200.50'),
      row('10', 'SEL 25 T', price='18000'),                 # costo omitido
      row('13', 'SF0000', price='999.99'),                  # discontinuado
      row('11', 'SEL 50'),                                  # nada: sigue pendiente
    ])
    simulation = self.simulate(path)
    self.assertEqual(simulation.status, ImportBatch.Status.SIMULATED)
    self.assertEqual(self.identity(), identity)
    self.assertEqual(ProductPriceApproval.objects.count(), 0)  # la simulación no escribe

    batch = self.apply(path, simulation)
    self.assertEqual(batch.status, ImportBatch.Status.APPLIED, batch.error_message)
    self.assertEqual(batch.created_by, self.user)
    self.assertEqual(batch.declared_approval['approval_reference'], 'Lista Público ficticia nov-2026')
    self.assertFalse(batch.declared_approval['verified_by_system'])
    s = batch.summary
    self.assertEqual((s['price_set'], s['cost_set'], s['price_left_pending'], s['cost_left_pending']), (3, 1, 1, 3))
    self.assertEqual((s['absent_products'], s['discontinued_priced'], s['blocking_rows']), (2, 1, 0))

    p = self.refresh()
    esmalte, sellador, acido = p['001/00.50'], p['SEL 25 T'], p['SF0000']
    self.assertEqual((esmalte.price, esmalte.cost, esmalte.price_pending, esmalte.cost_pending), (Decimal('2500'), Decimal('1200.50'), False, False))
    self.assertIsNotNone(esmalte.price_confirmed_at)
    # Costo omitido: sigue pendiente (y en 0 por default, sin presentarse como dato).
    self.assertEqual((sellador.price, sellador.cost_pending), (Decimal('18000'), True))
    self.assertTrue(p['SEL 50'].price_pending)
    # Nada se activa, ni el discontinuado; SKU con cero inicial, nombre y barras intactos.
    self.assertEqual(self.identity(), identity)
    self.assertFalse(acido.is_active)
    self.assertEqual(esmalte.sku, '001/00.50')
    self.assertEqual(ProductStock.objects.filter(business=self.business).count(), 0)
    self.assertEqual(StockMovement.objects.filter(business=self.business).count(), 0)

    approval = ProductPriceApproval.objects.get(product=esmalte)
    self.assertEqual((approval.previous_price, approval.previous_cost, approval.previous_price_pending, approval.previous_cost_pending),
                     (Decimal('0'), Decimal('0'), True, True))
    self.assertEqual((approval.currency, approval.effective_date.isoformat()), ('ARS', '2026-11-20'))
    self.assertIsNone(ProductPriceApproval.objects.get(product=sellador).cost)

    # Activar después es un paso aparte y ya está permitido por la regla vigente.
    serializer = ProductSerializer(esmalte, data={'is_active': True}, partial=True, context={})
    self.assertTrue(serializer.is_valid(), serializer.errors)

  def test_repetition_is_noop_and_later_edits_are_preserved(self):
    rows = [row('2', '001/00.50', price='2500'), row('10', 'SEL 25 T', price='18000')]
    self.apply(self.list_file(rows, name='lista.csv'))
    # Edición posterior en Mi Rubro (API de producto).
    esmalte = self.refresh()['001/00.50']
    serializer = ProductSerializer(esmalte, data={'price': '3100'}, partial=True, context={})
    serializer.is_valid(raise_exception=True)
    serializer.save()
    before = self.snapshot()
    for name in ('lista.csv', 'lista-copia.csv'):
      with self.subTest(name):
        again = self.apply(self.list_file(rows, name=name))
        self.assertEqual(again.status, ImportBatch.Status.NO_CHANGES)
        self.assertEqual(again.summary['price_noop'], 2)
        self.assertEqual(self.snapshot(), before)
    self.assertEqual(self.refresh()['001/00.50'].price, Decimal('3100'))

  def test_a_second_value_or_a_manual_price_blocks(self):
    self.apply(self.list_file([row('2', '001/00.50', price='2500')]))
    sellador = self.refresh()['SEL 25 T']
    serializer = ProductSerializer(sellador, data={'price': '17000'}, partial=True, context={})
    serializer.is_valid(raise_exception=True)
    serializer.save()
    before = self.snapshot()
    path = self.list_file([
      row('2', '001/00.50', price='2600'),     # otro valor para un precio ya aprobado
      row('10', 'SEL 25 T', price='18000'),    # cargado a mano, sin esta vía
      row('11', 'SEL 50', price='500'),        # válida, pero el archivo es todo o nada
    ])
    batch = self.simulate(path)
    self.assertEqual({i['source_id']: i['price'] for i in batch.issues if i['kind'] == 'blocking'},
                     {'2': 'changed', '10': 'conflict_manual'})
    rejected = sh_prices.run(business=self.business, path=path, apply=True, simulation_id=batch.pk, user=self.user)
    self.assertEqual(rejected.status, ImportBatch.Status.REJECTED)
    self.assertEqual(self.snapshot(), before)

  def test_explicit_zero_is_not_a_missing_value_and_does_not_approve(self):
    path = self.list_file([row('2', '001/00.50', price='0', cost='0'), row('10', 'SEL 25 T', price='', cost='')])
    batch = self.apply(path)
    self.assertEqual(batch.status, ImportBatch.Status.NO_CHANGES)
    self.assertEqual(batch.counts['price_zero_held'], 1)
    self.assertEqual(batch.counts['cost_zero_held'], 1)
    self.assertEqual(batch.counts['price_pending'], 1)
    issue = next(i for i in batch.issues if i['source_id'] == '2')
    self.assertIn('solo un valor mayor que 0', issue['detail'])
    p = self.refresh()['001/00.50']
    self.assertEqual((p.price_pending, p.cost_pending, p.price_confirmed_at), (True, True, None))

  def test_invalid_rows_reject_the_whole_file(self):
    for label, bad in (
      ('tres decimales', row('10', 'SEL 25 T', price='1.234')),
      ('negativo', row('10', 'SEL 25 T', price='-5')),
      ('coma decimal', row('10', 'SEL 25 T', price='"1,5"')),
      ('exponente', row('10', 'SEL 25 T', cost='1e3')),
      ('fuera de rango', row('10', 'SEL 25 T', price='10000000000')),
      ('id inexistente', row('999', 'SEL 25 T', price='10')),
      ('id de otro negocio', row('', 'SEL 25 T', price='10')),
    ):
      with self.subTest(label):
        before = self.snapshot()
        path = self.list_file([row('2', '001/00.50', price='2500'), bad])
        batch = self.simulate(path)
        self.assertEqual(batch.counts.get('row_error'), 1, batch.issues)
        applied = sh_prices.run(business=self.business, path=path, apply=True, simulation_id=batch.pk, user=self.user)
        self.assertEqual(applied.status, ImportBatch.Status.REJECTED)
        self.assertEqual(self.snapshot(), before)
    duplicate = self.simulate(self.list_file([row('2', '001/00.50', price='1'), row('2', '001/00.50', price='2')]))
    self.assertEqual(duplicate.counts['row_error'], 2)
    self.assertEqual(sh_prices.parse_quantity('2500.10', 'precio'), (Decimal('2500.10'), ''))

  def test_sku_is_informative_and_never_identifies(self):
    # Una planilla que perdió el cero inicial no cambia nada de identidad.
    batch = self.apply(self.list_file([row('2', '1/00.50', price='2500')]))
    self.assertEqual(batch.status, ImportBatch.Status.APPLIED)
    self.assertIn('se usa el id_sh y el SKU no cambia', batch.issues[0]['detail'])
    self.assertEqual(self.refresh()['001/00.50'].price, Decimal('2500'))
    self.assertFalse(Product.objects.filter(business=self.business, sku='1/00.50').exists())
    # Otro negocio con el mismo SKU no se toca.
    other = Business.objects.create(name='Otro negocio ficticio')
    stranger = Product.objects.create(business=other, name='ESMALTE FICTICIO BLANCO 500CC', sku='001/00.50', price=Decimal('1'))
    self.apply(self.list_file([row('10', 'SEL 25 T', price='5')]))
    stranger.refresh_from_db()
    self.assertEqual(stranger.price, Decimal('1'))

  def test_header_rules(self):
    rows = [row('2', '001/00.50', price='2500')]
    for label, meta, message in (
      ('otra moneda', {'moneda': 'USD'}, 'ARS'),
      ('vigencia futura', {'vigencia': '2999-01-01'}, 'futura'),
      ('vigencia inválida', {'vigencia': '20/11/2026'}, 'AAAA-MM-DD'),
      ('sin referencia', {'referencia_aprobacion': ''}, 'referencia_aprobacion'),
      ('aprobación sin zona', {'aprobado_el': '2026-11-20T18:00:00'}, 'zona horaria'),
      ('otro origen', {'origen': 'deposito'}, 'catálogo del Local'),
    ):
      with self.subTest(label):
        batch = self.simulate(self.list_file(rows, **meta))
        self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
        self.assertIn(message, batch.error_message)

  def test_apply_requires_the_reviewed_simulation_and_detects_changes(self):
    path = self.list_file([row('2', '001/00.50', price='2500')])
    before = self.snapshot()
    no_sim = sh_prices.run(business=self.business, path=path, apply=True, user=self.user)
    self.assertEqual(no_sim.status, ImportBatch.Status.REJECTED)
    other = self.simulate(self.list_file([row('2', '001/00.50', price='2600')]))
    mismatch = sh_prices.run(business=self.business, path=path, apply=True, simulation_id=other.pk, user=self.user)
    self.assertIn('no es el mismo que se simuló', mismatch.error_message)
    # Cambio del catálogo entre la simulación y la aplicación (aunque no sea un precio).
    simulation = self.simulate(path)
    Product.objects.filter(pk=self.p['001/00.50'].pk).update(name='ESMALTE FICTICIO RENOMBRADO')
    changed = sh_prices.run(business=self.business, path=path, apply=True, simulation_id=simulation.pk, user=self.user)
    self.assertEqual(changed.status, ImportBatch.Status.REJECTED)
    self.assertIn('cambió desde la simulación', changed.error_message)
    self.assertEqual(ProductPriceApproval.objects.count(), 0)
    self.assertEqual(self.refresh()['001/00.50'].price_pending, True)
    self.assertEqual(before['approvals'], 0)

  def test_intermediate_error_rolls_back_everything(self):
    path = self.list_file([row('2', '001/00.50', price='2500'), row('10', 'SEL 25 T', price='18000'), row('11', 'SEL 50', price='9')])
    simulation = self.simulate(path)
    before = self.snapshot()
    real = sh_prices._write_row
    calls = []

    def flaky(*args, **kwargs):
      calls.append(1)
      if len(calls) == 2:
        raise RuntimeError('falla simulada en la segunda fila')
      return real(*args, **kwargs)

    with patch.object(sh_prices, '_write_row', side_effect=flaky):
      with self.assertRaises(RuntimeError):
        sh_prices.run(business=self.business, path=path, apply=True, simulation_id=simulation.pk, user=self.user)
    self.assertEqual(self.snapshot(), before)
    failed = ImportBatch.objects.filter(business=self.business, stage='price', mode='apply').latest('started_at')
    self.assertEqual(failed.status, ImportBatch.Status.FAILED)
    retry = sh_prices.run(business=self.business, path=path, apply=True, simulation_id=simulation.pk, user=self.user)
    self.assertEqual((retry.status, retry.summary['price_set']), (ImportBatch.Status.APPLIED, 3))

  def test_command(self):
    out = StringIO()
    template = self.tmp / 'plantilla.csv'
    call_command('import_sh_prices', 'plantilla', '--business', self.business.slug, '--output', str(template), stdout=out)
    self.assertIn(f'{len(CATALOG)} fichas', out.getvalue())
    path = self.list_file([row('2', '001/00.50', price='2500')])
    out = StringIO()
    call_command('import_sh_prices', 'lista', '--business', self.business.slug, '--file', str(path), stdout=out)
    self.assertIn('Ningún producto se activa', out.getvalue())
    simulation = ImportBatch.objects.filter(business=self.business, stage='price', status='simulated').latest('started_at')
    db = connection.settings_dict['NAME']
    viewer = get_user_model().objects.create_user(username=f'v-{uuid.uuid4().hex[:6]}', email=f'v-{uuid.uuid4().hex[:6]}@example.invalid')
    Membership.objects.create(user=viewer, business=self.business, role='viewer')
    base = ['import_sh_prices', 'lista', '--business', self.business.slug, '--file', str(path), '--apply']
    for extra, message in (
      (['--confirm-database', 'otra', '--simulacion', str(simulation.pk), '--usuario', self.user.email], 'confirm-database'),
      (['--confirm-database', db, '--usuario', self.user.email], 'simulacion'),
      (['--confirm-database', db, '--simulacion', str(simulation.pk)], 'usuario'),
      (['--confirm-database', db, '--simulacion', str(simulation.pk), '--usuario', viewer.email], 'manage_products'),
    ):
      with self.subTest(message):
        with self.assertRaisesMessage(CommandError, message):
          call_command(*base, *extra, stdout=StringIO())
        self.assertTrue(self.refresh()['001/00.50'].price_pending)
    call_command(*base, '--confirm-database', db, '--simulacion', str(simulation.pk), '--usuario', self.user.email, stdout=StringIO())
    self.assertEqual(self.refresh()['001/00.50'].price, Decimal('2500'))
    self.assertEqual(ImportBatch.objects.filter(business=self.business, stage='price', mode='apply').latest('started_at').created_by, self.user)


@skipUnless(connection.vendor == 'postgresql', 'Requiere PostgreSQL')
class PriceListRaceTests(_Fixture, TransactionTestCase):

  def _fixture_teardown(self):
    # Mismo workaround que test_stock_writer_lock_order (TRUNCATE con tablas
    # unmanaged de treasury). Cada prueba usa su propio negocio ficticio.
    pass

  def setUp(self):
    self.make()
    self.addCleanup(shutil.rmtree, self.tmp, True)

  def test_manual_price_committed_while_the_load_waits_is_detected(self):
    path = self.list_file([row('2', '001/00.50', price='2500')])
    simulation = self.simulate(path)
    holding, release = threading.Event(), threading.Event()
    results = {}
    target = self.p['001/00.50'].pk

    def editor():
      try:
        with transaction.atomic():
          product = Product.objects.select_for_update().get(pk=target)
          holding.set()
          release.wait(15)
          product.price = Decimal('900')
          product.price_pending = False
          product.save(update_fields=['price', 'price_pending', 'updated_at'])
        results['editor'] = 'ok'
      finally:
        connection.close()

    def loader():
      try:
        results['loader'] = sh_prices.run(business=self.business, path=path, apply=True, simulation_id=simulation.pk, user=self.user)
      except Exception as exc:  # noqa: BLE001
        results['loader'] = exc
      finally:
        connection.close()

    t1 = threading.Thread(target=editor)
    t1.start()
    self.assertTrue(holding.wait(15))
    t2 = threading.Thread(target=loader)
    t2.start()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
      with connection.cursor() as cursor:
        cursor.execute('SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND cardinality(pg_blocking_pids(pid)) > 0')
        if cursor.fetchone()[0]:
          break
      time.sleep(0.05)
    else:
      self.fail('La carga nunca esperó el lock del producto.')
    release.set()
    t1.join(20)
    t2.join(20)
    batch = results['loader']
    self.assertIsInstance(batch, ImportBatch, repr(results))
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertEqual({i['price'] for i in batch.issues if i['kind'] == 'blocking'}, {'conflict_manual'})
    product = Product.objects.get(pk=target)
    self.assertEqual(product.price, Decimal('900'))  # la edición concurrente no se pisó
    self.assertFalse(ProductPriceApproval.objects.filter(product_id=target).exists())
