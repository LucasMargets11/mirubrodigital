"""
IMP-3 — correspondencia aprobada y apertura de existencias por ubicación.

Run with: python manage.py test apps.imports.tests.test_sh_stock_opening

Archivos CSV ficticios con el formato definitivo (contrato §18). Cubre el
circuito Local 3 + Depósito 10 → traslado → venta, la repetición, los estados
de fila (cero contado, sin contar, ausente, fracción, retenidas), los
bloqueantes, la reversión ante un error intermedio y, en PostgreSQL, la
carrera contra un movimiento de stock. Ningún dato real.
"""
import shutil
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

from apps.business.models import Business, CommercialSettings, Subscription
from apps.catalog.models import Product
from apps.imports import sh_stock
from apps.imports.models import ExternalSourceRecord, ImportBatch, StockCorrespondence, StockOpening
from apps.inventory import services as inventory_services
from apps.inventory.models import ProductStock, StockLocation, StockMovement
from apps.inventory.services import confirm_stock_transfer, ensure_stock_record, get_primary_stock_location, register_stock_movement
from apps.sales.serializers import SaleCreateSerializer

CUT = '2026-11-15T20:00:00-03:00'
APPROVED = '2026-11-16T09:30:00-03:00'


def _csv(path: Path, header: dict, columns: list, rows: list) -> Path:
  lines = [f'# {key}: {value}' for key, value in header.items()]
  lines.append(','.join(columns))
  lines += [','.join(row) for row in rows]
  path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
  return path


class _Fixture:
  """Negocio ficticio con Local (principal), Depósito y cinco fichas del catálogo IMP-1."""

  def make(self):
    suffix = uuid.uuid4().hex[:6]
    self.tmp = Path(tempfile.mkdtemp(prefix='imp3-'))
    self.business = Business.objects.create(name=f'Pinturería ficticia IMP3 {suffix}')
    Subscription.objects.create(business=self.business, plan='pro', status='active')
    commercial = CommercialSettings.objects.for_business(self.business)
    commercial.block_sales_if_no_open_cash_session = False
    commercial.allow_sell_without_stock = False
    commercial.save()
    self.user = get_user_model().objects.create_user(username=f'imp3-{suffix}', password='x')
    self.local = get_primary_stock_location(self.business)
    self.depot = StockLocation.objects.create(business=self.business, name='Depósito')
    batch = ImportBatch.objects.create(
      business=self.business, system='sh', source_db='local', stage='catalog', file_name='local.sqlite',
      file_sha256='0' * 64, mode=ImportBatch.Mode.APPLY, status=ImportBatch.Status.APPLIED,
    )
    # P: habilitado con precio aprobado (para vender). El resto, inactivo y
    # con precio pendiente, como los deja IMP-1.
    specs = [
      ('101', 'LAT-20', 'Látex ficticio 20 L', True),
      ('102', 'ROD-1', 'Rodillo ficticio', False),
      ('103', 'CINTA-1', 'Cinta ficticia por metro', False),
      ('104', 'COL-1', 'Colorante ficticio', False),
      ('105', 'LIJA-1', 'Lija ficticia', False),
    ]
    self.products = {}
    for source_id, sku, name, sellable in specs:
      product = Product.objects.create(
        business=self.business, name=name, sku=sku, is_active=sellable,
        price=Decimal('2500') if sellable else Decimal('0'), price_pending=not sellable, cost_pending=True,
      )
      ExternalSourceRecord.objects.create(
        business=self.business, system='sh', source_db='local', entity=ExternalSourceRecord.Entity.PRODUCT,
        source_id=source_id, source_code=sku, content_sha256='0' * 64, product=product, first_batch=batch,
      )
      self.products[sku] = product
    self.P = self.products['LAT-20']

  # -- archivos -----------------------------------------------------------

  def correspondence(self, rows, *, location=None, origin=None, name=None, **header):
    location = location or self.local
    origin = origin or ('local' if location.is_primary else 'deposito')
    meta = {
      'formato': sh_stock.FORMAT_CORRESPONDENCE, 'sistema': 'sh', 'origen': origin,
      'ubicacion_id': str(location.pk), 'ubicacion': location.name,
      'aprobado_por': 'Encargado ficticio', 'aprobado_el': APPROVED,
    }
    meta.update(header)
    return _csv(self.tmp / (name or f'corr-{uuid.uuid4().hex[:6]}.csv'), meta, sh_stock.CORRESPONDENCE_COLUMNS, rows)

  def opening(self, rows, *, location=None, origin=None, cut=CUT, name=None, **header):
    location = location or self.local
    origin = origin or ('local' if location.is_primary else 'deposito')
    meta = {
      'formato': sh_stock.FORMAT_OPENING, 'sistema': 'sh', 'origen': origin,
      'ubicacion_id': str(location.pk), 'ubicacion': location.name, 'corte': cut, 'aprobado_por': 'Encargado ficticio', 'aprobado_el': APPROVED,
    }
    meta.update(header)
    return _csv(self.tmp / (name or f'apertura-{uuid.uuid4().hex[:6]}.csv'), meta, sh_stock.OPENING_COLUMNS, rows)

  LOCAL_CORRESPONDENCE = [
    ['101', 'LAT-20', '101', 'unidad'],
    ['102', 'ROD-1', '102', 'unidad'],
    ['103', 'CINTA-1', '103', 'metro'],
    ['104', 'COL-1', '104', 'mililitro'],
    ['105', 'LIJA-1', '105', 'unidad'],
  ]
  # En el Depósito, el artículo 9001 tiene el mismo SKU que el 101 del Local:
  # la correspondencia lo declara. El 9002 comparte SKU con ROD-1 pero no se
  # declara: nunca se vincula por SKU.
  DEPOT_CORRESPONDENCE = [['9001', 'LAT-20', '101', 'unidad']]

  def approve_correspondence(self):
    for location, rows in ((self.local, self.LOCAL_CORRESPONDENCE), (self.depot, self.DEPOT_CORRESPONDENCE)):
      batch = sh_stock.run_correspondence(business=self.business, path=self.correspondence(rows, location=location), apply=True)
      assert batch.status == ImportBatch.Status.APPLIED, (batch.status, batch.error_message, batch.issues)

  # -- estado -------------------------------------------------------------

  def qty(self, product, location):
    stock = ProductStock.objects.filter(product=product, location=location).first()
    return None if stock is None else stock.quantity

  def snapshot(self):
    return {
      'stocks': sorted(ProductStock.objects.filter(business=self.business).values_list('product_id', 'location_id', 'quantity', 'reserved_quantity')),
      'movements': StockMovement.objects.filter(business=self.business).count(),
      'openings': StockOpening.objects.filter(business=self.business).count(),
      'products': sorted(Product.objects.filter(business=self.business).values_list('id', 'is_active', 'price', 'cost', 'price_pending', 'updated_at')),
    }


class StockOpeningTests(_Fixture, TestCase):

  def setUp(self):
    self.make()
    self.addCleanup(shutil.rmtree, self.tmp, True)

  def _open(self, rows, **kwargs):
    return sh_stock.run_opening(business=self.business, path=self.opening(rows, **kwargs), apply=True)

  def _statuses(self, batch):
    return {issue['source_id']: issue['status'] for issue in batch.issues}

  # -- circuito completo ---------------------------------------------------

  def test_local_3_and_depot_10_then_repeat_transfer_and_sale(self):
    self.approve_correspondence()
    products_before = self.snapshot()['products']

    local = self._open([['101', 'LAT-20', '3', 'unidad', 'contado', '']], name='local.csv')
    depot = self._open([['9001', 'LAT-20', '10', 'unidad', 'contado', 'estante B']], location=self.depot, name='deposito.csv')
    # El Local abrió 1 de sus 5 productos: aplicado, pero parcial. El Depósito, completo.
    self.assertEqual((local.status, depot.status), (ImportBatch.Status.APPLIED_PARTIAL, ImportBatch.Status.APPLIED))
    self.assertEqual((local.summary['complete'], local.summary['products_without_opening']), (False, 4))
    self.assertTrue(depot.summary['complete'])
    self.assertEqual((self.qty(self.P, self.local), self.qty(self.P, self.depot)), (Decimal('3'), Decimal('10')))
    self.assertEqual(sum(ProductStock.objects.filter(product=self.P).values_list('quantity', flat=True)), Decimal('13'))

    movements = StockMovement.objects.filter(product=self.P).order_by('location__is_primary')
    self.assertEqual([(m.movement_type, m.quantity, m.reason) for m in movements],
                     [('IN', Decimal('10'), 'stock_opening'), ('IN', Decimal('3'), 'stock_opening')])
    opening = StockOpening.objects.get(product=self.P, location=self.depot)
    self.assertEqual(opening.movement.location, self.depot)
    self.assertEqual(opening.cutoff_at.isoformat(), '2026-11-15T23:00:00+00:00')
    self.assertEqual(depot.cutoff_text, CUT)
    self.assertEqual(depot.declared_approval['declared_by'], 'Encargado ficticio')
    self.assertFalse(depot.declared_approval['verified_by_system'])
    # Sin retrofechar: el movimiento lleva la fecha real de carga, el corte va en la traza.
    self.assertGreater(opening.movement.created_at, opening.cutoff_at)
    self.assertEqual(opening.movement.metadata['cutoff_at'], opening.cutoff_at.isoformat())

    # Repetición con otro nombre de archivo y otro lote: sin movimientos nuevos.
    count = StockMovement.objects.filter(business=self.business).count()
    again = self._open([['101', 'LAT-20', '3', 'unidad', 'contado', '']], name='local-copia.csv')
    self.assertEqual(again.status, ImportBatch.Status.NO_CHANGES)
    self.assertEqual(again.counts, {'noop': 1, 'absent': 4})
    self.assertEqual(StockMovement.objects.filter(business=self.business).count(), count)
    self.assertEqual(sum(ProductStock.objects.filter(product=self.P).values_list('quantity', flat=True)), Decimal('13'))

    # Traslado de 2 del Depósito al Local.
    confirm_stock_transfer(
      business=self.business, origin_location=self.depot, destination_location=self.local,
      lines=[{'product_id': str(self.P.pk), 'quantity': '2'}], idempotency_key='imp3-traslado', created_by=self.user,
    )
    self.assertEqual((self.qty(self.P, self.local), self.qty(self.P, self.depot)), (Decimal('5'), Decimal('8')))

    # Venta de 1 desde el Local (el POS descuenta de la principal).
    serializer = SaleCreateSerializer(
      data={'items': [{'product_id': str(self.P.pk), 'quantity': '1'}]},
      context={'business': self.business, 'request': SimpleNamespace(user=self.user)},
    )
    serializer.is_valid(raise_exception=True)
    serializer.save()
    self.assertEqual((self.qty(self.P, self.local), self.qty(self.P, self.depot)), (Decimal('4'), Decimal('8')))

    # Repetir la apertura con el inventario ya operando sigue sin escribir.
    again = self._open([['9001', 'LAT-20', '10', 'unidad', 'contado', 'estante B']], location=self.depot)
    self.assertEqual(again.status, ImportBatch.Status.NO_CHANGES)
    self.assertEqual(self.qty(self.P, self.depot), Decimal('8'))
    # La apertura no tocó productos: ni activación, ni precios, ni costos.
    self.assertEqual(self.snapshot()['products'], products_before)

  # -- estados de fila -----------------------------------------------------

  def test_zero_not_counted_absent_fraction_and_held_rows(self):
    self.approve_correspondence()
    batch = self._open([
      ['101', 'LAT-20', '0', 'unidad', 'contado', 'cero confirmado'],
      ['102', 'ROD-1', '', 'unidad', 'sin_contar', ''],
      ['103', 'CINTA-1', '41.5', 'metro', 'contado', ''],
      ['104', 'COL-1', '250', 'litros', 'contado', ''],     # código desconocido
      ['105', 'LIJA-1', '7', 'kilogramo', 'contado', ''],   # válida pero distinta de la aprobada
      ['9002', 'ROD-1', '4', 'unidad', 'contado', ''],      # sin correspondencia en el Local
    ])
    self.assertEqual(batch.status, ImportBatch.Status.APPLIED_PARTIAL, batch.error_message)
    self.assertEqual(batch.counts, {
      'open_zero': 1, 'not_counted': 1, 'open': 1, 'unit_unknown': 1, 'unit_mismatch': 1, 'unmatched': 1,
    })
    kinds = {i['source_id']: i['kind'] for i in batch.issues}
    self.assertEqual(kinds, {'102': 'info', '104': 'held', '105': 'held', '9002': 'held'})

    # Cero contado: evidencia de apertura y saldo en 0, sin movimiento IN de 0.
    zero = StockOpening.objects.get(product=self.P, location=self.local)
    self.assertEqual((zero.quantity, zero.movement), (Decimal('0'), None))
    self.assertEqual(self.qty(self.P, self.local), Decimal('0'))
    self.assertFalse(StockMovement.objects.filter(product=self.P).exists())
    # Sin contar y retenidas: sin saldo, sin movimiento y sin apertura (no equivalen a 0).
    for sku in ('ROD-1', 'COL-1', 'LIJA-1'):
      product = self.products[sku]
      self.assertIsNone(self.qty(product, self.local), sku)
      self.assertFalse(StockOpening.objects.filter(product=product).exists(), sku)
    # Fracción válida, exacta.
    self.assertEqual(self.qty(self.products['CINTA-1'], self.local), Decimal('41.50'))

  def test_partial_and_complete_coverage_is_explicit(self):
    self.approve_correspondence()
    partial = self._open([
      ['101', 'LAT-20', '3', 'unidad', 'contado', ''],
      ['102', 'ROD-1', '0', 'unidad', 'contado', ''],
      ['103', 'CINTA-1', '', 'metro', 'sin_contar', ''],
      ['104', 'COL-1', '250', 'litros', 'contado', ''],
    ])
    self.assertEqual(partial.status, ImportBatch.Status.APPLIED_PARTIAL)
    self.assertEqual(partial.summary, {
      'rows': 4, 'opened_rows': 2, 'opened_zero_rows': 1, 'already_opened_rows': 0, 'held_rows': 1,
      'not_counted_rows': 1, 'blocking_rows': 0, 'absent_products': 1, 'location_products': 5,
      'products_with_opening': 2, 'products_without_opening': 3, 'complete': False,
    })
    out = StringIO()
    call_command('import_sh_stock', 'apertura', '--business', self.business.slug, '--file',
                 str(self.opening([['105', 'LIJA-1', '6', 'unidad', 'contado', '']])), stdout=out)
    self.assertIn('Cobertura de la ubicación: PARCIAL', out.getvalue())
    # Completar los tres que faltan deja la ubicación completa.
    rest = self._open([
      ['103', 'CINTA-1', '2.5', 'metro', 'contado', ''],
      ['104', 'COL-1', '250', 'mililitro', 'contado', ''],
      ['105', 'LIJA-1', '6', 'unidad', 'contado', ''],
    ])
    self.assertEqual(rest.status, ImportBatch.Status.APPLIED)
    self.assertEqual((rest.summary['products_with_opening'], rest.summary['complete']), (5, True))

  def test_renamed_location_keeps_its_correspondence_and_opening(self):
    self.approve_correspondence()
    path = self.opening([['9001', 'LAT-20', '10', 'unidad', 'contado', '']], location=self.depot)
    self.assertEqual(sh_stock.run_opening(business=self.business, path=path, apply=True).status, ImportBatch.Status.APPLIED)
    inventory_services.rename_stock_location(business=self.business, location_id=self.depot.pk, name='Depósito central')
    # Mismo archivo (con el nombre anterior): se resuelve por id, no abre de nuevo.
    again = sh_stock.run_opening(business=self.business, path=path, apply=True)
    self.assertEqual(again.status, ImportBatch.Status.NO_CHANGES)
    self.assertIn('location_name_differs', {i['status'] for i in again.issues})
    self.depot.refresh_from_db()
    other = self._open([['9001', 'LAT-20', '7', 'unidad', 'contado', '']], location=self.depot)
    self.assertEqual(self._statuses(other)['9001'], 'conflict_opening')
    self.assertEqual(self.qty(self.P, self.depot), Decimal('10'))
    self.assertEqual(StockOpening.objects.filter(product=self.P, location=self.depot).count(), 1)
    # Una nueva ubicación con el nombre anterior no hereda nada.
    impostor = StockLocation.objects.create(business=self.business, name='Depósito')
    batch = self._open([['9001', 'LAT-20', '10', 'unidad', 'contado', '']], location=impostor)
    self.assertEqual(batch.counts, {'unmatched': 1})
    self.assertIsNone(self.qty(self.P, impostor))

  def test_product_absent_from_the_file_has_no_data(self):
    self.approve_correspondence()
    batch = self._open([['101', 'LAT-20', '3', 'unidad', 'contado', '']])
    self.assertEqual(batch.counts, {'open': 1, 'absent': 4})
    for sku in ('ROD-1', 'CINTA-1', 'COL-1', 'LIJA-1'):
      self.assertIsNone(self.qty(self.products[sku], self.local))

  def test_invalid_quantities_block_the_whole_file(self):
    self.approve_correspondence()
    for text in ('1.234', '-1', '"1,5"', '1e3', ' 3', '', '10000000000', 'tres'):
      with self.subTest(text):
        before = self.snapshot()
        batch = self._open([
          ['101', 'LAT-20', '3', 'unidad', 'contado', ''],
          ['103', 'CINTA-1', text, 'metro', 'contado', ''],
        ])
        self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
        self.assertEqual(self._statuses(batch)['103'], 'error')
        self.assertEqual(self.snapshot(), before)  # tampoco cargó la fila válida
    self.assertEqual(sh_stock.parse_quantity('1.230'), (Decimal('1.23'), ''))  # exacta: no hay redondeo
    self.assertEqual(sh_stock.parse_quantity('9999999999.99')[0], Decimal('9999999999.99'))

  def test_foreign_or_inactive_location_is_rejected(self):
    self.approve_correspondence()
    other = Business.objects.create(name='Otro negocio ficticio')
    foreign = StockLocation.objects.create(business=other, name='Depósito externo')
    rows = [['9001', 'LAT-20', '10', 'unidad', 'contado', '']]
    batch = self._open(rows, location=foreign, origin='deposito')
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertIn('no existe en este negocio', batch.error_message)

    self.depot.is_active = False
    self.depot.save(update_fields=['is_active'])
    before = self.snapshot()
    batch = self._open(rows, location=self.depot)
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertIn('inactiva', batch.error_message)
    self.assertEqual(self.snapshot(), before)

  def test_sku_alone_never_links_a_depot_article(self):
    # Sin correspondencia aprobada del Depósito, el mismo SKU no alcanza.
    sh_stock.run_correspondence(business=self.business, path=self.correspondence(self.LOCAL_CORRESPONDENCE), apply=True)
    batch = self._open([['9001', 'LAT-20', '10', 'unidad', 'contado', '']], location=self.depot)
    self.assertEqual(batch.counts, {'unmatched': 1})
    self.assertEqual(batch.status, ImportBatch.Status.NO_CHANGES)
    self.assertIsNone(self.qty(self.P, self.depot))

  def test_second_opening_with_other_file_or_quantity(self):
    self.approve_correspondence()
    self._open([['101', 'LAT-20', '3', 'unidad', 'contado', '']], name='a.csv')
    before = self.snapshot()
    for label, rows, cut in (
      ('otra cantidad', [['101', 'LAT-20', '4', 'unidad', 'contado', '']], CUT),
      ('otro corte', [['101', 'LAT-20', '3', 'unidad', 'contado', '']], '2026-11-14T20:00:00-03:00'),
    ):
      with self.subTest(label):
        batch = self._open(rows, cut=cut, name='b.csv')
        self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
        self.assertEqual(self._statuses(batch)['101'], 'conflict_opening')
        self.assertEqual(self.snapshot(), before)
    # Mismo contenido, mismo corte expresado en otra zona horaria: es la misma apertura.
    batch = self._open([['101', 'LAT-20', '3', 'unidad', 'contado', '']], cut='2026-11-15T23:00:00+00:00', name='c.csv')
    self.assertEqual(batch.status, ImportBatch.Status.NO_CHANGES)

  def test_opening_never_overwrites_an_operating_inventory(self):
    self.approve_correspondence()
    register_stock_movement(
      business=self.business, product=self.P, movement_type='IN', quantity=Decimal('2'), location=self.local,
    )
    stock = ensure_stock_record(self.business, self.products['ROD-1'], location=self.local)
    stock.reserved_quantity = Decimal('1')
    stock.save(update_fields=['reserved_quantity'])
    # Movimiento y luego vuelta a 0 físico: el saldo está en 0, pero hay historia.
    register_stock_movement(business=self.business, product=self.products['LIJA-1'], movement_type='IN', quantity=Decimal('1'), location=self.local)
    register_stock_movement(business=self.business, product=self.products['LIJA-1'], movement_type='OUT', quantity=Decimal('1'), location=self.local)
    before = self.snapshot()
    batch = self._open([
      ['101', 'LAT-20', '3', 'unidad', 'contado', ''],
      ['102', 'ROD-1', '3', 'unidad', 'contado', ''],
      ['105', 'LIJA-1', '3', 'unidad', 'contado', ''],
    ])
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
    self.assertEqual(self._statuses(batch), {'101': 'stock_not_empty', '102': 'stock_not_empty', '105': 'prior_movements', '103': 'absent', '104': 'absent'})
    issue = next(i for i in batch.issues if i['source_id'] == '105')
    self.assertEqual([m['after_cutoff'] for m in issue['movements']], [True, True])
    self.assertEqual(self.snapshot(), before)

  def test_intermediate_error_rolls_back_everything(self):
    self.approve_correspondence()
    before = self.snapshot()
    real = inventory_services.register_stock_movement
    calls = []

    def flaky(**kwargs):
      calls.append(kwargs['product'].sku)
      if len(calls) == 2:
        raise RuntimeError('falla simulada en la segunda apertura')
      return real(**kwargs)

    path = self.opening([
      ['101', 'LAT-20', '3', 'unidad', 'contado', ''],
      ['102', 'ROD-1', '0', 'unidad', 'contado', ''],
      ['103', 'CINTA-1', '2.5', 'metro', 'contado', ''],
      ['105', 'LIJA-1', '6', 'unidad', 'contado', ''],
    ])
    with patch.object(inventory_services, 'register_stock_movement', side_effect=flaky):
      with self.assertRaises(RuntimeError):
        sh_stock.run_opening(business=self.business, path=path, apply=True)
    self.assertEqual(len(calls), 2)
    self.assertEqual(self.snapshot(), before)  # ni saldos creados, ni movimientos, ni aperturas
    failed = ImportBatch.objects.filter(business=self.business, stage='stock_opening').latest('started_at')
    self.assertEqual(failed.status, ImportBatch.Status.FAILED)
    # El reintento aplica todo.
    retry = sh_stock.run_opening(business=self.business, path=path, apply=True)
    self.assertEqual(retry.counts, {'open': 3, 'open_zero': 1, 'absent': 1})

  def test_simulation_writes_nothing_and_header_is_strict(self):
    self.approve_correspondence()
    before = self.snapshot()
    rows = [['101', 'LAT-20', '3', 'unidad', 'contado', '']]
    simulated = sh_stock.run_opening(business=self.business, path=self.opening(rows), apply=False)
    self.assertEqual((simulated.status, simulated.counts), (ImportBatch.Status.SIMULATED, {'open': 1, 'absent': 4}))
    self.assertEqual(self.snapshot(), before)
    for label, kwargs, message in (
      ('corte sin zona', {'cut': '2026-11-15T20:00:00'}, 'zona horaria'),
      ('corte futuro', {'cut': '2999-01-01T00:00:00-03:00'}, 'posterior'),
      ('sin aprobación', {'aprobado_por': ''}, 'aprobado_por'),
      ('origen equivocado', {'origin': 'deposito'}, 'otro origen'),
      ('otro formato', {'formato': 'otro'}, 'formato'),
      ('sin identificador de ubicación', {'ubicacion_id': ''}, 'ubicacion_id'),
      ('identificador inválido', {'ubicacion_id': 'Local'}, 'identificador válido'),
    ):
      with self.subTest(label):
        batch = sh_stock.run_opening(business=self.business, path=self.opening(rows, **kwargs), apply=True)
        self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
        self.assertIn(message, batch.error_message)
        self.assertEqual(self.snapshot(), before)

  def test_command_simulates_by_default_and_checks_the_database(self):
    self.approve_correspondence()
    path = self.opening([['101', 'LAT-20', '3', 'unidad', 'contado', '']])
    before = self.snapshot()
    out = StringIO()
    call_command('import_sh_stock', 'apertura', '--business', self.business.slug, '--file', str(path), stdout=out)
    self.assertIn('simulación', out.getvalue())
    self.assertIn('no verificada', out.getvalue())
    self.assertEqual(self.snapshot(), before)
    with self.assertRaises(CommandError):
      call_command('import_sh_stock', 'apertura', '--business', self.business.slug, '--file', str(path),
                   '--apply', '--confirm-database', 'otra_base', stdout=StringIO())
    self.assertEqual(self.snapshot(), before)
    call_command('import_sh_stock', 'apertura', '--business', self.business.slug, '--file', str(path),
                 '--apply', '--confirm-database', connection.settings_dict['NAME'], stdout=StringIO())
    self.assertEqual(self.qty(self.P, self.local), Decimal('3'))


class StockUnitAcrossLocationsTests(_Fixture, TestCase):
  """Un producto tiene una sola unidad aprobada en todas sus ubicaciones.

  Los traslados mueven la misma cantidad del mismo producto sin convertir
  (confirm_stock_transfer): unidades distintas entre ubicaciones mezclarían
  cantidades incompatibles.
  """

  def setUp(self):
    self.make()
    self.addCleanup(shutil.rmtree, self.tmp, True)

  def test_a_product_has_one_unit_across_locations_in_any_order(self):
    showroom = StockLocation.objects.create(business=self.business, name='Exhibición')
    first = sh_stock.run_correspondence(
      business=self.business, path=self.correspondence([['9001', 'LAT-20', '101', 'litro']], location=self.depot), apply=True,
    )
    self.assertEqual(first.status, ImportBatch.Status.APPLIED)
    for location, origin, rows in (
      (self.local, 'local', [['101', 'LAT-20', '101', 'unidad']]),
      (showroom, 'deposito', [['501', 'LAT-20', '101', 'kilogramo']]),
    ):
      with self.subTest(location.name):
        batch = sh_stock.run_correspondence(
          business=self.business, path=self.correspondence(rows, location=location, origin=origin), apply=True,
        )
        self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
        self.assertEqual({i['status'] for i in batch.issues}, {'conflict_unit'})
    same = sh_stock.run_correspondence(
      business=self.business, path=self.correspondence([['101', 'LAT-20', '101', 'litro']]), apply=True,
    )
    self.assertEqual(same.status, ImportBatch.Status.APPLIED)
    self.assertEqual(set(StockCorrespondence.objects.filter(product=self.P).values_list('unit', flat=True)), {'litro'})


class StockCorrespondenceTests(_Fixture, TestCase):

  def setUp(self):
    self.make()
    self.addCleanup(shutil.rmtree, self.tmp, True)

  def _run(self, rows, apply=True, **kwargs):
    return sh_stock.run_correspondence(business=self.business, path=self.correspondence(rows, **kwargs), apply=apply)

  def test_rules_and_repetition(self):
    first = self._run(self.LOCAL_CORRESPONDENCE)
    self.assertEqual(first.status, ImportBatch.Status.APPLIED)
    self.assertEqual(StockCorrespondence.objects.filter(location=self.local).count(), 5)
    self.assertEqual(self._run(self.LOCAL_CORRESPONDENCE).status, ImportBatch.Status.NO_CHANGES)

    cases = (
      ('Local con otro id', [['999', 'LAT-20', '101', 'unidad']], {}, 'error'),
      ('unidad cambiada', [['101', 'LAT-20', '101', 'litro']], {}, 'changed'),
      ('ficha inexistente', [['9009', 'X', '777', 'unidad']], {'location': self.depot}, 'unmatched_catalog'),
      ('unidad no aprobable', [['9001', 'LAT-20', '101', 'litros']], {'location': self.depot}, 'error'),
      ('unidad distinta entre ubicaciones', [['9001', 'LAT-20', '101', 'litro']], {'location': self.depot}, 'conflict_unit'),
      ('dos artículos, un producto', [['9001', 'LAT-20', '101', 'unidad'], ['9002', 'LAT-20B', '101', 'unidad']], {'location': self.depot}, 'error'),
    )
    for label, rows, kwargs, status in cases:
      with self.subTest(label):
        count = StockCorrespondence.objects.count()
        batch = self._run(rows, **kwargs)
        self.assertEqual(batch.status, ImportBatch.Status.REJECTED)
        self.assertIn(status, {i['status'] for i in batch.issues})
        self.assertEqual(StockCorrespondence.objects.count(), count)

    depot = self._run([['9001', 'LAT-20', '101', 'unidad']], location=self.depot)
    self.assertEqual(depot.status, ImportBatch.Status.APPLIED)
    taken = self._run([['9003', 'LAT-20-X', '101', 'unidad']], location=self.depot)
    self.assertEqual({i['status'] for i in taken.issues}, {'conflict_product'})


@skipUnless(connection.vendor == 'postgresql', 'Requiere PostgreSQL')
class StockOpeningRaceTests(_Fixture, TransactionTestCase):
  """Apertura frente a un movimiento de stock simultáneo sobre el mismo saldo."""

  def _fixture_teardown(self):
    # Mismo workaround que test_stock_writer_lock_order: el flush por TRUNCATE
    # falla contra tablas unmanaged de treasury. Cada prueba usa su propio
    # negocio ficticio.
    pass

  def setUp(self):
    self.make()
    self.addCleanup(shutil.rmtree, self.tmp, True)
    self.approve_correspondence()
    # Saldo previo en 0, sin movimientos: la apertura está permitida y el
    # otro escritor compite por el mismo lock de fila.
    ensure_stock_record(self.business, self.P, location=self.local)
    self.path = self.opening([['101', 'LAT-20', '3', 'unidad', 'contado', '']])

  def _in_thread(self, target, results, key):
    def run():
      try:
        results[key] = target()
      except Exception as exc:  # noqa: BLE001 - se informa en la aserción
        results[key] = exc
      finally:
        connection.close()
    thread = threading.Thread(target=run, name=key)
    thread.start()
    return thread

  def _wait_until_blocked(self):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
      with connection.cursor() as cursor:
        cursor.execute(
          'SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() '
          'AND cardinality(pg_blocking_pids(pid)) > 0'
        )
        if cursor.fetchone()[0]:
          return
      time.sleep(0.05)
    self.fail('El segundo escritor nunca quedó esperando el lock.')

  def _movement_in(self):
    register_stock_movement(
      business=self.business, product=Product.objects.get(pk=self.P.pk), movement_type='IN',
      quantity=Decimal('5'), location=StockLocation.objects.get(pk=self.local.pk), note='compra ficticia',
    )
    return 'ok'

  def test_opening_holds_the_lock_and_the_concurrent_movement_adds_on_top(self):
    locked, proceed = threading.Event(), threading.Event()
    real = inventory_services.lock_stock_records

    def pausing(business, pairs):
      result = real(business, pairs)
      if threading.current_thread().name == 'opening':
        locked.set()
        proceed.wait(15)
      return result

    results = {}
    with patch.object(inventory_services, 'lock_stock_records', side_effect=pausing):
      opening = self._in_thread(lambda: sh_stock.run_opening(business=self.business, path=self.path, apply=True), results, 'opening')
      self.assertTrue(locked.wait(15))
      writer = self._in_thread(self._movement_in, results, 'writer')
      self._wait_until_blocked()
      proceed.set()
      opening.join(20)
      writer.join(20)
    self.assertEqual(results['opening'].status, ImportBatch.Status.APPLIED_PARTIAL, results)
    self.assertEqual(results['writer'], 'ok')
    # 3 de apertura + 5 del movimiento: nada se sobrescribió.
    self.assertEqual(self.qty(self.P, self.local), Decimal('8'))
    self.assertEqual(sorted(StockMovement.objects.filter(product=self.P).values_list('quantity', flat=True)), [Decimal('3'), Decimal('5')])

  def test_movement_committed_while_opening_waits_is_detected_inside_the_transaction(self):
    holding, release = threading.Event(), threading.Event()

    def writer():
      with transaction.atomic():
        ensure_stock_record(self.business, Product.objects.get(pk=self.P.pk), location=StockLocation.objects.get(pk=self.local.pk))
        holding.set()
        release.wait(15)
        return self._movement_in()

    results = {}
    writer_thread = self._in_thread(writer, results, 'writer')
    self.assertTrue(holding.wait(15))
    # La simulación previa ve el saldo en 0 y la apertura como posible…
    self.assertEqual(sh_stock.run_opening(business=self.business, path=self.path, apply=False).counts, {'open': 1, 'absent': 4})
    opening = self._in_thread(lambda: sh_stock.run_opening(business=self.business, path=self.path, apply=True), results, 'opening')
    self._wait_until_blocked()
    release.set()
    writer_thread.join(20)
    opening.join(20)
    # …pero la revalidación bajo el lock ve el movimiento confirmado y rechaza.
    batch = results['opening']
    self.assertIsInstance(batch, ImportBatch, repr(results))
    self.assertEqual(batch.status, ImportBatch.Status.REJECTED, results)
    self.assertEqual({i['status'] for i in batch.issues if i['kind'] == 'blocking'}, {'stock_not_empty'})
    self.assertEqual(self.qty(self.P, self.local), Decimal('5'))
    self.assertFalse(StockOpening.objects.filter(product=self.P).exists())
