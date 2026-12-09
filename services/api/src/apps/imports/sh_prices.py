"""Carga de precios y costos aprobados sobre el catálogo SH (IMP-1).

Contrato: docs/gestion-comercial/CONTRATO_IMPORTACION_CHASCOMUS.md (§19).

- **Plantilla** (`build_template`): una fila por ficha del catálogo con su
  `id_sh` (identificador estable de la traza IMP-1). El SKU, el nombre y el
  estado son informativos. Precio y costo van **vacíos**: nunca se rellenan con
  0 ni con valores de SH.
- **Lista aprobada** (`run`): mismo CSV completado, con la cabecera declarada
  (moneda, vigencia, referencia y aprobación). El producto se resuelve solo
  por la traza (`ExternalSourceRecord`), nunca por SKU ni nombre.

Reglas por campo (precio y costo, cada uno por separado):
- vacío → no se toca nada (sigue pendiente o conserva su valor);
- 0 explícito → retenido: con las reglas vigentes (`catalog/serializers.py`)
  solo un valor > 0 resuelve un pendiente, así que el 0 no se carga y el
  pendiente sigue. No cambia la política global de precios 0;
- primera aprobación de un campo pendiente → se carga y se limpia el
  pendiente (el precio fija `price_confirmed_at`, como la API);
- el mismo valor ya aprobado por esta vía → `noop`, aunque el producto se haya
  editado después en Mi Rubro (la edición se conserva);
- otro valor para un campo ya aprobado por esta vía → `changed`, bloquea;
- campo sin pendiente y sin aprobación previa por esta vía (se cargó a mano)
  → `conflict_manual`, bloquea: no se pisa.

Nunca activa productos ni toca SKU, nombre, barras, categoría, clientes,
stock ni reservas. Simula por defecto. Aplicar exige el lote de simulación:
dentro de la transacción, con los productos bloqueados, el plan se rehace y
se compara con el simulado; cualquier cambio desde la simulación rechaza.
"""
from __future__ import annotations

import csv
import hashlib
import io
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.business.models import Business
from apps.catalog.models import Product

from .models import ExternalSourceRecord, ImportBatch, ProductPriceApproval
from .sh_stock import (
  SourceFile,
  SourceFileError,
  _Rejected,
  _counter,
  _declared_approval,
  _fail,
  _lock_business,
  _reject,
  _sha,
  parse_quantity,
  read_file,
)

SYSTEM = 'sh'
SOURCE_DB = 'local'
STAGE = 'price'
FORMAT = 'mirubro-precios-v1'
CURRENCY = 'ARS'
COLUMNS = ['id_sh', 'sku', 'nombre', 'estado_catalogo', 'precio', 'costo', 'observacion']
REQUIRED_META = ['sistema', 'origen', 'moneda', 'vigencia', 'referencia_aprobacion', 'aprobado_por', 'aprobado_el']
DISCONTINUED = 'history_only_discontinued_confirmed'
# Estados de campo que bloquean el archivo entero.
FIELD_BLOCKING = {'changed', 'conflict_manual'}


# --------------------------------------------------------------------------- #
# Plantilla
# --------------------------------------------------------------------------- #

def _catalog_records(business: Business) -> list[ExternalSourceRecord]:
  records = ExternalSourceRecord.objects.filter(
    business=business, system=SYSTEM, source_db=SOURCE_DB,
    entity=ExternalSourceRecord.Entity.PRODUCT, product__isnull=False,
  ).select_related('product')
  return sorted(records, key=lambda r: (len(r.source_id), r.source_id))


def _catalog_state(record: ExternalSourceRecord) -> str:
  return str((record.raw.get('values') or {}).get('estado_catalogo') or '')


def build_template(business: Business) -> str:
  """CSV de revisión: identificador estable, datos informativos y precio/costo vacíos."""
  out = io.StringIO()
  for key in ('formato', 'sistema', 'origen', 'moneda', 'vigencia', 'referencia_aprobacion', 'aprobado_por', 'aprobado_el', 'nota'):
    value = {'formato': FORMAT, 'sistema': SYSTEM, 'origen': SOURCE_DB, 'moneda': CURRENCY}.get(key, '')
    out.write(f'# {key}: {value}\n')
  writer = csv.writer(out, lineterminator='\n')
  writer.writerow(COLUMNS)
  for record in _catalog_records(business):
    # SKU de la traza (texto exacto de SH, con ceros iniciales); nombre actual.
    writer.writerow([record.source_id, record.source_code, record.product.name, _catalog_state(record), '', '', ''])
  return out.getvalue()


# --------------------------------------------------------------------------- #
# Lectura y plan
# --------------------------------------------------------------------------- #

def read_price_list(path: Path) -> SourceFile:
  return read_file(path, file_format=FORMAT, columns=COLUMNS, required_meta=REQUIRED_META)


def _effective_date(meta: dict[str, str]) -> date:
  try:
    value = date.fromisoformat(meta['vigencia'])
  except ValueError as exc:
    raise SourceFileError(f'«# vigencia» no es una fecha AAAA-MM-DD: {meta["vigencia"]!r}.') from exc
  if value > timezone.localdate():
    raise SourceFileError(f'La vigencia {value.isoformat()} es futura: no se carga una lista que todavía no rige.')
  return value


def _check_meta(meta: dict[str, str]) -> None:
  if meta.get('sistema') != SYSTEM or meta.get('origen') != SOURCE_DB:
    raise SourceFileError(f'«# sistema» y «# origen» deben ser {SYSTEM!r} y {SOURCE_DB!r} (catálogo del Local).')
  if meta.get('moneda') != CURRENCY:
    raise SourceFileError(f'«# moneda» debe ser {CURRENCY}: Mi Rubro guarda precios en pesos, sin conversión.')
  _effective_date(meta)
  _declared_approval(meta)


@dataclass
class FieldOutcome:
  status: str
  value: Decimal | None
  detail: str = ''


@dataclass
class RowAction:
  row: dict[str, str]
  status: str  # error | blocking | write | noop
  detail: str = ''
  record: ExternalSourceRecord | None = None
  price: FieldOutcome | None = None
  cost: FieldOutcome | None = None
  notes: list[str] = field(default_factory=list)


@dataclass
class PricePlan:
  source: SourceFile
  actions: list[RowAction]
  absent: list[ExternalSourceRecord]
  plan_sha256: str

  @property
  def blocking(self) -> bool:
    return any(a.status in ('error', 'blocking') for a in self.actions)

  @property
  def counts(self) -> dict[str, int]:
    result: dict[str, int] = {}

    def bump(key):
      result[key] = result.get(key, 0) + 1

    for action in self.actions:
      bump(f'row_{action.status}')
      for name in ('price', 'cost'):
        outcome = getattr(action, name)
        if outcome is not None:
          bump(f'{name}_{outcome.status}')
    if self.absent:
      result['absent'] = len(self.absent)
    return result

  def issues(self) -> list[dict[str, Any]]:
    result = []
    for action in self.actions:
      details = []
      if action.detail:
        details.append(action.detail)
      for name in ('price', 'cost'):
        outcome = getattr(action, name)
        if outcome is not None and outcome.detail:
          details.append(outcome.detail)
      details += action.notes
      if action.status == 'write' and not details:
        continue
      if action.status == 'noop' and not details:
        continue
      result.append({
        'status': action.status,
        'kind': 'blocking' if action.status in ('error', 'blocking') else 'info',
        'source_id': action.row.get('id_sh', ''), 'code': action.row.get('sku', ''),
        'price': action.price.status if action.price else '', 'cost': action.cost.status if action.cost else '',
        'detail': ' '.join(details),
      })
    return result

  def summary(self, business: Business) -> dict[str, Any]:
    c = self.counts
    pending_now = sum(1 for r in _catalog_records(business) if r.product.price_pending)
    discontinued_priced = sum(
      1 for a in self.actions
      if a.status == 'write' and a.price and a.price.status == 'set' and _catalog_state(a.record) == DISCONTINUED
    )
    return {
      'rows': len(self.source.rows),
      'price_set': c.get('price_set', 0),
      'price_noop': c.get('price_noop', 0),
      'price_left_pending': c.get('price_pending', 0),
      'price_zero_held': c.get('price_zero_held', 0),
      'cost_set': c.get('cost_set', 0),
      'cost_noop': c.get('cost_noop', 0),
      'cost_left_pending': c.get('cost_pending', 0),
      'cost_zero_held': c.get('cost_zero_held', 0),
      'blocking_rows': c.get('row_error', 0) + c.get('row_blocking', 0),
      'absent_products': c.get('absent', 0),
      'discontinued_priced': discontinued_priced,
      # Productos del catálogo SH con precio pendiente antes de este lote; el
      # pendiente que queda después = este número − price_set.
      'catalog_price_pending_before': pending_now,
      'plan_sha256': self.plan_sha256,
    }


def _field_outcome(name: str, text: str, *, pending: bool, current: Decimal, approved: ProductPriceApproval | None) -> FieldOutcome:
  label = 'precio' if name == 'price' else 'costo'
  value = None
  if text:
    value, _problem = parse_quantity(text, label)  # el formato ya se validó
  if value is None:
    return FieldOutcome('pending' if pending else 'omitted', None)
  if approved is not None:
    previous = getattr(approved, name)
    if previous == value:
      return FieldOutcome('noop', value)
    return FieldOutcome('changed', value, f'El {label} ya se aprobó en {previous} (lote {approved.batch_id}); no se reemplaza.')
  if value == 0:
    return FieldOutcome(
      'zero_held', value,
      f'{label.capitalize()} 0 explícito: con las reglas vigentes solo un valor mayor que 0 aprueba un pendiente; '
      'no se carga y el dato sigue pendiente.' if pending else
      f'{label.capitalize()} 0 explícito: no se carga.',
    )
  if pending:
    return FieldOutcome('set', value)
  return FieldOutcome(
    'conflict_manual', value,
    f'El {label} ya está cargado en Mi Rubro ({current}) por otra vía; no se pisa.',
  )


def build_plan(*, business: Business, source: SourceFile) -> PricePlan:
  _check_meta(source.meta)
  records = {r.source_id: r for r in _catalog_records(business)}
  price_approved = {
    a.product_id: a for a in ProductPriceApproval.objects.filter(business=business, price__isnull=False)
  }
  cost_approved = {
    a.product_id: a for a in ProductPriceApproval.objects.filter(business=business, cost__isnull=False)
  }
  ids = _counter(source.rows, 'id_sh')
  seen: set[str] = set()
  actions: list[RowAction] = []
  for row in source.rows:
    seen.add(row['id_sh'])
    errors = []
    if not row['id_sh'] or row['id_sh'] != row['id_sh'].strip():
      errors.append('id_sh vacío o con espacios al principio o al final.')
    if ids.get(row['id_sh'], 0) > 1:
      errors.append('id_sh repetido en el archivo.')
    for column, label in (('precio', 'precio'), ('costo', 'costo')):
      if row[column]:
        _value, problem = parse_quantity(row[column], label)
        if problem:
          errors.append(problem)
    record = records.get(row['id_sh'])
    if record is None and not errors:
      errors.append('No hay ficha del catálogo SH de este negocio con ese id_sh (el producto se resuelve solo por la traza).')
    if errors:
      actions.append(RowAction(row, 'error', ' '.join(errors), record=record))
      continue
    product = record.product
    notes = []
    if row['sku'] != record.source_code:
      notes.append(f'El SKU del archivo ({row["sku"]!r}) difiere del de la traza ({record.source_code!r}); se usa el id_sh y el SKU no cambia.')
    if _catalog_state(record) == DISCONTINUED:
      notes.append('Discontinuado: sigue inactivo.')
    price = _field_outcome('price', row['precio'], pending=product.price_pending, current=product.price, approved=price_approved.get(product.pk))
    cost = _field_outcome('cost', row['costo'], pending=product.cost_pending, current=product.cost, approved=cost_approved.get(product.pk))
    if price.status in FIELD_BLOCKING or cost.status in FIELD_BLOCKING:
      status = 'blocking'
    elif price.status == 'set' or cost.status == 'set':
      status = 'write'
    else:
      status = 'noop'
    actions.append(RowAction(row, status, record=record, price=price, cost=cost, notes=notes))
  absent = [r for sid, r in records.items() if sid not in seen]

  # Huella del plan y del estado de cada producto: si algo cambia entre la
  # simulación y la aplicación (precio, costo, pendientes o cualquier edición
  # del producto), la huella cambia y la aplicación se rechaza.
  state = []
  for action in actions:
    product = action.record.product if action.record else None
    state.append([
      action.row.get('id_sh'), action.status,
      action.price.status if action.price else '', action.cost.status if action.cost else '',
      None if product is None else [str(product.pk), str(product.price), str(product.cost), product.price_pending,
                                     product.cost_pending, product.is_active, product.sku, product.name, product.barcode,
                                     str(product.category_id), product.updated_at.isoformat()],
    ])
  plan_sha = _sha({'content': source.content_sha256, 'state': state, 'absent': sorted(r.source_id for r in absent)})
  return PricePlan(source=source, actions=actions, absent=absent, plan_sha256=plan_sha)


# --------------------------------------------------------------------------- #
# Aplicación
# --------------------------------------------------------------------------- #

def _start(business: Business, path: Path, *, apply: bool, user, source: SourceFile | None) -> ImportBatch:
  digest = source.file_sha256 if source else (hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else '')
  return ImportBatch.objects.create(
    business=business, system=SYSTEM, source_db=SOURCE_DB, stage=STAGE,
    file_name=path.name[:255], file_sha256=digest,
    mode=ImportBatch.Mode.APPLY if apply else ImportBatch.Mode.DRY_RUN,
    created_by=user if getattr(user, 'is_authenticated', False) else None,
  )


def _finish(batch: ImportBatch, business: Business, plan: PricePlan, status: str, *, error: str = '', summary=None) -> None:
  batch.status = status
  batch.content_sha256 = plan.source.content_sha256
  batch.row_count = len(plan.source.rows)
  batch.counts = plan.counts
  batch.issues = plan.issues()
  batch.summary = summary if summary is not None else plan.summary(business)
  batch.error_message = error
  batch.finished_at = timezone.now()
  batch.save(update_fields=[
    'status', 'content_sha256', 'row_count', 'counts', 'issues', 'summary', 'error_message', 'finished_at',
  ])


def _write_row(business: Business, batch: ImportBatch, action: RowAction, meta: dict[str, str], now) -> None:
  product = action.record.product
  fields: dict[str, Any] = {'updated_at': now}
  approved_price = action.price.value if action.price.status == 'set' else None
  approved_cost = action.cost.value if action.cost.status == 'set' else None
  if approved_price is not None:
    fields.update(price=approved_price, price_pending=False, price_confirmed_at=now)
  if approved_cost is not None:
    fields.update(cost=approved_cost, cost_pending=False)
  # update() acotado a estos campos: nunca toca is_active, SKU, nombre,
  # barras ni categoría, ni pisa otros campos con una copia vieja.
  Product.objects.filter(pk=product.pk, business=business).update(**fields)
  ProductPriceApproval.objects.create(
    business=business, product=product, catalog_record=action.record, batch=batch,
    currency=meta['moneda'], effective_date=_effective_date(meta), approval_reference=meta['referencia_aprobacion'],
    price=approved_price, cost=approved_cost,
    previous_price=product.price, previous_cost=product.cost,
    previous_price_pending=product.price_pending, previous_cost_pending=product.cost_pending,
    raw=action.row,
  )


def _simulation_for(business: Business, simulation_id, source: SourceFile) -> ImportBatch:
  batch = ImportBatch.objects.filter(pk=simulation_id, business=business, stage=STAGE).first()
  if batch is None or batch.mode != ImportBatch.Mode.DRY_RUN or batch.status != ImportBatch.Status.SIMULATED:
    raise SourceFileError(f'El lote {simulation_id} no es una simulación de precios de este negocio.')
  if batch.content_sha256 != source.content_sha256:
    raise SourceFileError('El archivo no es el mismo que se simuló (contenido distinto): simulá de nuevo.')
  return batch


def run(*, business: Business, path: Path, apply: bool, simulation_id=None, user=None) -> ImportBatch:
  """Simula (por defecto) o aplica la lista. Aplicar exige `simulation_id`."""
  try:
    source = read_price_list(path)
  except SourceFileError as exc:
    return _reject(_start(business, path, apply=apply, user=user, source=None), str(exc))
  batch = _start(business, path, apply=apply, user=user, source=source)
  try:
    plan = build_plan(business=business, source=source)
    batch.declared_approval = {
      **_declared_approval(source.meta),
      'currency': source.meta['moneda'], 'effective_date': source.meta['vigencia'],
      'approval_reference': source.meta['referencia_aprobacion'],
    }
    batch.save(update_fields=['declared_approval'])
    if not apply:
      _finish(batch, business, plan, ImportBatch.Status.SIMULATED)
      return batch
    if simulation_id is None:
      raise SourceFileError('Aplicar exige el lote de simulación revisado (--simulacion).')
    simulation = _simulation_for(business, simulation_id, source)
    try:
      with transaction.atomic():
        _lock_business(business)
        product_ids = [a.record.product_id for a in plan.actions if a.record is not None]
        # Bloqueo de los productos de la lista (NO KEY UPDATE: no choca con las
        # ventas, que solo los referencian). Una edición en curso espera, y una
        # confirmada antes aparece en el plan que se rehace abajo.
        list(Product.objects.select_for_update(no_key=True).filter(pk__in=product_ids).order_by('pk').values_list('pk', flat=True))
        plan = build_plan(business=business, source=source)
        if plan.blocking:
          raise _Rejected(plan, 'Hay filas bloqueantes: no se aplicó ninguna.')
        if plan.plan_sha256 != simulation.summary.get('plan_sha256'):
          raise _Rejected(plan, f'El catálogo cambió desde la simulación {simulation.pk}: no se aplicó nada. Simulá de nuevo y revisá.')
        summary = plan.summary(business)
        now = timezone.now()
        written = 0
        for action in plan.actions:
          if action.status == 'write':
            _write_row(business, batch, action, source.meta, now)
            written += 1
    except _Rejected as rejected:
      rejected_plan, message = rejected.args
      _finish(batch, business, rejected_plan, ImportBatch.Status.REJECTED, error=message)
      return batch
    summary['simulation_batch'] = str(simulation.pk)
    _finish(batch, business, plan, ImportBatch.Status.APPLIED if written else ImportBatch.Status.NO_CHANGES, summary=summary)
    return batch
  except SourceFileError as exc:
    return _reject(batch, str(exc))
  except Exception as exc:
    _fail(batch, exc)
    raise
