from __future__ import annotations

from collections import defaultdict
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Any, Dict, List, Tuple

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import QuerySet
from django.utils import timezone

from apps.catalog.models import Product
from apps.business.models import Business
from .models import (
  ProductStock,
  StockLocation,
  StockMovement,
  StockReplenishment,
  StockTransfer,
  StockTransferLine,
)


# Texto del ValidationError de salida sin saldo; los consumidores lo usan para
# distinguir el error de negocio esperado de otras validaciones.
INSUFFICIENT_STOCK_MESSAGE = 'Stock insuficiente para realizar la operacion solicitada.'


# --------------------------------------------------------------------------- #
# Disponibilidad (bloque A)
#
#   físico      = ProductStock.quantity
#   reservado   = ProductStock.reserved_quantity (pedidos confirmados)
#   disponible  = físico − reservado   (puede ser negativo si un conteo o una
#                 venta sin stock dejó el físico por debajo de lo reservado)
#   vendible    = max(disponible, 0)   (lo que se muestra en Caja)
#
# Venta directa, confirmación de pedido, entrega y traslado usan estas
# funciones sobre el saldo ya bloqueado (lock_stock_records /
# ensure_stock_record), nunca sobre un valor que haya mandado el cliente.
# --------------------------------------------------------------------------- #

def available_stock_quantity(stock: ProductStock) -> Decimal:
  """Físico − reservado del saldo (puede ser negativo)."""
  return Decimal(stock.quantity) - Decimal(stock.reserved_quantity)


def sellable_stock_quantity(stock: ProductStock) -> Decimal:
  """Disponible con piso 0: lo que Caja puede vender."""
  available = available_stock_quantity(stock)
  return available if available > 0 else Decimal('0.00')


def format_stock_quantity(value: Decimal) -> str:
  """3.00 → '3', 2.50 → '2,5' (formato es-AR, sin ceros de más)."""
  normalized = Decimal(value).quantize(Decimal('0.01'))
  text = f'{normalized:f}'
  if '.' in text:
    text = text.rstrip('0').rstrip('.')
  return text.replace('.', ',')


def stock_shortage_message(*, sellable: Decimal, location_name: str, product_name: str | None = None) -> str:
  """Mensaje para Caja.

  Sin producto: «Quedan 3 disponibles en Local.» / «Sin unidades disponibles en Local.»
  Con producto: «Lata 4 L: quedan 3 disponibles en Local.»
  """
  if sellable > 0:
    text = f'quedan {format_stock_quantity(sellable)} disponibles en {location_name}.'
  else:
    text = f'sin unidades disponibles en {location_name}.'
  if product_name:
    return f'{product_name}: {text}'
  return text[0].upper() + text[1:]


def stock_availability_fields(stock: ProductStock | None) -> Dict[str, str]:
  """Campos aditivos de disponibilidad para APIs de lectura.

  No reemplazan los campos físicos existentes (`stock_quantity`,
  `current_stock`, `quantity`), que conservan significado y formato.
  Sin saldo, los tres valen '0' (igual que el físico hoy).
  """
  if stock is None:
    return {'reserved_quantity': '0', 'available_quantity': '0', 'sellable_quantity': '0'}
  return {
    'reserved_quantity': str(stock.reserved_quantity),
    'available_quantity': str(available_stock_quantity(stock)),
    'sellable_quantity': str(sellable_stock_quantity(stock)),
  }


def stock_shortage_payload(*, product: Product, stock: ProductStock, requested: Decimal) -> Dict[str, str]:
  """Datos estructurados del rechazo por stock (código OUT_OF_STOCK).

  `available_stock` es lo vendible (disponible con piso 0); `physical_stock`
  y `reserved_stock` conservan la diferencia real del saldo.
  """
  return {
    'product_id': str(product.id),
    'product_name': product.name,
    'location_id': str(stock.location_id),
    'location_name': stock.location.name,
    'available_stock': f'{sellable_stock_quantity(stock)}',
    'physical_stock': f'{stock.quantity}',
    'reserved_stock': f'{stock.reserved_quantity}',
    'requested_qty': f'{requested}',
  }


@transaction.atomic
def get_primary_stock_location(business: Business) -> StockLocation:
  location = StockLocation.objects.filter(business=business, is_primary=True).first()
  if location is not None and location.is_active:
    return location

  Business.objects.select_for_update().get(pk=business.pk)
  location = StockLocation.objects.filter(business=business, is_primary=True).first()
  if location is not None:
    if not location.is_active:
      location.is_active = True
      location.save(update_fields=['is_active', 'updated_at'])
    return location

  base_name = PRIMARY_LOCATION_DEFAULT_NAME
  name = base_name
  suffix = 2
  while StockLocation.objects.filter(business=business, name=name).exists():
    name = f'{base_name} ({suffix})'
    suffix += 1

  return StockLocation.objects.create(
    business=business,
    name=name,
    is_primary=True,
    is_active=True,
  )


# --------------------------------------------------------------------------- #
# Administración de ubicaciones (bloque B)
#
# - Leer nunca escribe: la principal se sigue materializando solo con
#   get_primary_stock_location, desde los escritores (venta, movimiento,
#   alta de ubicación…).
# - Crear una ubicación no crea saldos: ensure_stock_record los crea al primer
#   movimiento en esa ubicación.
# - La principal no se crea, desactiva ni reasigna por esta vía; renombrarla
#   no cambia de dónde descuenta el POS (se resuelve por is_primary).
# - Desactivar exige cada saldo de la ubicación en físico 0 y reservado 0.
#   Se serializa con los traslados por el lock de la fila de la ubicación:
#   desactivación = FOR UPDATE; traslado = FOR SHARE (lock_transfer_locations),
#   ambos antes de los saldos, en el mismo orden.
# --------------------------------------------------------------------------- #

LOCATION_NAME_MAX_LENGTH = StockLocation._meta.get_field('name').max_length


class StockLocationError(ValidationError):
  """Rechazo de negocio de una operación de ubicación, con código estable."""

  def __init__(self, message: str, *, code: str, detail: Dict[str, Any] | None = None):
    super().__init__(message, code=code)
    self.error_code = code
    self.detail = detail or {}


def normalize_location_name(raw: Any) -> str:
  name = ' '.join(str(raw or '').split())
  if not name:
    raise StockLocationError('El nombre de la ubicación es obligatorio.', code='NAME_REQUIRED')
  if len(name) > LOCATION_NAME_MAX_LENGTH:
    raise StockLocationError(
      f'El nombre no puede superar {LOCATION_NAME_MAX_LENGTH} caracteres.', code='NAME_TOO_LONG',
    )
  return name


def _duplicate_name_error(name: str) -> StockLocationError:
  return StockLocationError(
    f'Ya existe una ubicación llamada «{name}» en este negocio.', code='DUPLICATE_NAME',
  )


def _save_location_name(location: StockLocation, name: str, *, creating: bool) -> StockLocation:
  # El contrato del modelo es unique_stock_location_name_per_business
  # (nombre exacto). La consulta previa da el mensaje; el savepoint cubre la
  # carrera entre dos altas con el mismo nombre.
  duplicate = StockLocation.objects.filter(business_id=location.business_id, name=name)
  if not creating:
    duplicate = duplicate.exclude(pk=location.pk)
  if duplicate.exists():
    raise _duplicate_name_error(name)
  location.name = name
  try:
    with transaction.atomic():
      if creating:
        location.save()
      else:
        location.save(update_fields=['name', 'updated_at'])
  except IntegrityError as exc:
    raise _duplicate_name_error(name) from exc
  return location


@transaction.atomic
def create_stock_location(*, business: Business, name: Any) -> StockLocation:
  """Alta de una ubicación secundaria activa (p. ej. el primer depósito)."""
  normalized = normalize_location_name(name)
  # La operatoria existente usa la principal: se materializa con el mecanismo
  # de siempre antes de crear la secundaria, así el negocio nunca queda con
  # un depósito y sin principal.
  get_primary_stock_location(business)
  location = StockLocation(business=business, is_primary=False, is_active=True)
  return _save_location_name(location, normalized, creating=True)


@transaction.atomic
def rename_stock_location(*, business: Business, location_id, name: Any) -> StockLocation:
  normalized = normalize_location_name(name)
  location = StockLocation.objects.select_for_update().get(pk=location_id, business=business)
  if location.name == normalized:
    return location
  return _save_location_name(location, normalized, creating=False)


@transaction.atomic
def deactivate_stock_location(*, business: Business, location_id) -> StockLocation:
  """Desactiva una ubicación secundaria sin saldos pendientes.

  Conserva la fila y todas las referencias (movimientos, traslados, saldos en
  cero): el historial sigue consultable. Idempotente si ya estaba inactiva.
  """
  location = StockLocation.objects.select_for_update().get(pk=location_id, business=business)
  if location.is_primary:
    raise StockLocationError(
      'La ubicación principal no se puede desactivar: es la que usa la venta.',
      code='PRIMARY_LOCATION',
    )
  if not location.is_active:
    return location

  # Cada saldo por separado (una suma global en cero puede esconder un
  # producto en positivo y otro en negativo). Bloqueados: nada los modifica
  # hasta el commit.
  pending = list(
    ProductStock.objects.select_for_update()
    .filter(business=business, location=location)
    .exclude(quantity=0, reserved_quantity=0)
    .select_related('product')
    .order_by('product__name')
  )
  if pending:
    raise StockLocationError(
      f'«{location.name}» todavía tiene stock o reservas en {len(pending)} producto(s). '
      'Trasladalos o ajustalos antes de desactivarla.',
      code='LOCATION_HAS_STOCK',
      detail={
        'pending_count': len(pending),
        'pending': [
          {
            'product_id': str(stock.product_id),
            'product_name': stock.product.name,
            'quantity': str(stock.quantity),
            'reserved_quantity': str(stock.reserved_quantity),
          }
          for stock in pending[:20]
        ],
      },
    )

  location.is_active = False
  location.save(update_fields=['is_active', 'updated_at'])
  return location


@transaction.atomic
def reactivate_stock_location(*, business: Business, location_id) -> StockLocation:
  """Vuelve a activar una ubicación desactivada (bloque RL).

  Solo cambia is_active: conserva id, nombre, saldos (en cero, porque la
  desactivación lo exigía), movimientos y traslados. No crea saldos ni
  movimientos, no toca is_primary (la venta sigue descontando de la
  principal). Mismo lock que la desactivación (FOR UPDATE de la fila), así
  se serializa con ella y con los escritores que toman FOR SHARE.
  Idempotente si ya estaba activa (incluida la principal, siempre activa).
  """
  location = StockLocation.objects.select_for_update().get(pk=location_id, business=business)
  if location.is_active:
    return location
  location.is_active = True
  location.save(update_fields=['is_active', 'updated_at'])
  return location


INACTIVE_LOCATION_MESSAGE = 'La ubicación está inactiva.'


def lock_active_locations(locations: List[StockLocation], *, message: str = INACTIVE_LOCATION_MESSAGE) -> None:
  """Lock compartido de las ubicaciones, re-validando que sigan activas.

  Debe llamarse dentro de la transacción del escritor y antes de bloquear
  saldos en esas ubicaciones. FOR SHARE no bloquea a otros escritores, pero
  sí espera a una desactivación en curso (FOR UPDATE) y le impide empezar
  mientras el escritor no termine; así nunca se escribe un saldo en una
  ubicación que quedó desactivada, aunque todavía no tuviera fila de saldo.
  Orden: documento → ubicaciones (por id) → saldos (stock_lock_key).
  """
  ids = sorted({str(location.pk) for location in locations})
  with transaction.get_connection().cursor() as cursor:
    if transaction.get_connection().vendor == 'postgresql':
      cursor.execute(
        'SELECT id, is_active FROM inventory_stocklocation WHERE id = ANY(%s::uuid[]) ORDER BY id FOR SHARE',
        [ids],
      )
      rows = cursor.fetchall()
    else:  # pragma: no cover - el proyecto corre sobre PostgreSQL
      rows = list(
        StockLocation.objects.select_for_update().filter(pk__in=ids).order_by('pk').values_list('id', 'is_active')
      )
  if len(rows) != len(ids) or not all(is_active for _, is_active in rows):
    raise ValidationError(message)
  for location in locations:
    location.is_active = True


def lock_transfer_locations(origin: StockLocation, destination: StockLocation) -> None:
  """Bloque B: lock compartido de origen y destino de un traslado."""
  lock_active_locations([origin, destination], message='Las ubicaciones del traslado deben estar activas.')


def ensure_stock_record(
  business: Business,
  product: Product,
  location: StockLocation | None = None,
) -> ProductStock:
  if product.business_id != business.pk:
    raise ValidationError('Producto fuera del negocio actual.')

  explicit = location is not None
  location = location or get_primary_stock_location(business)
  if location.business_id != business.pk:
    raise ValidationError('La ubicación no pertenece a este negocio.')
  if not location.is_active:
    raise ValidationError(INACTIVE_LOCATION_MESSAGE)
  if explicit and not location.is_primary:
    # Bloque D: una ubicación secundaria se puede desactivar en paralelo.
    # Se re-valida bajo FOR SHARE antes de crear o bloquear el saldo (no-op
    # si el escritor ya tomó este lock, como el traslado). La principal no
    # se desactiva por API y get_primary_stock_location la garantiza activa.
    lock_active_locations([location])

  stock, _ = ProductStock.objects.get_or_create(
    business=business,
    product=product,
    location=location,
    defaults={'quantity': Decimal('0')},
  )
  if transaction.get_connection().in_atomic_block:
    stock = ProductStock.objects.select_for_update().get(pk=stock.pk)
  return stock


def stock_lock_key(product_id, location_id) -> Tuple[str, str]:
  """Orden global de bloqueo de saldos: (product_id, location_id) como texto.

  Todo escritor que bloquee más de un ProductStock en una misma transacción
  debe adquirirlos en este orden para no cerrar ciclos con otro escritor.
  """
  return (str(product_id), str(location_id))


def lock_stock_records(
  business: Business,
  pairs: List[Tuple[Product, StockLocation | None]],
) -> Dict[Tuple[str, str], ProductStock]:
  """Crea si falta y bloquea cada saldo (producto, ubicación) en orden global.

  location=None resuelve la ubicación principal antes de ordenar. Devuelve
  los saldos bloqueados indexados por stock_lock_key. Debe llamarse dentro
  de una transacción para que los locks se retengan hasta el commit.
  """
  resolved: Dict[Tuple[str, str], Tuple[Product, StockLocation]] = {}
  primary: StockLocation | None = None
  for product, location in pairs:
    if location is None:
      primary = primary or get_primary_stock_location(business)
      location = primary
    resolved[stock_lock_key(product.pk, location.pk)] = (product, location)

  locked: Dict[Tuple[str, str], ProductStock] = {}
  for key in sorted(resolved):
    product, location = resolved[key]
    locked[key] = ensure_stock_record(business, product, location=location)
  return locked


PRIMARY_LOCATION_DEFAULT_NAME = 'Local principal'


def _quantity_text(value: Decimal) -> str:
  """Mismo formato que los DecimalField de saldo (2 decimales: '13.00')."""
  return str(Decimal(value).quantize(Decimal('0.01')))


def pos_location_stock_builder(business: Business, product_ids=None):
  """Bloque F: stock de las otras ubicaciones para Caja (solo lectura).

  Devuelve None si el negocio tiene una sola ubicación activa (o ninguna):
  Caja conserva la vista compacta. Si hay varias, devuelve una función
  product_id → {'sale_location_name', 'others': [...]} donde cada otra
  ubicación activa figura con su **físico** (sin descontar reservas: es
  información, no se vende desde Caja). Sin fila de saldo = '0.00'
  confirmado. Dos consultas en total (ubicaciones y saldos), sin costos ni
  datos de otros negocios.
  """
  locations = list(
    StockLocation.objects.filter(business=business, is_active=True).order_by('-is_primary', 'name', 'id')
  )
  others = [location for location in locations if not location.is_primary]
  if not others:
    return None
  primary = next((location for location in locations if location.is_primary), None)
  sale_location_name = primary.name if primary else PRIMARY_LOCATION_DEFAULT_NAME
  rows = ProductStock.objects.filter(
    business=business, product__business=business, location__in=others,
  )
  if product_ids is not None:
    rows = rows.filter(product_id__in=list(product_ids))
  quantities = {
    (str(row['product_id']), str(row['location_id'])): row['quantity']
    for row in rows.values('product_id', 'location_id', 'quantity')
  }

  def build(product_id) -> Dict[str, Any]:
    return {
      'sale_location_name': sale_location_name,
      'others': [
        {
          'location_id': str(location.pk),
          'location_name': location.name,
          'physical_quantity': _quantity_text(quantities.get((str(product_id), str(location.pk)), Decimal('0'))),
        }
        for location in others
      ],
    }

  return build


def primary_stock_status(quantity: Decimal, stock_min: Decimal) -> str:
  """Semáforo vigente (antes de C/E): sobre el físico de la principal.

  Misma regla que `ProductStockSerializer.get_status`, `summary/` y las
  alertas del panel. Los umbrales por ubicación quedan para su etapa.
  """
  if quantity <= 0:
    return 'out'
  if quantity < stock_min:
    return 'low'
  return 'ok'


def stock_by_location_breakdown(
  business: Business,
  products: List[Product],
  locations: List[StockLocation],
  primary_location_id=None,
) -> List[Dict[str, Any]]:
  """Desglose de saldos por ubicación para una página de productos (bloque C).

  Solo lectura: no materializa la principal ni crea saldos. Una sola consulta
  trae los saldos de los productos de la página en **todas** las ubicaciones
  del negocio; el desglose muestra solo `locations` (las elegidas) y el total
  físico del negocio suma todas, así que filtrar por ubicación no lo cambia.
  Sin fila de saldo, la ubicación figura con cero.
  """
  product_ids = [product.pk for product in products]
  rows: Dict[Tuple[str, str], ProductStock] = {}
  totals: Dict[str, Decimal] = {str(pk): Decimal('0') for pk in product_ids}
  if product_ids:
    queryset = ProductStock.objects.filter(
      business=business,
      product__business=business,
      location__business=business,
      product_id__in=product_ids,
    ).only('product_id', 'location_id', 'quantity', 'reserved_quantity')
    for stock in queryset:
      rows[(str(stock.product_id), str(stock.location_id))] = stock
      totals[str(stock.product_id)] += Decimal(stock.quantity)

  result = []
  for product in products:
    entries = []
    for location in locations:
      stock = rows.get((str(product.pk), str(location.pk))) if location.pk else None
      if stock is None:
        stock = ProductStock(quantity=Decimal('0'), reserved_quantity=Decimal('0'))
      entries.append({
        'location_id': str(location.pk) if location.pk else None,
        'location_name': location.name,
        'is_primary': location.is_primary,
        'physical_quantity': _quantity_text(stock.quantity),
        'reserved_quantity': _quantity_text(stock.reserved_quantity),
        'available_quantity': _quantity_text(available_stock_quantity(stock)),
        'sellable_quantity': _quantity_text(sellable_stock_quantity(stock)),
      })
    primary = rows.get((str(product.pk), str(primary_location_id))) if primary_location_id else None
    primary_quantity = Decimal(primary.quantity) if primary is not None else Decimal('0')
    result.append({
      'product': product,
      'business_physical_quantity': _quantity_text(totals[str(product.pk)]),
      'primary_status': primary_stock_status(primary_quantity, Decimal(product.stock_min)),
      'locations': entries,
    })
  return result


def primary_stock_queryset(business: Business) -> QuerySet[ProductStock]:
  return ProductStock.objects.filter(
    business=business,
    product__business=business,
    location__business=business,
    location__is_primary=True,
    location__is_active=True,
  )


# --------------------------------------------------------------------------- #
# Valorización física (bloque VAL; regla de centavos corregida en VAL.1)
#
#   Físico = ProductStock.quantity (incluye lo reservado). Precio y costo =
#   Product.price / Product.cost actuales. Todo en Decimal, sin flotantes.
#
#   Valor de un producto = ROUND(Σ cantidad en sus ubicaciones activas ×
#   unitario, 2), mitad lejos del cero. Depende solo de la cantidad total y
#   del unitario: un traslado no lo cambia.
#
#   Reparto entre ubicaciones (mayor resto, determinista): cada ubicación
#   recibe el piso a centavos de su importe exacto (cantidad × unitario); los
#   centavos que faltan para llegar al valor del producto van, de a uno, a las
#   ubicaciones con mayor resto (exacto − piso); empate → orden de ubicaciones
#   (principal, nombre, id). Σ partes = valor del producto, siempre.
#
#   Consultar una ubicación devuelve SU PARTE de ese reparto (no un redondeo
#   aislado de su saldo): Σ consultas por ubicación = todo el negocio. Filas,
#   desglose y totales son sumas de partes ya repartidas.
# --------------------------------------------------------------------------- #

CENT = Decimal('0.01')


def allocate_cents(exact_by_location: List[Tuple[Any, Decimal]]) -> Dict[Any, Decimal]:
  """[(clave, importe exacto)] en orden de desempate → {clave: parte en centavos}."""
  if not exact_by_location:
    return {}
  target = sum((exact for _, exact in exact_by_location), Decimal('0')).quantize(CENT, rounding=ROUND_HALF_UP)
  floors = [exact.quantize(CENT, rounding=ROUND_FLOOR) for _, exact in exact_by_location]
  missing = int((target - sum(floors, Decimal('0'))) / CENT)
  # 0 ≤ faltantes ≤ ubicaciones con resto > 0 (piso ≤ exacto y |valor − Σ exacto| ≤ 0,005).
  assert 0 <= missing <= len(floors), (target, floors)
  order = sorted(
    range(len(floors)),
    key=lambda index: (-(exact_by_location[index][1] - floors[index]), index),
  )
  bonus = set(order[:missing])
  return {
    key: floors[index] + (CENT if index in bonus else Decimal('0'))
    for index, (key, _) in enumerate(exact_by_location)
  }


def inventory_valuation_rows(
  business: Business,
  products: QuerySet[Product],
  locations: List[StockLocation],
) -> List[Dict[str, Any]]:
  """Una fila por producto de `products` con cantidad y partes por ubicación.

  `locations` = ubicaciones activas del negocio en orden de desempate. Dos
  consultas (productos y saldos) para todo el conjunto, sin escrituras. Sin
  fila de saldo → la ubicación no figura (cantidad y partes 0).
  """
  product_list = list(products.only('id', 'name', 'sku', 'price', 'cost', 'stock_min', 'is_active', 'price_pending', 'cost_pending'))
  location_ids = [location.pk for location in locations]
  quantities: Dict[Any, Dict[Any, Decimal]] = defaultdict(dict)
  if product_list and location_ids:
    stock_rows = ProductStock.objects.filter(
      business=business,
      product__business=business,
      location__business=business,
      location_id__in=location_ids,
      product_id__in=products.values('pk'),
    ).values_list('product_id', 'location_id', 'quantity')
    for product_id, location_id, quantity in stock_rows:
      quantities[product_id][location_id] = Decimal(quantity)

  rows = []
  for product in product_list:
    by_location = quantities.get(product.pk, {})
    ordered = [(location_id, by_location[location_id]) for location_id in location_ids if location_id in by_location]
    price = Decimal(product.price)
    cost = Decimal(product.cost)
    rows.append({
      'product': product,
      'quantity': by_location,
      'sale': allocate_cents([(key, quantity * price) for key, quantity in ordered]),
      'cost': allocate_cents([(key, quantity * cost) for key, quantity in ordered]),
    })
  return rows


@transaction.atomic
def create_stock_replenishment(
  *,
  business: Business,
  occurred_at=None,
  supplier_name: str,
  invoice_number: str = '',
  account,
  purchase_category=None,
  notes: str = '',
  items: List[Dict[str, Any]],
  created_by=None,
  location: StockLocation | None = None,
) -> StockReplenishment:
  """
  Crea una reposición de stock (compra de mercadería) de forma atómica:
  - N movimientos de stock IN (uno por producto), todos en `location`
    (bloque D; None = principal, como antes). Es el único ingreso físico de
    la compra: el destino queda registrado en StockMovement.location.
  - 1 transacción financiera OUT por el total (Σ qty × unit_cost)
  - Trazabilidad bidireccional entre reposición, movimientos y transacción
  """
  from apps.treasury.models import Account, TransactionCategory, Transaction
  from datetime import datetime, time as dt_time

  if occurred_at is None:
    occurred_at = timezone.localdate()

  # If occurred_at is a date (not datetime), convert to an aware datetime
  # at noon in the configured timezone to avoid day-boundary issues.
  if not isinstance(occurred_at, datetime):
    naive_noon = datetime.combine(occurred_at, dt_time(12, 0))
    occurred_at_dt = timezone.make_aware(naive_noon)
  else:
    occurred_at_dt = occurred_at

  # Validate account belongs to business
  if account.business_id != business.id:
    raise ValidationError('La cuenta no pertenece a este negocio.')

  if location is not None:
    if location.business_id != business.id:
      raise ValidationError('La ubicación no pertenece a este negocio.')
    if not location.is_active:
      raise ValidationError(INACTIVE_LOCATION_MESSAGE)

  # Validate purchase_category
  if purchase_category is not None:
    if purchase_category.business_id != business.id:
      raise ValidationError('La categoría no pertenece a este negocio.')
    if purchase_category.direction != TransactionCategory.Direction.EXPENSE:
      raise ValidationError('La categoría debe ser de tipo Egreso.')

  # Validate no duplicate products
  product_ids = [str(item['product_id']) for item in items]
  if len(product_ids) != len(set(product_ids)):
    raise ValidationError('No se permiten productos duplicados. Consolidá las cantidades en un solo ítem.')

  if not items:
    raise ValidationError('Debe incluir al menos un producto.')

  # Validate and resolve items
  validated_items = []
  for item in items:
    product_id = item['product_id']
    quantity = Decimal(str(item['quantity']))
    unit_cost = Decimal(str(item['unit_cost']))

    if quantity <= 0:
      raise ValidationError(f'La cantidad del producto debe ser mayor a cero.')
    if unit_cost < 0:
      raise ValidationError(f'El costo unitario no puede ser negativo.')

    try:
      product = Product.objects.get(pk=product_id, business=business)
    except Product.DoesNotExist:
      raise ValidationError(f'Producto {product_id} no encontrado en este negocio.')

    validated_items.append({'product': product, 'quantity': quantity, 'unit_cost': unit_cost})

  # Calculate total
  total_amount = sum(item['quantity'] * item['unit_cost'] for item in validated_items)

  # Get or create default category if not provided
  if purchase_category is None:
    purchase_category, _ = TransactionCategory.objects.get_or_create(
      business=business,
      name='Compras de Mercadería',
      direction=TransactionCategory.Direction.EXPENSE,
    )

  # Create StockReplenishment (without transaction yet)
  # occurred_at is a date value for the replenishment itself.
  replenishment = StockReplenishment.objects.create(
    business=business,
    occurred_at=occurred_at if not isinstance(occurred_at, datetime) else occurred_at.date(),
    supplier_name=supplier_name,
    invoice_number=invoice_number,
    account=account,
    purchase_category=purchase_category,
    total_amount=total_amount,
    notes=notes,
    status=StockReplenishment.Status.POSTED,
    created_by=created_by,
  )

  # Documento → ubicación (FOR SHARE, re-valida activa) → saldos en el orden
  # global antes del primer movimiento; los renglones se registran después
  # en el orden recibido.
  if location is not None and not location.is_primary:
    lock_active_locations([location])
  lock_stock_records(business, [(item['product'], location) for item in validated_items])

  # Create stock movements (IN) for each item
  for item in validated_items:
    movement, _ = register_stock_movement(
      business=business,
      product=item['product'],
      movement_type=StockMovement.MovementType.IN,
      quantity=item['quantity'],
      note=f'Reposición — {supplier_name}',
      created_by=created_by,
      reason='replenishment',
      location=location,
    )
    movement.unit_cost = item['unit_cost']
    movement.replenishment = replenishment
    movement.save(update_fields=['unit_cost', 'replenishment'])

  # Build description
  invoice_part = f' ({invoice_number})' if invoice_number else ''
  description = f'Compra mercadería — {supplier_name}{invoice_part}'

  # Create OUT transaction: Transaction.occurred_at is a DateTimeField,
  # so we use the aware datetime (noon AR) derived from the replenishment date.
  tx = Transaction.objects.create(
    business=business,
    account=account,
    direction=Transaction.Direction.OUT,
    amount=total_amount,
    occurred_at=occurred_at_dt,
    category=purchase_category,
    description=description,
    status=Transaction.Status.POSTED,
    reference_type='stock_replenishment',
    reference_id=str(replenishment.id),
    created_by=created_by,
  )

  # Link transaction to replenishment
  replenishment.transaction = tx
  replenishment.save(update_fields=['transaction'])

  # ------------------------------------------------------------------ #
  # Create / update the Expense record for reporting in Finanzas → Gastos
  # This does NOT create a new financial movement; it re-uses *tx*.
  # The update_or_create guarantees idempotence: retrying / re-posting
  # will update the existing expense instead of duplicating it.
  # ------------------------------------------------------------------ #
  from apps.treasury.models import Expense

  expense_category, _ = TransactionCategory.objects.get_or_create(
    business=business,
    name='Restablecimiento de stock',
    defaults={'direction': TransactionCategory.Direction.EXPENSE},
  )

  invoice_suffix = f' ({invoice_number})' if invoice_number else ''
  expense_name = f'Reposición de stock — {supplier_name}{invoice_suffix}'

  expense, _expense_created = Expense.objects.update_or_create(
    business=business,
    source_type='stock_replenishment',
    source_id=str(replenishment.id),
    defaults=dict(
      name=expense_name,
      category=expense_category,
      amount=total_amount,
      due_date=replenishment.occurred_at,   # DateField on Expense
      status=Expense.Status.PAID,
      paid_at=occurred_at_dt,
      paid_account=account,
      payment_transaction=tx,              # links to the existing OUT movement
      notes=notes or None,
      is_auto_generated=True,
    ),
  )

  # ------------------------------------------------------------------ #
  # Align with Payment as source of truth (Sprint 2 gap fix).
  # Only create if no completed Payment already exists (idempotency).
  # ------------------------------------------------------------------ #
  from apps.treasury.models import Payment

  if not Payment.objects.filter(expense=expense, status=Payment.Status.COMPLETED).exists():
    Payment.objects.create(
      business=business,
      expense=expense,
      transaction=tx,
      account=account,
      amount=total_amount,
      currency='ARS',
      status=Payment.Status.COMPLETED,
      paid_at=occurred_at_dt,
    )

  return replenishment


@transaction.atomic
def void_stock_replenishment(
  *,
  replenishment: StockReplenishment,
  reason: str,
  voided_by=None,
) -> StockReplenishment:
  """
  Anula una reposición de stock de forma segura:
  - Marca la transacción financiera como VOIDED
  - Crea movimientos OUT compensatorios por cada ítem
  - Marca la reposición como VOIDED
  Es idempotente: si ya está anulada devuelve sin duplicar reversas.
  """
  from apps.treasury.models import Transaction

  # Lock: StockReplenishment → Transaction de tesorería → saldos en orden
  # global → pagos/gasto. La propia reposición serializa las anulaciones,
  # tenga o no transacción vinculada; el estado se lee de la fila bloqueada.
  replenishment = (
    StockReplenishment.objects.select_for_update(of=('self',))
    .select_related('business')
    .get(pk=replenishment.pk)
  )

  # Idempotent: already voided
  if replenishment.status == StockReplenishment.Status.VOIDED:
    return replenishment

  # Void the linked transaction
  if replenishment.transaction_id:
    Transaction.objects.filter(pk=replenishment.transaction_id).update(
      status=Transaction.Status.VOIDED
    )

  # Create compensatory OUT movements
  in_movements = list(
    StockMovement.objects
    .filter(replenishment=replenishment, movement_type=StockMovement.MovementType.IN)
    .select_related('product', 'location')
  )
  # Bloque D: cada reversa va a la ubicación donde ingresó su renglón
  # (StockMovement.location, por id: sobrevive a un renombre). Un IN sin
  # ubicación es anterior a PR3, cuando el único saldo era el que la
  # migración 0010 asignó a la principal: regla histórica = principal.
  business = replenishment.business
  historical_primary = None
  if any(movement.location_id is None for movement in in_movements):
    historical_primary = get_primary_stock_location(business)
  reversal_location = {
    movement.pk: movement.location or historical_primary
    for movement in in_movements
  }
  distinct_locations = list({loc.pk: loc for loc in reversal_location.values()}.values())
  for location in distinct_locations:
    if not location.is_active:
      raise ValidationError(
        f'No se puede anular: la ubicación «{location.name}» donde ingresó la compra está desactivada.'
      )
  # Documento → transacción → ubicaciones (FOR SHARE) → saldos en orden
  # global. Si algo falla, la transacción revierte compra, pagos, gasto y
  # tesorería junto con el stock.
  secondary = [loc for loc in distinct_locations if not loc.is_primary]
  if secondary:
    lock_active_locations(
      secondary,
      message='No se puede anular: una ubicación donde ingresó la compra está desactivada.',
    )
  locked_stocks = lock_stock_records(
    business,
    [(movement.product, reversal_location[movement.pk]) for movement in in_movements],
  )

  # Bloque RL: la reversa no puede dejar el saldo por debajo de lo reservado
  # (físico − reservado < 0) en la ubicación original. Se valida sobre los
  # saldos ya bloqueados y antes de escribir movimientos; si falta stock se
  # rechaza todo (la transacción revierte también tesorería). No se traslada
  # nada ni se tocan reservas: hay que devolver las unidades a esa ubicación.
  already_reversed_products = set(
    StockMovement.objects.filter(
      replenishment=replenishment,
      movement_type=StockMovement.MovementType.OUT,
      reason='replenishment_void',
    ).values_list('product_id', flat=True)
  )
  to_reverse: Dict[Tuple[str, str], Decimal] = {}
  for movement in in_movements:
    if movement.product_id in already_reversed_products:
      continue
    key = stock_lock_key(movement.product_id, reversal_location[movement.pk].pk)
    to_reverse[key] = to_reverse.get(key, Decimal('0')) + Decimal(movement.quantity)
  for key in sorted(to_reverse):
    stock = locked_stocks[key]
    available = available_stock_quantity(stock)
    if available < to_reverse[key]:
      raise ValidationError(
        f'No se puede anular: «{stock.product.name}» necesita '
        f'{format_stock_quantity(to_reverse[key])} en «{stock.location.name}» y '
        f'hay {format_stock_quantity(max(available, Decimal("0")))} disponibles. '
        'Devolvé las unidades a esa ubicación (traslado o entrada) antes de anular.'
      )

  for movement in in_movements:
    # Idempotent: skip if compensatory already exists
    already_reversed = StockMovement.objects.filter(
      replenishment=replenishment,
      movement_type=StockMovement.MovementType.OUT,
      reason='replenishment_void',
      product=movement.product,
    ).exists()

    if not already_reversed:
      comp, _ = register_stock_movement(
        business=replenishment.business,
        product=movement.product,
        movement_type=StockMovement.MovementType.OUT,
        quantity=movement.quantity,
        note=f'Anulación de reposición — {reason}',
        created_by=voided_by,
        reason='replenishment_void',
        # Ya validado arriba contra físico − reservado (bloque RL).
        allow_negative_stock=True,
        location=reversal_location[movement.pk],
      )
      comp.replenishment = replenishment
      comp.save(update_fields=['replenishment'])

  # Mark replenishment voided
  replenishment.status = StockReplenishment.Status.VOIDED
  replenishment.save(update_fields=['status'])

  # Void associated Payments and cancel the linked Expense (Sprint 2 gap fix)
  from apps.treasury.models import Expense, Payment

  linked_expenses = Expense.objects.filter(
    business=replenishment.business,
    source_type='stock_replenishment',
    source_id=str(replenishment.id),
  )
  for exp in linked_expenses:
    for payment in exp.payments.filter(status=Payment.Status.COMPLETED):
      payment.void(reason=reason)

  linked_expenses.exclude(status=Expense.Status.CANCELLED).update(
    status=Expense.Status.CANCELLED,
  )

  return replenishment


@transaction.atomic
def reserve_stock(
  business: Business,
  product: Product,
  quantity: Decimal,
  location: StockLocation | None = None,
) -> ProductStock:
  stock = ensure_stock_record(business, product, location=location)
  stock.reserved_quantity += Decimal(quantity)
  stock.save(update_fields=['reserved_quantity', 'updated_at'])
  return stock


@transaction.atomic
def release_stock(
  business: Business,
  product: Product,
  quantity: Decimal,
  location: StockLocation | None = None,
) -> ProductStock:
  stock = ensure_stock_record(business, product, location=location)
  stock.reserved_quantity -= Decimal(quantity)
  if stock.reserved_quantity < 0:
    stock.reserved_quantity = Decimal(0)
  stock.save(update_fields=['reserved_quantity', 'updated_at'])
  return stock


@transaction.atomic
def register_stock_movement(
  *,
  business: Business,
  product: Product,
  movement_type: str,
  quantity: Decimal,
  note: str = '',
  created_by=None,
  reason: str = '',
  metadata: Dict[str, Any] | None = None,
  allow_negative_stock: bool = False,
  location: StockLocation | None = None,
) -> Tuple[StockMovement, ProductStock]:
  if product.business_id != business.id:
    raise ValidationError('Producto fuera del negocio actual.')

  stock = ensure_stock_record(business, product, location=location)
  normalized_qty = Decimal(quantity)
  movement_enum = StockMovement.MovementType
  if movement_type == movement_enum.ADJUST:
    if normalized_qty < 0:
      raise ValidationError('La cantidad debe ser mayor o igual a cero para un ajuste.')
  else:
    if normalized_qty <= 0:
      raise ValidationError('La cantidad debe ser mayor a cero.')

  if movement_type not in movement_enum.values:
    raise ValidationError('Tipo de movimiento invalido.')

  if movement_type == movement_enum.ADJUST:
    new_quantity = normalized_qty
  elif movement_type == movement_enum.IN:
    new_quantity = stock.quantity + normalized_qty
  else:
    new_quantity = stock.quantity - normalized_qty

  if new_quantity < 0 and not allow_negative_stock:
    raise ValidationError(INSUFFICIENT_STOCK_MESSAGE)

  metadata_payload: Dict[str, Any] = metadata or {}
  stock.quantity = new_quantity
  stock.save(update_fields=['quantity', 'updated_at'])

  movement = StockMovement.objects.create(
    business=business,
    product=product,
    movement_type=movement_type,
    quantity=normalized_qty,
    note=note,
    reason=reason,
    metadata=metadata_payload,
    created_by=created_by,
    # Ubicación efectiva ya resuelta por ensure_stock_record (explícita o
    # principal por defecto). No es una segunda escritura de saldo: solo
    # registra, en el movimiento, dónde impactó la que ya hizo este mismo
    # llamado más arriba.
    location_id=stock.location_id,
  )
  return movement, stock


class StockTransferConflict(Exception):
  """Se reintentó una clave de idempotencia de traslado con contenido distinto."""


def _normalize_transfer_lines(lines: List[Dict[str, Any]]) -> List[Tuple[str, Decimal]]:
  """[(product_id, quantity)] ordenado por product_id, para comparar contenido."""
  normalized = [
    (str(line['product_id']), Decimal(str(line['quantity'])))
    for line in lines
  ]
  return sorted(normalized, key=lambda pair: pair[0])


def _stock_transfer_matches(
  transfer: StockTransfer,
  *,
  origin_location: StockLocation,
  destination_location: StockLocation,
  lines: List[Dict[str, Any]],
) -> bool:
  if transfer.origin_location_id != origin_location.pk:
    return False
  if transfer.destination_location_id != destination_location.pk:
    return False
  existing_lines = sorted(
    ((str(line.product_id), line.quantity) for line in transfer.lines.all()),
    key=lambda pair: pair[0],
  )
  return existing_lines == _normalize_transfer_lines(lines)


def _validate_transfer_shape(
  *,
  business: Business,
  origin_location: StockLocation,
  destination_location: StockLocation,
  lines: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
  if origin_location.pk == destination_location.pk:
    raise ValidationError('El origen y el destino del traslado deben ser ubicaciones distintas.')
  if origin_location.business_id != business.pk or destination_location.business_id != business.pk:
    raise ValidationError('Las ubicaciones del traslado deben pertenecer a este negocio.')
  if not origin_location.is_active or not destination_location.is_active:
    raise ValidationError('Las ubicaciones del traslado deben estar activas.')
  if not lines:
    raise ValidationError('El traslado debe incluir al menos un producto.')

  product_ids = [str(line['product_id']) for line in lines]
  if len(product_ids) != len(set(product_ids)):
    raise ValidationError('No se permiten renglones duplicados para el mismo producto.')

  resolved_lines: List[Dict[str, Any]] = []
  for line in lines:
    quantity = Decimal(str(line['quantity']))
    if quantity <= 0:
      raise ValidationError('La cantidad de cada renglón debe ser mayor a cero.')
    try:
      product = Product.objects.get(pk=line['product_id'], business=business)
    except Product.DoesNotExist as exc:
      raise ValidationError(
        f"Producto {line['product_id']} no encontrado en este negocio."
      ) from exc
    resolved_lines.append({'product': product, 'quantity': quantity})
  return resolved_lines


@transaction.atomic
def confirm_stock_transfer(
  *,
  business: Business,
  origin_location: StockLocation,
  destination_location: StockLocation,
  lines: List[Dict[str, Any]],
  idempotency_key: str,
  created_by=None,
) -> Tuple[StockTransfer, bool]:
  """
  Confirma un traslado de stock entre dos ubicaciones del mismo negocio.

  Descuenta el disponible (cantidad física - reservada) de cada producto en
  el origen y lo suma al destino, sin tocar reservas. Reutiliza
  register_stock_movement para la única escritura de saldo por renglón y
  ensure_stock_record para crear el saldo de destino de forma segura
  frente a concurrencia. Devuelve (traslado, created): created=False cuando
  la clave de idempotencia ya resolvió un traslado idéntico (reintento
  seguro, incluso ante reintentos simultáneos).
  """
  if not idempotency_key or not idempotency_key.strip():
    raise ValidationError('La clave de idempotencia es obligatoria.')
  idempotency_key = idempotency_key.strip()

  existing = (
    StockTransfer.objects
    .filter(business=business, idempotency_key=idempotency_key)
    .prefetch_related('lines')
    .first()
  )
  if existing is not None:
    if _stock_transfer_matches(
      existing,
      origin_location=origin_location,
      destination_location=destination_location,
      lines=lines,
    ):
      return existing, False
    raise StockTransferConflict(
      'Ya existe un traslado confirmado con esta clave de idempotencia y contenido distinto.'
    )

  resolved_lines = _validate_transfer_shape(
    business=business,
    origin_location=origin_location,
    destination_location=destination_location,
    lines=lines,
  )

  # Reserva atómica de la clave de idempotencia, en un savepoint propio: si
  # pierde la carrera contra un commit concurrente, revierte solo este
  # intento de insert (sin movimientos ni saldos creados todavía) y
  # devuelve/rechaza según corresponda.
  try:
    with transaction.atomic():
      transfer = StockTransfer.objects.create(
        business=business,
        origin_location=origin_location,
        destination_location=destination_location,
        created_by=created_by,
        idempotency_key=idempotency_key,
      )
  except IntegrityError:
    existing = (
      StockTransfer.objects
      .filter(business=business, idempotency_key=idempotency_key)
      .prefetch_related('lines')
      .first()
    )
    if existing is not None and _stock_transfer_matches(
      existing,
      origin_location=origin_location,
      destination_location=destination_location,
      lines=lines,
    ):
      return existing, False
    raise StockTransferConflict(
      'Ya existe un traslado confirmado con esta clave de idempotencia y contenido distinto.'
    )

  # Orden global de bloqueo (stock_lock_key): por (product_id, location_id),
  # sin distinguir origen/destino. Es el mismo orden que usa la venta, así
  # que traslados opuestos entre sí, o un traslado y una venta con renglones
  # en otro orden comercial, no cierran ciclos. ensure_stock_record (vía
  # lock_stock_records) crea el saldo de destino si todavía no existe.
  #
  # Antes de los saldos: lock compartido de las dos ubicaciones (bloque B),
  # para que una desactivación concurrente no deje un saldo en una ubicación
  # inactiva. La desactivación toma el mismo lock (exclusivo) en el mismo
  # orden: ubicación → saldos.
  lock_transfer_locations(origin_location, destination_location)
  stock_by_key = lock_stock_records(
    business,
    [
      (item['product'], location)
      for item in resolved_lines
      for location in (origin_location, destination_location)
    ],
  )

  for item in resolved_lines:
    product = item['product']
    quantity = item['quantity']
    origin_stock = stock_by_key[stock_lock_key(product.pk, origin_location.pk)]
    available = available_stock_quantity(origin_stock)
    if available < quantity:
      raise ValidationError(
        f'Stock insuficiente en el origen para {product.name}: '
        f'disponible {available}, solicitado {quantity}.'
      )

  for item in resolved_lines:
    product = item['product']
    quantity = item['quantity']

    out_movement, _ = register_stock_movement(
      business=business,
      product=product,
      movement_type=StockMovement.MovementType.OUT,
      quantity=quantity,
      note=f'Traslado a {destination_location.name}',
      created_by=created_by,
      reason='transfer',
      location=origin_location,
    )
    in_movement, _ = register_stock_movement(
      business=business,
      product=product,
      movement_type=StockMovement.MovementType.IN,
      quantity=quantity,
      note=f'Traslado desde {origin_location.name}',
      created_by=created_by,
      reason='transfer',
      location=destination_location,
    )
    out_movement.transfer = transfer
    out_movement.save(update_fields=['transfer'])
    in_movement.transfer = transfer
    in_movement.save(update_fields=['transfer'])

    StockTransferLine.objects.create(
      transfer=transfer,
      product=product,
      quantity=quantity,
      out_movement=out_movement,
      in_movement=in_movement,
    )

  return transfer, True
