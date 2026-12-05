"""IMP-1: trazabilidad de datos importados desde sistemas de origen (SH).

`ImportBatch` registra cada ejecución (simulación o aplicación) con la huella
del archivo y su resultado. `ExternalSourceRecord` vincula, por negocio, cada
registro de origen (sistema, base, entidad, id original) con lo creado en Mi
Rubro. Es la clave de idempotencia: repetir el mismo archivo no duplica ni
sobrescribe.
"""
import uuid

from django.conf import settings
from django.db import models


class ImportBatch(models.Model):
  class Mode(models.TextChoices):
    DRY_RUN = 'dry_run', 'Simulación'
    APPLY = 'apply', 'Aplicación'

  class Status(models.TextChoices):
    RUNNING = 'running', 'En curso'
    SIMULATED = 'simulated', 'Simulado'
    APPLIED = 'applied', 'Aplicado'
    NO_CHANGES = 'no_changes', 'Sin cambios'
    REJECTED = 'rejected', 'Rechazado'
    FAILED = 'failed', 'Fallido'
    # IMP-3: se escribió, pero la ubicación no quedó con todo su inventario
    # abierto (filas retenidas, sin contar o productos sin apertura).
    APPLIED_PARTIAL = 'applied_partial', 'Aplicado parcial'

  id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
  business = models.ForeignKey('business.Business', related_name='import_batches', on_delete=models.CASCADE)
  system = models.CharField(max_length=16)
  source_db = models.CharField(max_length=16)
  stage = models.CharField(max_length=32)
  file_name = models.CharField(max_length=255)
  file_sha256 = models.CharField(max_length=64)
  # Huella del contenido leído (filas de la tabla de la etapa), independiente
  # de cómo se re-empaquetó el archivo.
  content_sha256 = models.CharField(max_length=64, blank=True, default='')
  mode = models.CharField(max_length=16, choices=Mode.choices)
  status = models.CharField(max_length=16, choices=Status.choices, default=Status.RUNNING)
  row_count = models.PositiveIntegerField(default=0)
  counts = models.JSONField(default=dict, blank=True)
  issues = models.JSONField(default=list, blank=True)
  error_message = models.TextField(blank=True, default='')
  created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
  # IMP-3: un lote de existencias corresponde a una ubicación y (la apertura)
  # a un corte con zona horaria explícita. `cutoff_text` guarda el texto
  # exacto del archivo. `declared_approval` es lo que el archivo declara
  # (quién aprobó y cuándo): queda registrado tal cual, no es una
  # verificación hecha por el sistema.
  location = models.ForeignKey('inventory.StockLocation', null=True, blank=True, on_delete=models.PROTECT, related_name='import_batches')
  cutoff_at = models.DateTimeField(null=True, blank=True)
  cutoff_text = models.CharField(max_length=64, blank=True, default='')
  declared_approval = models.JSONField(default=dict, blank=True)
  # IMP-3: cobertura de la apertura (filas abiertas, retenidas, sin contar,
  # productos de la ubicación sin apertura y si quedó completa).
  summary = models.JSONField(default=dict, blank=True)
  started_at = models.DateTimeField(auto_now_add=True)
  finished_at = models.DateTimeField(null=True, blank=True)

  class Meta:
    ordering = ['-started_at']
    indexes = [models.Index(fields=['business', 'system', 'source_db', 'stage', 'status'])]

  def __str__(self) -> str:
    return f'{self.system}/{self.source_db}/{self.stage} {self.mode} {self.status}'


class ExternalSourceRecord(models.Model):
  class Entity(models.TextChoices):
    PRODUCT = 'product', 'Producto'
    # IMP-2: un perfil de cliente de SH y cada ficha SH unificada en él.
    CUSTOMER = 'customer', 'Cliente'
    CUSTOMER_CARD = 'customer_card', 'Ficha de cliente'

  id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
  business = models.ForeignKey('business.Business', related_name='external_source_records', on_delete=models.CASCADE)
  system = models.CharField(max_length=16)
  source_db = models.CharField(max_length=16)
  entity = models.CharField(max_length=32, choices=Entity.choices)
  # Identificador original como texto exacto (sin conversión numérica).
  source_id = models.CharField(max_length=64)
  # Código visible en el origen (SKU), texto exacto.
  source_code = models.CharField(max_length=128)
  content_sha256 = models.CharField(max_length=64)
  # Fila de origen completa, incluidos los datos retenidos (barras
  # propuestas, rubro, fabricante) que no se escriben en el destino.
  raw = models.JSONField(default=dict)
  product = models.ForeignKey('catalog.Product', null=True, blank=True, on_delete=models.PROTECT, related_name='external_source_records')
  customer = models.ForeignKey('customers.Customer', null=True, blank=True, on_delete=models.PROTECT, related_name='external_source_records')
  first_batch = models.ForeignKey(ImportBatch, on_delete=models.PROTECT, related_name='created_records')
  created_at = models.DateTimeField(auto_now_add=True)

  class Meta:
    constraints = [
      models.UniqueConstraint(
        fields=['business', 'system', 'source_db', 'entity', 'source_id'],
        name='external_source_unique_id',
      ),
      models.UniqueConstraint(
        fields=['business', 'system', 'source_db', 'entity', 'source_code'],
        name='external_source_unique_code',
      ),
    ]

  def __str__(self) -> str:
    return f'{self.system}/{self.source_db}/{self.entity}/{self.source_id} ({self.source_code})'


class StockCorrespondence(models.Model):
  """IMP-3: correspondencia aprobada (ubicación, artículo de origen) → producto y unidad.

  Es la única vía por la que una fila de existencias identifica un producto.
  Un SKU o un nombre iguales no alcanzan: el artículo del Depósito se vincula
  al producto del catálogo solo si el archivo de correspondencia aprobado lo
  declara. La unidad es la unidad aprobada del producto para contar
  existencias (la misma en todas las ubicaciones). Inmutable: un cambio de
  contenido bloquea.
  """

  id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
  business = models.ForeignKey('business.Business', related_name='stock_correspondences', on_delete=models.CASCADE)
  location = models.ForeignKey('inventory.StockLocation', on_delete=models.PROTECT, related_name='stock_correspondences')
  system = models.CharField(max_length=16)
  # Base de origen de la ubicación (`local`, `deposito`).
  source_db = models.CharField(max_length=16)
  # Artículo en la base de origen de esa ubicación, texto exacto.
  source_id = models.CharField(max_length=64)
  source_code = models.CharField(max_length=128)
  product = models.ForeignKey('catalog.Product', on_delete=models.PROTECT, related_name='stock_correspondences')
  # Ficha del catálogo (IMP-1) por la que se llegó al producto.
  catalog_record = models.ForeignKey(ExternalSourceRecord, on_delete=models.PROTECT, related_name='stock_correspondences')
  unit = models.CharField(max_length=32)
  content_sha256 = models.CharField(max_length=64)
  raw = models.JSONField(default=dict)
  first_batch = models.ForeignKey(ImportBatch, on_delete=models.PROTECT, related_name='stock_correspondences')
  created_at = models.DateTimeField(auto_now_add=True)

  class Meta:
    constraints = [
      models.UniqueConstraint(fields=['business', 'location', 'system', 'source_id'], name='stock_correspondence_unique_source'),
      models.UniqueConstraint(fields=['business', 'location', 'product'], name='stock_correspondence_unique_product'),
    ]

  def __str__(self) -> str:
    return f'{self.location_id}/{self.source_id} → {self.product_id} ({self.unit})'


class StockOpening(models.Model):
  """IMP-3: apertura de existencias de un producto en una ubicación (una sola vez).

  Solo los productos contados tienen apertura. `quantity` 0 es un «cero
  contado»: deja esta evidencia y el saldo en 0, sin movimiento. Con cantidad
  mayor a 0, `movement` es el `IN` de apertura. Un producto sin apertura en una
  ubicación no tiene dato de conteo (sin contar o ausente del archivo), que no
  equivale a 0.
  """

  id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
  business = models.ForeignKey('business.Business', related_name='stock_openings', on_delete=models.CASCADE)
  location = models.ForeignKey('inventory.StockLocation', on_delete=models.PROTECT, related_name='stock_openings')
  product = models.ForeignKey('catalog.Product', on_delete=models.PROTECT, related_name='stock_openings')
  correspondence = models.ForeignKey(StockCorrespondence, on_delete=models.PROTECT, related_name='openings')
  cutoff_at = models.DateTimeField()
  quantity = models.DecimalField(max_digits=12, decimal_places=2)
  unit = models.CharField(max_length=32)
  movement = models.OneToOneField('inventory.StockMovement', null=True, blank=True, on_delete=models.PROTECT, related_name='stock_opening')
  content_sha256 = models.CharField(max_length=64)
  raw = models.JSONField(default=dict)
  batch = models.ForeignKey(ImportBatch, on_delete=models.PROTECT, related_name='stock_openings')
  created_at = models.DateTimeField(auto_now_add=True)

  class Meta:
    constraints = [
      models.UniqueConstraint(fields=['business', 'location', 'product'], name='stock_opening_unique_product_location'),
      models.CheckConstraint(check=models.Q(quantity__gte=0), name='stock_opening_quantity_non_negative'),
    ]

  def __str__(self) -> str:
    return f'Apertura {self.product_id} @ {self.location_id}: {self.quantity}'


class ProductPriceApproval(models.Model):
  """Carga de precio y/o costo aprobados de un producto del catálogo SH (lote `stage='price'`).

  Una fila por producto y lote que escribió algo. Cada campo se aprueba por
  esta vía **una sola vez** (restricciones abajo): repetir la lista no vuelve
  a aplicar y un valor distinto bloquea. `price`/`cost` nulos = ese campo no
  se cargó en este lote. Guarda los valores y las banderas anteriores. La
  moneda, la vigencia y la referencia son las declaradas en el archivo.
  """

  id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
  business = models.ForeignKey('business.Business', related_name='product_price_approvals', on_delete=models.CASCADE)
  product = models.ForeignKey('catalog.Product', on_delete=models.PROTECT, related_name='price_approvals')
  catalog_record = models.ForeignKey(ExternalSourceRecord, on_delete=models.PROTECT, related_name='price_approvals')
  batch = models.ForeignKey(ImportBatch, on_delete=models.PROTECT, related_name='price_approvals')
  currency = models.CharField(max_length=3)
  effective_date = models.DateField()
  approval_reference = models.CharField(max_length=255)
  price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
  cost = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
  previous_price = models.DecimalField(max_digits=12, decimal_places=2)
  previous_cost = models.DecimalField(max_digits=12, decimal_places=2)
  previous_price_pending = models.BooleanField()
  previous_cost_pending = models.BooleanField()
  raw = models.JSONField(default=dict)
  created_at = models.DateTimeField(auto_now_add=True)

  class Meta:
    constraints = [
      models.UniqueConstraint(fields=['business', 'product'], condition=models.Q(price__isnull=False), name='price_approval_once_per_product'),
      models.UniqueConstraint(fields=['business', 'product'], condition=models.Q(cost__isnull=False), name='cost_approval_once_per_product'),
      models.CheckConstraint(check=models.Q(price__isnull=False) | models.Q(cost__isnull=False), name='price_approval_writes_something'),
    ]

  def __str__(self) -> str:
    return f'Precio {self.product_id}: {self.price} / costo {self.cost} ({self.batch_id})'
