"""IMP-3: existencias aprobadas por ubicación (correspondencia + apertura).

Contrato: docs/gestion-comercial/CONTRATO_IMPORTACION_CHASCOMUS.md (§17–§18).

Dos etapas, cada una con su archivo CSV UTF-8 y su lote `ImportBatch`:

1. `stock_correspondence`: correspondencia aprobada, para una ubicación, entre
   el artículo de su base de origen y la ficha del catálogo (IMP-1), con la
   unidad aprobada del producto. Es la única vía de identificación: un SKU o
   un nombre iguales nunca vinculan un artículo del Depósito con un producto.
2. `stock_opening`: apertura de existencias de una ubicación a un corte con
   zona horaria explícita. Solo usa la correspondencia aprobada de esa
   ubicación. Cada producto se abre una sola vez por ubicación
   (`StockOpening`), sin importar el nombre del archivo ni el lote.

Ambas simulan por defecto. Aplicar es todo o nada y vuelve a validar dentro de
la transacción, después de tomar los locks en el orden global: negocio →
ubicación (FOR SHARE) → saldos (`stock_lock_key`).

La aprobación (quién y cuándo) es lo que declara el archivo: se registra tal
cual en el lote y no es una verificación hecha por el sistema.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.business.models import Business
from apps.inventory import services as inventory_services
from apps.inventory.models import ProductStock, StockLocation, StockMovement

from .models import ExternalSourceRecord, ImportBatch, StockCorrespondence, StockOpening

SYSTEM = 'sh'
SOURCE_DBS = {'local', 'deposito'}
CATALOG_SOURCE_DB = 'local'
STAGE_CORRESPONDENCE = 'stock_correspondence'
STAGE_OPENING = 'stock_opening'
FORMAT_CORRESPONDENCE = 'mirubro-correspondencia-stock-v1'
FORMAT_OPENING = 'mirubro-apertura-stock-v1'
CORRESPONDENCE_COLUMNS = ['id_sh', 'codigo_sh', 'id_catalogo', 'unidad']
OPENING_COLUMNS = ['id_sh', 'codigo_sh', 'cantidad', 'unidad', 'estado_conteo', 'observacion']
# Vocabulario cerrado de unidades aprobables. «litros» o «unidades» no son
# códigos: no se interpretan ni se convierten.
UNITS = {'unidad', 'litro', 'mililitro', 'kilogramo', 'gramo', 'metro', 'metro_cuadrado'}
COUNTED = 'contado'
NOT_COUNTED = 'sin_contar'
QUANTITY_RE = re.compile(r'^[0-9]+(\.[0-9]+)?$')
CENT = Decimal('0.01')
_qty_field = ProductStock._meta.get_field('quantity')
QUANTITY_MAX = Decimal(10) ** (_qty_field.max_digits - _qty_field.decimal_places) - CENT
OPENING_REASON = 'stock_opening'

CORRESPONDENCE_BLOCKING = {'error', 'changed', 'conflict_product', 'conflict_unit', 'unmatched_catalog'}
OPENING_BLOCKING = {'error', 'conflict_code', 'conflict_opening', 'stock_not_empty', 'prior_movements'}
# Retenidas: no se cargan ni bloquean el resto; quedan sin dato.
OPENING_HELD = {'unmatched', 'unit_unknown', 'unit_mismatch'}


class SourceFileError(Exception):
  """El archivo no cumple el formato o su cabecera no es válida para este negocio."""


class _Rejected(Exception):
  """Revierte la transacción de aplicación cuando la revalidación bloquea."""


# --------------------------------------------------------------------------- #
# Lectura
# --------------------------------------------------------------------------- #

@dataclass
class SourceFile:
  name: str
  file_sha256: str
  meta: dict[str, str]
  rows: list[dict[str, str]]
  content_sha256: str


def _canonical(value: Any) -> str:
  return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _sha(value: Any) -> str:
  return hashlib.sha256(_canonical(value).encode('utf-8')).hexdigest()


def read_file(path: Path, *, file_format: str, columns: list[str], required_meta: list[str]) -> SourceFile:
  """Lee la cabecera `# clave: valor` y las filas como texto exacto (sin conversiones)."""
  if not path.is_file():
    raise SourceFileError(f'No existe el archivo {path}.')
  data = path.read_bytes()
  try:
    text = data.decode('utf-8-sig')
  except UnicodeDecodeError as exc:
    raise SourceFileError(f'El archivo no es UTF-8: {exc}') from exc

  lines = text.splitlines()
  meta: dict[str, str] = {}
  index = 0
  while index < len(lines) and lines[index].startswith('#'):
    entry = lines[index][1:]
    if ':' not in entry:
      raise SourceFileError(f'Cabecera inválida en la línea {index + 1}: se espera «# clave: valor».')
    key, value = entry.split(':', 1)
    key = key.strip()
    if key in meta:
      raise SourceFileError(f'La clave de cabecera «{key}» está repetida.')
    meta[key] = value.strip()
    index += 1
  if meta.get('formato') != file_format:
    raise SourceFileError(f'El archivo no declara «# formato: {file_format}».')
  missing = [key for key in required_meta if not meta.get(key)]
  if missing:
    raise SourceFileError(f'Faltan datos de cabecera: {", ".join(missing)}.')

  reader = csv.reader(io.StringIO('\n'.join(lines[index:])), strict=True)
  try:
    records = [record for record in reader if record != []]
  except csv.Error as exc:
    raise SourceFileError(f'CSV inválido: {exc}') from exc
  if not records or records[0] != columns:
    raise SourceFileError(f'Las columnas deben ser exactamente: {",".join(columns)}.')
  rows = []
  for number, record in enumerate(records[1:], start=2):
    if len(record) != len(columns):
      raise SourceFileError(f'La fila {number} tiene {len(record)} columnas; se esperan {len(columns)}.')
    rows.append(dict(zip(columns, record)))
  content = _sha({'meta': {k: v for k, v in meta.items()}, 'rows': rows})
  return SourceFile(
    name=path.name, file_sha256=hashlib.sha256(data).hexdigest(), meta=meta, rows=rows, content_sha256=content,
  )


def _parse_instant(value: str, label: str) -> datetime:
  try:
    parsed = datetime.fromisoformat(value)
  except ValueError as exc:
    raise SourceFileError(f'{label} no es una fecha y hora ISO 8601: {value!r}.') from exc
  if parsed.tzinfo is None or parsed.utcoffset() is None:
    raise SourceFileError(f'{label} no declara zona horaria (por ejemplo, -03:00): {value!r}.')
  return parsed


def _source_db(meta: dict[str, str]) -> str:
  if meta.get('sistema') != SYSTEM:
    raise SourceFileError(f'«# sistema» debe ser {SYSTEM!r}.')
  source_db = meta.get('origen', '')
  if source_db not in SOURCE_DBS:
    raise SourceFileError(f'«# origen» debe ser uno de {sorted(SOURCE_DBS)}.')
  return source_db


def _location(business: Business, meta: dict[str, str]) -> tuple[StockLocation, list[str]]:
  """Resuelve la ubicación por su identificador estable (`ubicacion_id`), dentro del negocio.

  El nombre (`ubicacion`) es opcional e informativo: renombrar la ubicación no
  rompe la correspondencia ni habilita otra apertura, porque ambas se guardan
  por la FK. Si el nombre declarado difiere del actual, se informa.
  """
  raw = meta['ubicacion_id']
  try:
    location_id = uuid.UUID(raw)
  except ValueError as exc:
    raise SourceFileError(f'«# ubicacion_id» no es un identificador válido: {raw!r}.') from exc
  # Una ubicación de otro negocio no existe acá.
  location = StockLocation.objects.filter(business=business, pk=location_id).first()
  if location is None:
    raise SourceFileError(f'La ubicación {raw} no existe en este negocio.')
  if not location.is_active:
    raise SourceFileError(f'La ubicación «{location.name}» ({raw}) está inactiva.')
  notes = []
  declared = meta.get('ubicacion', '')
  if declared and declared != location.name:
    notes.append(f'El archivo nombra la ubicación «{declared}»; hoy se llama «{location.name}». Se usa el identificador.')
  return location, notes


def _declared_approval(meta: dict[str, str]) -> dict[str, Any]:
  at = _parse_instant(meta['aprobado_el'], '«# aprobado_el»')
  return {
    'declared_by': meta['aprobado_por'],
    'declared_at': at.isoformat(),
    'note': meta.get('nota', ''),
    # Declarado en el archivo: el sistema no verifica quién aprobó.
    'verified_by_system': False,
  }


# --------------------------------------------------------------------------- #
# Plan común
# --------------------------------------------------------------------------- #

@dataclass
class Action:
  status: str
  row: dict[str, str] | None
  detail: str = ''
  data: dict[str, Any] = field(default_factory=dict)


@dataclass
class Plan:
  source: SourceFile
  location: StockLocation
  source_db: str
  actions: list[Action]
  blocking_statuses: set[str]
  notes: list[str] = field(default_factory=list)
  location_products: int = 0
  opened_products: int = 0

  @property
  def counts(self) -> dict[str, int]:
    result: dict[str, int] = {}
    for action in self.actions:
      result[action.status] = result.get(action.status, 0) + 1
    return result

  @property
  def blocking(self) -> bool:
    return any(a.status in self.blocking_statuses for a in self.actions)

  def issues(self) -> list[dict[str, Any]]:
    quiet = {'create', 'noop', 'open', 'open_zero'}
    result = []
    for action in self.actions:
      if action.status in quiet:
        continue
      row = action.row or {}
      issue = {
        'status': action.status,
        'kind': 'blocking' if action.status in self.blocking_statuses else (
          'held' if action.status in OPENING_HELD else 'info'),
        'source_id': row.get('id_sh', action.data.get('source_id', '')),
        'code': row.get('codigo_sh', action.data.get('source_code', '')),
        'detail': action.detail,
      }
      if 'movements' in action.data:
        issue['movements'] = action.data['movements']
      result.append(issue)
    for note in self.notes:
      result.append({'status': 'location_name_differs', 'kind': 'info', 'source_id': '', 'code': '', 'detail': note})
    return result

  def opening_summary(self) -> dict[str, Any]:
    """Cobertura de la apertura: un lote aplicado no es, por sí, el inventario completo."""
    c = self.counts
    opened_rows = c.get('open', 0) + c.get('open_zero', 0)
    held_rows = sum(c.get(status, 0) for status in OPENING_HELD)
    blocking_rows = sum(c.get(status, 0) for status in self.blocking_statuses)
    with_opening = self.opened_products + opened_rows
    without_opening = self.location_products - with_opening
    return {
      'rows': len(self.source.rows),
      'opened_rows': opened_rows,
      'opened_zero_rows': c.get('open_zero', 0),
      'already_opened_rows': c.get('noop', 0),
      'held_rows': held_rows,
      'not_counted_rows': c.get('not_counted', 0),
      'blocking_rows': blocking_rows,
      'absent_products': c.get('absent', 0),
      'location_products': self.location_products,
      'products_with_opening': with_opening,
      'products_without_opening': without_opening,
      # Completa: nada retenido ni bloqueante y todo producto con
      # correspondencia en la ubicación tiene apertura.
      'complete': held_rows == 0 and blocking_rows == 0 and without_opening == 0,
    }


def _start_batch(business, path: Path, stage, *, apply, user, source: SourceFile | None = None) -> ImportBatch:
  digest = source.file_sha256 if source else (hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else '')
  return ImportBatch.objects.create(
    business=business, system=SYSTEM, source_db=(source.meta.get('origen', '') if source else '')[:16], stage=stage,
    file_name=path.name[:255], file_sha256=digest,
    mode=ImportBatch.Mode.APPLY if apply else ImportBatch.Mode.DRY_RUN,
    created_by=user if getattr(user, 'is_authenticated', False) else None,
  )


def _finish(batch: ImportBatch, plan: Plan | None, status: str, *, error: str = '') -> None:
  batch.status = status
  if plan is not None:
    batch.content_sha256 = plan.source.content_sha256
    batch.row_count = len(plan.source.rows)
    batch.counts = plan.counts
    batch.issues = plan.issues()
    if batch.stage == STAGE_OPENING:
      batch.summary = plan.opening_summary()
  batch.error_message = error
  batch.finished_at = timezone.now()
  batch.save(update_fields=[
    'status', 'content_sha256', 'row_count', 'counts', 'issues', 'summary', 'error_message', 'finished_at',
  ])


def _reject(batch: ImportBatch, message: str) -> ImportBatch:
  batch.status = ImportBatch.Status.REJECTED
  batch.error_message = message
  batch.finished_at = timezone.now()
  batch.save(update_fields=['status', 'error_message', 'finished_at'])
  return batch


def _fail(batch: ImportBatch, exc: Exception) -> None:
  batch.status = ImportBatch.Status.FAILED
  batch.error_message = f'{type(exc).__name__}: {exc}'
  batch.finished_at = timezone.now()
  batch.save(update_fields=['status', 'error_message', 'finished_at'])


def _lock_business(business: Business) -> None:
  """Serializa las ejecuciones de IMP-3 de un negocio sin bloquear a los escritores de stock."""
  Business.objects.select_for_update(no_key=True).only('pk').get(pk=business.pk)


def _counter(rows: list[dict[str, str]], key: str) -> dict[str, int]:
  seen: dict[str, int] = {}
  for row in rows:
    seen[row[key]] = seen.get(row[key], 0) + 1
  return seen


# --------------------------------------------------------------------------- #
# Etapa 1: correspondencia aprobada
# --------------------------------------------------------------------------- #

def read_correspondence(path: Path) -> SourceFile:
  return read_file(
    path, file_format=FORMAT_CORRESPONDENCE, columns=CORRESPONDENCE_COLUMNS,
    required_meta=['sistema', 'origen', 'ubicacion_id', 'aprobado_por', 'aprobado_el'],
  )


def _correspondence_content(source_db: str, row: dict[str, str]) -> dict[str, str]:
  return {'origen': source_db, **{key: row[key] for key in CORRESPONDENCE_COLUMNS}}


def build_correspondence_plan(*, business: Business, source: SourceFile) -> Plan:
  source_db = _source_db(source.meta)
  location, notes = _location(business, source.meta)
  _declared_approval(source.meta)

  catalog = {
    r.source_id: r for r in ExternalSourceRecord.objects.filter(
      business=business, system=SYSTEM, source_db=CATALOG_SOURCE_DB,
      entity=ExternalSourceRecord.Entity.PRODUCT, product__isnull=False,
    )
  }
  existing = list(StockCorrespondence.objects.filter(business=business, location=location, system=SYSTEM))
  by_source = {c.source_id: c for c in existing}
  by_product_here = {c.product_id: c for c in existing}
  units_elsewhere: dict[Any, StockCorrespondence] = {}
  for other in StockCorrespondence.objects.filter(business=business).exclude(location=location).select_related('location'):
    units_elsewhere.setdefault(other.product_id, other)

  ids = _counter(source.rows, 'id_sh')
  catalog_ids = _counter(source.rows, 'id_catalogo')
  actions: list[Action] = []
  for row in source.rows:
    errors = []
    for key in CORRESPONDENCE_COLUMNS:
      if not row[key] or row[key] != row[key].strip():
        errors.append(f'{key} vacío o con espacios al principio o al final.')
    if row['unidad'] and row['unidad'] not in UNITS:
      errors.append(f'unidad {row["unidad"]!r} no es un código aprobable ({", ".join(sorted(UNITS))}).')
    if ids[row['id_sh']] > 1:
      errors.append('id_sh repetido en el archivo.')
    if catalog_ids[row['id_catalogo']] > 1:
      errors.append('id_catalogo repetido: dos artículos no pueden corresponder al mismo producto en una ubicación.')
    if errors:
      actions.append(Action('error', row, ' '.join(errors)))
      continue
    record = catalog.get(row['id_catalogo'])
    if record is None:
      actions.append(Action('unmatched_catalog', row, f'No hay ficha del catálogo (IMP-1) con id {row["id_catalogo"]}.'))
      continue
    if source_db == CATALOG_SOURCE_DB and (row['id_sh'] != record.source_id or row['codigo_sh'] != record.source_code):
      actions.append(Action('error', row, f'En el Local el artículo es la propia ficha del catálogo ({record.source_id}, {record.source_code}).'))
      continue
    content = _sha(_correspondence_content(source_db, row))
    current = by_source.get(row['id_sh'])
    if current is not None:
      if current.content_sha256 == content:
        actions.append(Action('noop', row))
      else:
        actions.append(Action('changed', row, 'La correspondencia ya se aprobó con otro contenido; no se actualiza.'))
      continue
    taken = by_product_here.get(record.product_id)
    if taken is not None:
      actions.append(Action('conflict_product', row, f'El producto ya corresponde al artículo {taken.source_id} en esta ubicación.'))
      continue
    other = units_elsewhere.get(record.product_id)
    if other is not None and other.unit != row['unidad']:
      actions.append(Action('conflict_unit', row, f'El producto tiene unidad aprobada «{other.unit}» en {other.location.name}.'))
      continue
    actions.append(Action('create', row, data={'record': record, 'content': content}))
  return Plan(source=source, location=location, source_db=source_db, actions=actions, blocking_statuses=CORRESPONDENCE_BLOCKING, notes=notes)


def run_correspondence(*, business: Business, path: Path, apply: bool, user=None) -> ImportBatch:
  try:
    source = read_correspondence(path)
  except SourceFileError as exc:
    return _reject(_start_batch(business, path, STAGE_CORRESPONDENCE, apply=apply, user=user), str(exc))
  batch = _start_batch(business, path, STAGE_CORRESPONDENCE, apply=apply, user=user, source=source)
  try:
    plan = build_correspondence_plan(business=business, source=source)
    batch.location = plan.location
    batch.declared_approval = _declared_approval(source.meta)
    batch.save(update_fields=['location', 'declared_approval'])
    if not apply:
      _finish(batch, plan, ImportBatch.Status.SIMULATED)
      return batch
    try:
      with transaction.atomic():
        _lock_business(business)
        inventory_services.lock_active_locations([plan.location])
        plan = build_correspondence_plan(business=business, source=source)
        if plan.blocking:
          raise _Rejected()
        created = [
          StockCorrespondence(
            business=business, location=plan.location, system=SYSTEM, source_db=plan.source_db,
            source_id=a.row['id_sh'], source_code=a.row['codigo_sh'], product=a.data['record'].product,
            catalog_record=a.data['record'], unit=a.row['unidad'], content_sha256=a.data['content'],
            raw=_correspondence_content(plan.source_db, a.row), first_batch=batch,
          )
          for a in plan.actions if a.status == 'create'
        ]
        StockCorrespondence.objects.bulk_create(created)
    except _Rejected:
      _finish(batch, plan, ImportBatch.Status.REJECTED, error='Hay filas bloqueantes: no se aplicó ninguna.')
      return batch
    _finish(batch, plan, ImportBatch.Status.APPLIED if created else ImportBatch.Status.NO_CHANGES)
    return batch
  except SourceFileError as exc:
    return _reject(batch, str(exc))
  except Exception as exc:
    _fail(batch, exc)
    raise


# --------------------------------------------------------------------------- #
# Etapa 2: apertura por ubicación y corte
# --------------------------------------------------------------------------- #

def read_opening(path: Path) -> SourceFile:
  return read_file(
    path, file_format=FORMAT_OPENING, columns=OPENING_COLUMNS,
    required_meta=['sistema', 'origen', 'ubicacion_id', 'corte', 'aprobado_por', 'aprobado_el'],
  )


def parse_quantity(text: str, label: str = 'cantidad') -> tuple[Decimal | None, str]:
  """Decimal exacto: dígitos y punto decimal, ≥ 0, hasta 2 decimales, en rango (12,2).

  También lo usa la carga de precios (sh_prices), con `label` = precio/costo.
  """
  if not QUANTITY_RE.match(text):
    return None, f'{label} {text!r} con formato inválido: solo dígitos y punto decimal, sin signo ni separador de miles.'
  try:
    value = Decimal(text)
  except InvalidOperation:  # pragma: no cover - la expresión ya lo impide
    return None, f'{label} {text!r} con formato inválido.'
  if value != value.quantize(CENT):
    return None, f'{label} {text!r} tiene más de 2 decimales: no se redondea.'
  if value > QUANTITY_MAX:
    return None, f'{label} {text!r} supera el máximo ({QUANTITY_MAX}).'
  return value.quantize(CENT), ''


def _opening_content(cutoff: datetime, quantity: Decimal, unit: str) -> str:
  return _sha({'cutoff': cutoff.isoformat(), 'quantity': str(quantity), 'unit': unit})


def _movements_at(business: Business, location: StockLocation, product_ids: list) -> dict[Any, list[StockMovement]]:
  # Movimientos previos a PR3 no registran ubicación: cuentan como de la principal.
  where = Q(location=location)
  if location.is_primary:
    where |= Q(location__isnull=True)
  result: dict[Any, list[StockMovement]] = {}
  for movement in StockMovement.objects.filter(where, business=business, product_id__in=product_ids).order_by('created_at'):
    result.setdefault(movement.product_id, []).append(movement)
  return result


def build_opening_plan(*, business: Business, source: SourceFile) -> Plan:
  source_db = _source_db(source.meta)
  location, notes = _location(business, source.meta)
  cutoff = _parse_instant(source.meta['corte'], '«# corte»').astimezone(dt_timezone.utc)
  if cutoff > timezone.now():
    raise SourceFileError(f'El corte {source.meta["corte"]} es posterior al momento actual.')
  _declared_approval(source.meta)

  mappings = {
    c.source_id: c for c in StockCorrespondence.objects.filter(
      business=business, location=location, system=SYSTEM,
    ).select_related('product')
  }
  wrong_origin = [c.source_id for c in mappings.values() if c.source_db != source_db]
  if wrong_origin:
    raise SourceFileError(
      f'La correspondencia de «{location.name}» se aprobó para otro origen; el archivo declara «{source_db}».'
    )
  openings = {o.product_id: o for o in StockOpening.objects.filter(business=business, location=location)}
  product_ids = [c.product_id for c in mappings.values()]
  stocks = {s.product_id: s for s in ProductStock.objects.filter(business=business, location=location, product_id__in=product_ids)}
  movements = _movements_at(business, location, product_ids)

  ids = _counter(source.rows, 'id_sh')
  seen_products: set = set()
  actions: list[Action] = []
  for row in source.rows:
    mapping = mappings.get(row['id_sh'])
    if mapping is not None:
      # Figura en el archivo (aunque la fila tenga error): no es «ausente».
      seen_products.add(mapping.product_id)
    errors = []
    for key in ('id_sh', 'codigo_sh', 'estado_conteo'):
      if not row[key] or row[key] != row[key].strip():
        errors.append(f'{key} vacío o con espacios al principio o al final.')
    if ids.get(row['id_sh'], 0) > 1:
      errors.append('id_sh repetido en el archivo.')
    state = row['estado_conteo']
    quantity = None
    if state == COUNTED:
      if not row['unidad']:
        errors.append('unidad vacía: la unidad es obligatoria para una fila contada.')
      quantity, problem = parse_quantity(row['cantidad'])
      if problem:
        errors.append(problem)
    elif state == NOT_COUNTED:
      if row['cantidad']:
        errors.append('una fila sin contar no lleva cantidad.')
    elif state:
      errors.append(f'estado_conteo {state!r} desconocido ({COUNTED} o {NOT_COUNTED}).')
    if errors:
      actions.append(Action('error', row, ' '.join(errors)))
      continue

    if mapping is None:
      actions.append(Action('unmatched', row, 'Sin correspondencia aprobada para esta ubicación: la fila queda retenida.'))
      continue
    if row['codigo_sh'] != mapping.source_code:
      actions.append(Action('conflict_code', row, f'El código no coincide con el de la correspondencia aprobada ({mapping.source_code!r}).'))
      continue
    if state == NOT_COUNTED:
      actions.append(Action('not_counted', row, 'Sin contar: no se crea saldo ni movimiento.'))
      continue
    if row['unidad'] not in UNITS:
      actions.append(Action('unit_unknown', row, f'Unidad {row["unidad"]!r} desconocida: la fila queda retenida.'))
      continue
    if row['unidad'] != mapping.unit:
      actions.append(Action('unit_mismatch', row, f'Unidad {row["unidad"]!r} distinta de la aprobada ({mapping.unit!r}); no se convierte: la fila queda retenida.'))
      continue

    content = _opening_content(cutoff, quantity, mapping.unit)
    opened = openings.get(mapping.product_id)
    if opened is not None:
      if opened.content_sha256 == content:
        actions.append(Action('noop', row, data={'mapping': mapping}))
      else:
        actions.append(Action(
          'conflict_opening', row,
          f'Ya se abrió con {opened.quantity} {opened.unit} al corte {opened.cutoff_at.isoformat()} '
          f'(lote {opened.batch_id}); no se reemplaza.',
        ))
      continue
    stock = stocks.get(mapping.product_id)
    if stock is not None and (stock.quantity != 0 or stock.reserved_quantity != 0):
      actions.append(Action(
        'stock_not_empty', row,
        f'El saldo ya opera (físico {stock.quantity}, reservado {stock.reserved_quantity}); la apertura no lo sobrescribe.',
      ))
      continue
    previous = movements.get(mapping.product_id)
    if previous:
      after = [m for m in previous if m.created_at > cutoff]
      actions.append(Action(
        'prior_movements', row,
        f'Ya tiene {len(previous)} movimiento(s) en esta ubicación, {len(after)} posterior(es) al corte; '
        'la conciliación la decide el comercio.',
        data={'movements': [
          {'id': str(m.pk), 'type': m.movement_type, 'quantity': str(m.quantity), 'reason': m.reason,
           'created_at': m.created_at.isoformat(), 'after_cutoff': m.created_at > cutoff}
          for m in previous
        ]},
      ))
      continue
    actions.append(Action(
      'open' if quantity > 0 else 'open_zero', row,
      data={'mapping': mapping, 'quantity': quantity, 'content': content},
    ))

  for mapping in mappings.values():
    if mapping.product_id in seen_products:
      continue
    data = {'source_id': mapping.source_id, 'source_code': mapping.source_code}
    if mapping.product_id in openings:
      actions.append(Action('absent_opened', None, 'Ya abierto en un lote anterior; no figura en este archivo.', data=data))
    else:
      actions.append(Action('absent', None, 'Con correspondencia pero ausente del archivo: sin dato, no equivale a 0.', data=data))

  plan = Plan(
    source=source, location=location, source_db=source_db, actions=actions, blocking_statuses=OPENING_BLOCKING,
    notes=notes, location_products=len(mappings),
    opened_products=sum(1 for c in mappings.values() if c.product_id in openings),
  )
  plan.cutoff = cutoff  # type: ignore[attr-defined]
  return plan


def _apply_opening(business: Business, source: SourceFile, batch: ImportBatch, user) -> tuple[Plan, int]:
  # Orden global: negocio (serializa las importaciones) → ubicación (FOR
  # SHARE, espera una desactivación en curso) → saldos (stock_lock_key).
  # El negocio va con FOR NO KEY UPDATE, no FOR UPDATE: cualquier escritor de
  # stock inserta filas con FK al negocio (FOR KEY SHARE implícito) y, con
  # FOR UPDATE, un escritor que ya tiene un saldo bloqueado esperaría al
  # importador mientras este espera ese saldo (deadlock, visto en la prueba
  # de carrera).
  _lock_business(business)
  plan = build_opening_plan(business=business, source=source)
  inventory_services.lock_active_locations([plan.location])
  candidates = [a for a in plan.actions if a.status in ('open', 'open_zero')]
  inventory_services.lock_stock_records(business, [(a.data['mapping'].product, plan.location) for a in candidates])
  # Revalidación con los saldos ya bloqueados: un movimiento o una reserva
  # confirmados entre la simulación y este punto aparecen acá y bloquean.
  plan = build_opening_plan(business=business, source=source)
  if plan.blocking:
    raise _Rejected(plan)
  cutoff = plan.cutoff  # type: ignore[attr-defined]
  written = 0
  for action in plan.actions:
    if action.status not in ('open', 'open_zero'):
      continue
    mapping = action.data['mapping']
    movement = None
    if action.status == 'open':
      movement, _stock = inventory_services.register_stock_movement(
        business=business, product=mapping.product, movement_type=StockMovement.MovementType.IN,
        quantity=action.data['quantity'], location=plan.location, created_by=batch.created_by,
        reason=OPENING_REASON,
        note=f'Apertura de existencias al corte {source.meta["corte"]} (lote {batch.pk}).',
        metadata={'import_batch': str(batch.pk), 'cutoff_at': cutoff.isoformat(), 'source_id': mapping.source_id},
      )
    StockOpening.objects.create(
      business=business, location=plan.location, product=mapping.product, correspondence=mapping,
      cutoff_at=cutoff, quantity=action.data['quantity'], unit=mapping.unit, movement=movement,
      content_sha256=action.data['content'], raw=action.row, batch=batch,
    )
    written += 1
  return plan, written


def run_opening(*, business: Business, path: Path, apply: bool, user=None) -> ImportBatch:
  try:
    source = read_opening(path)
  except SourceFileError as exc:
    return _reject(_start_batch(business, path, STAGE_OPENING, apply=apply, user=user), str(exc))
  batch = _start_batch(business, path, STAGE_OPENING, apply=apply, user=user, source=source)
  try:
    plan = build_opening_plan(business=business, source=source)
    batch.location = plan.location
    batch.cutoff_at = plan.cutoff  # type: ignore[attr-defined]
    batch.cutoff_text = source.meta['corte']
    batch.declared_approval = _declared_approval(source.meta)
    batch.save(update_fields=['location', 'cutoff_at', 'cutoff_text', 'declared_approval'])
    if not apply:
      _finish(batch, plan, ImportBatch.Status.SIMULATED)
      return batch
    try:
      with transaction.atomic():
        plan, written = _apply_opening(business, source, batch, user)
    except _Rejected as rejected:
      _finish(batch, rejected.args[0], ImportBatch.Status.REJECTED, error='Hay filas bloqueantes: no se aplicó ninguna.')
      return batch
    except SourceFileError as exc:
      return _reject(batch, str(exc))
    except ValidationError as exc:
      # Ubicación desactivada en paralelo (lock_active_locations) u otra
      # validación de inventario: la transacción revirtió todo.
      return _reject(batch, ' '.join(exc.messages))
    if not written:
      status = ImportBatch.Status.NO_CHANGES
    elif plan.opening_summary()['complete']:
      status = ImportBatch.Status.APPLIED
    else:
      # Se escribió, pero la ubicación no quedó con todo su inventario abierto.
      status = ImportBatch.Status.APPLIED_PARTIAL
    _finish(batch, plan, status)
    return batch
  except SourceFileError as exc:
    return _reject(batch, str(exc))
  except Exception as exc:
    _fail(batch, exc)
    raise
