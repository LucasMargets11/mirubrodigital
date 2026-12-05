"""
P13 — contención del importador XLSX anterior (Stock › Importar).

Run with: python manage.py test apps.inventory.tests.test_legacy_import_guard

Bloqueado en el servidor para negocios con catálogo SH trazado o con más de
una ubicación de stock: subida, vista previa y aplicación, incluido un job
preparado antes de la restricción. El rechazo no escribe nada. Los demás
negocios conservan el comportamiento. Datos ficticios.
"""
import io
import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from openpyxl import Workbook
from rest_framework.test import APITestCase

from apps.accounts.models import Membership
from apps.business.models import Business, Subscription
from apps.catalog.models import Product
from apps.imports.models import ExternalSourceRecord, ImportBatch
from apps.inventory.import_guard import LEGACY_XLSX_IMPORT_BLOCKED
from apps.inventory.importer import LegacyImportBlocked, apply_inventory_import
from apps.inventory.models import InventoryImportJob, ProductStock, StockLocation, StockMovement
from apps.inventory.services import get_primary_stock_location

BASE = '/api/v1/inventory/imports/'


def _xlsx(rows):
  workbook = Workbook()
  sheet = workbook.active
  sheet.append(['Nombre', 'SKU', 'Precio', 'Stock'])
  for row in rows:
    sheet.append(row)
  buffer = io.BytesIO()
  workbook.save(buffer)
  buffer.seek(0)
  buffer.name = 'stock-ficticio.xlsx'
  return buffer


class LegacyImportGuardTests(APITestCase):

  def setUp(self):
    self.business = Business.objects.create(name=f'Pinturería ficticia P13 {uuid.uuid4().hex[:6]}')
    Subscription.objects.create(business=self.business, plan='pro', status='active')
    self.local = get_primary_stock_location(self.business)
    self.product = Product.objects.create(business=self.business, name='Látex ficticio 20 L', sku='LAT-20', price=Decimal('100'))
    user = get_user_model().objects.create_user(username=f'p13-{uuid.uuid4().hex[:8]}', password='x')
    Membership.objects.create(user=user, business=self.business, role='owner')
    self.client.force_authenticate(user=user)
    self.client.cookies['bid'] = str(self.business.id)

  # -- condiciones --------------------------------------------------------

  def _trace_sh_catalog(self):
    batch = ImportBatch.objects.create(
      business=self.business, system='sh', source_db='local', stage='catalog',
      file_name='local.sqlite', file_sha256='0' * 64, mode=ImportBatch.Mode.APPLY,
    )
    ExternalSourceRecord.objects.create(
      business=self.business, system='sh', source_db='local', entity=ExternalSourceRecord.Entity.PRODUCT,
      source_id='1', source_code='LAT-20', content_sha256='0' * 64, product=self.product, first_batch=batch,
    )

  def _add_depot(self, active=True):
    return StockLocation.objects.create(business=self.business, name='Depósito', is_active=active)

  # -- utilidades ---------------------------------------------------------

  def _state(self):
    return {
      'jobs': sorted(InventoryImportJob.objects.filter(business=self.business).values_list('id', 'status', 'updated_at', 'created_count', 'adjusted_count')),
      'products': sorted(Product.objects.filter(business=self.business).values_list('id', 'name', 'sku', 'price', 'cost', 'updated_at')),
      'stocks': sorted(ProductStock.objects.filter(business=self.business).values_list('id', 'location_id', 'quantity', 'updated_at')),
      'movements': StockMovement.objects.filter(business=self.business).count(),
    }

  def _upload(self, rows=(('Látex ficticio 20 L', 'LAT-20', 250, 7), ('Rodillo ficticio', 'ROD-1', 50, 3))):
    return self.client.post(BASE, {'file': _xlsx(rows)}, format='multipart')

  def _assert_blocked(self, response, reasons):
    self.assertEqual(response.status_code, 409, response.data)
    self.assertEqual(response.data['code'], LEGACY_XLSX_IMPORT_BLOCKED)
    self.assertIn('procedimiento por ubicación y catálogo aprobado', response.data['detail'])
    self.assertEqual([r['code'] for r in response.data['reasons']], reasons)

  # -- 1. catálogo SH y una sola ubicación --------------------------------

  def test_sh_catalog_with_a_single_location_is_blocked_without_writes(self):
    self._trace_sh_catalog()
    before = self._state()
    availability = self.client.get(f'{BASE}availability/')
    self.assertEqual(availability.status_code, 200)
    self.assertFalse(availability.data['available'])
    self.assertEqual([r['code'] for r in availability.data['reasons']], ['sh_catalog'])
    self._assert_blocked(self._upload(), ['sh_catalog'])
    self.assertEqual(self._state(), before)  # ni job, ni producto, ni stock

  # -- 2. sin SH y varias ubicaciones -------------------------------------

  def test_several_locations_without_sh_is_blocked_without_writes(self):
    self._add_depot()
    before = self._state()
    self._assert_blocked(self._upload(), ['multiple_locations'])
    self.assertEqual(self._state(), before)

  def test_an_inactive_second_location_also_blocks(self):
    # Se puede reactivar: el importador seguiría sin poder elegir destino.
    self._add_depot(active=False)
    self._assert_blocked(self._upload(), ['multiple_locations'])

  def test_both_reasons_are_reported(self):
    self._trace_sh_catalog()
    self._add_depot()
    self._assert_blocked(self._upload(), ['sh_catalog', 'multiple_locations'])

  # -- 3. sin SH y una ubicación: comportamiento actual -------------------

  def test_single_location_without_sh_keeps_the_current_flow(self):
    self.assertTrue(self.client.get(f'{BASE}availability/').data['available'])
    upload = self._upload()
    self.assertEqual(upload.status_code, 201, upload.data)
    preview = self.client.post(f'{BASE}{upload.data["id"]}/preview/')
    self.assertEqual(preview.status_code, 200, preview.data)
    applied = self.client.post(f'{BASE}{upload.data["id"]}/apply/')
    self.assertEqual(applied.status_code, 200, applied.data)
    self.assertEqual(applied.data['status'], 'done')
    self.product.refresh_from_db()
    self.assertEqual(self.product.price, Decimal('250.00'))  # el importador actualiza por SKU, como antes
    self.assertTrue(Product.objects.filter(business=self.business, sku='ROD-1').exists())
    self.assertEqual(ProductStock.objects.get(product=self.product, location=self.local).quantity, Decimal('7.00'))

  # -- 4. job preparado antes de la restricción ---------------------------

  def test_job_prepared_before_the_restriction_cannot_be_previewed_or_applied(self):
    for label, restrict, reasons in (
      ('depósito nuevo', self._add_depot, ['multiple_locations']),
      ('catálogo SH', self._trace_sh_catalog, ['sh_catalog']),
    ):
      with self.subTest(label):
        StockLocation.objects.filter(business=self.business, is_primary=False).delete()
        ExternalSourceRecord.objects.filter(business=self.business).delete()
        upload = self._upload()
        self.assertEqual(upload.status_code, 201, upload.data)
        job_id = upload.data['id']
        restrict()
        before = self._state()
        self._assert_blocked(self.client.post(f'{BASE}{job_id}/preview/'), reasons)
        self._assert_blocked(self.client.post(f'{BASE}{job_id}/apply/'), reasons)
        self.assertEqual(self._state(), before)
        job = InventoryImportJob.objects.get(pk=job_id)
        self.assertEqual(job.status, InventoryImportJob.Status.PENDING)  # el job no se toca
        # Consultar el job sigue permitido (historial, solo lectura).
        self.assertEqual(self.client.get(f'{BASE}{job_id}/').status_code, 200)

  # -- 5. llamada directa al servicio -------------------------------------

  def test_direct_service_call_is_rejected_before_any_write(self):
    upload = self._upload()
    job = InventoryImportJob.objects.get(pk=upload.data['id'])
    self._add_depot()
    before = self._state()
    with self.assertRaises(LegacyImportBlocked) as ctx:
      apply_inventory_import(job, business=self.business, user=None)
    self.assertEqual(ctx.exception.reasons, ['multiple_locations'])
    self.assertEqual(self._state(), before)

  def test_other_businesses_are_not_affected(self):
    self._trace_sh_catalog()
    other = Business.objects.create(name=f'Otro negocio ficticio {uuid.uuid4().hex[:6]}')
    Subscription.objects.create(business=other, plan='pro', status='active')
    user = get_user_model().objects.create_user(username=f'p13-other-{uuid.uuid4().hex[:8]}', password='x')
    Membership.objects.create(user=user, business=other, role='owner')
    self.client.force_authenticate(user=user)
    self.client.cookies['bid'] = str(other.id)
    self.assertTrue(self.client.get(f'{BASE}availability/').data['available'])
    self.assertEqual(self._upload().status_code, 201)
