"""IMP-1: catálogo candidato del Local de SH → productos inactivos con precio pendiente.

Solo lee `catalogo_candidato` de la base SQLite de preparación del Local
(en modo solo lectura, columnas como texto). Crea productos inactivos, con el
SKU y el nombre exactos, sin barras, sin categoría, sin saldos ni movimientos,
y con precio y costo marcados como pendientes. Cada producto queda vinculado a
su ficha de origen por `ExternalSourceRecord`.

Contrato: docs/gestion-comercial/CONTRATO_IMPORTACION_CHASCOMUS.md (§7).

Clasificación de cada fila contra el negocio:
- create: no hay vínculo ni producto que coincida → se crea.
- noop: ya existe el vínculo con el mismo contenido → no se toca (aunque el
  producto se haya editado después en Mi Rubro).
- changed: existe el vínculo, pero la fila cambió → bloquea (IMP-1 no actualiza).
- conflict_sku / conflict_name: hay un producto sin vínculo con el mismo SKU
  (sin distinguir mayúsculas) o el mismo nombre → bloquea; nunca se vincula ni
  se modifica.
- conflict_code: el SKU ya está vinculado a otro id de origen → bloquea.
- error: la fila no cumple el formato → bloquea.
Además, un vínculo existente cuya ficha ya no está en el archivo → missing (bloquea).

Aplicar es todo o nada: con cualquier fila bloqueante no se escribe ningún
producto; un error a mitad de la carga revierte todo lo escrito.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.business.models import Business
from apps.catalog.models import Product

from .models import ExternalSourceRecord, ImportBatch

SYSTEM = 'sh'
SOURCE_DB = 'local'
STAGE = 'catalog'
TABLE = 'catalogo_candidato'
COLUMNS = [
  'sku', 'nombre', 'estado_catalogo', 'excluir_de_ventas_nuevas', 'barras_propuesto',
  'estado_barras', 'fabricante_sh', 'rubro_sh', 'subrubro_sh', 'id_sh',
]
KNOWN_STATES = {
  'candidate_local_catalog_not_import_approved',
  'history_only_discontinued_confirmed',
}
SKU_MAX = Product._meta.get_field('sku').max_length
NAME_MAX = Product._meta.get_field('name').max_length
BLOCKING = {'error', 'changed', 'conflict_sku', 'conflict_name', 'conflict_code', 'missing'}


class SourceFileError(Exception):
  """El archivo no es una base de preparación válida para esta etapa."""


@dataclass
class SourceRow:
  source_id: str
  sku: str
  name: str
  raw: dict[str, Any]
  content_sha256: str
  errors: list[str] = field(default_factory=list)


@dataclass
class Plan:
  file_name: str
  file_sha256: str
  content_sha256: str
  rows: list[SourceRow]
  actions: list[tuple[str, SourceRow | None, str]]  # (estado, fila, detalle)

  @property
  def counts(self) -> dict[str, int]:
    result: dict[str, int] = {}
    for status, _row, _detail in self.actions:
      result[status] = result.get(status, 0) + 1
    return result

  @property
  def blocking(self) -> bool:
    return any(status in BLOCKING for status, _row, _detail in self.actions)

  def issues(self) -> list[dict[str, str]]:
    return [
      {'status': status, 'source_id': row.source_id if row else '', 'sku': row.sku if row else '', 'detail': detail}
      for status, row, detail in self.actions
      if status != 'create' and status != 'noop'
    ]


def file_sha256(path: Path) -> str:
  digest = hashlib.sha256()
  with open(path, 'rb') as handle:
    for chunk in iter(lambda: handle.read(1 << 20), b''):
      digest.update(chunk)
  return digest.hexdigest()


def _canonical(value: Any) -> str:
  return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def read_source(path: Path) -> list[SourceRow]:
  """Lee la tabla del catálogo sin conversiones: texto exacto y tipos de SQLite."""
  if not path.is_file():
    raise SourceFileError(f'No existe el archivo {path}.')
  uri = f'file:{path.as_posix()}?mode=ro&immutable=1'
  try:
    connection = sqlite3.connect(uri, uri=True)
  except sqlite3.Error as exc:
    raise SourceFileError(f'No se pudo abrir la base SQLite: {exc}') from exc
  try:
    try:
      present = [row[1] for row in connection.execute(f'PRAGMA table_info("{TABLE}")')]
    except sqlite3.DatabaseError as exc:
      raise SourceFileError(f'El archivo no es una base SQLite válida: {exc}') from exc
    if not present:
      raise SourceFileError(f'La base no tiene la tabla «{TABLE}»: no es la base de preparación del Local.')
    missing = [column for column in COLUMNS if column not in present]
    if missing:
      raise SourceFileError(f'Faltan columnas en «{TABLE}»: {", ".join(missing)}.')
    select = ', '.join(f'"{c}", typeof("{c}")' for c in COLUMNS)
    cursor = connection.execute(f'SELECT {select} FROM "{TABLE}" ORDER BY rowid')
    rows: list[SourceRow] = []
    for record in cursor:
      values = {COLUMNS[i]: record[2 * i] for i in range(len(COLUMNS))}
      types = {COLUMNS[i]: record[2 * i + 1] for i in range(len(COLUMNS))}
      rows.append(_build_row(values, types))
    return rows
  finally:
    connection.close()


def _build_row(values: dict[str, Any], types: dict[str, str]) -> SourceRow:
  errors: list[str] = []
  raw_id = values['id_sh']
  if types['id_sh'] != 'integer':
    errors.append(f'id_sh no es entero ({types["id_sh"]}).')
  source_id = '' if raw_id is None else str(raw_id)

  sku = values['sku']
  if types['sku'] != 'text':
    # Un SKU guardado como número ya perdió sus ceros iniciales: no se repara.
    errors.append(f'sku no es texto ({types["sku"]}).')
    sku = '' if sku is None else str(sku)
  elif not sku:
    errors.append('sku vacío.')
  elif sku != sku.strip():
    errors.append('sku con espacios al principio o al final.')
  elif len(sku) > SKU_MAX:
    errors.append(f'sku supera {SKU_MAX} caracteres.')

  name = values['nombre']
  if types['nombre'] != 'text' or not (name or '').strip():
    errors.append('nombre vacío o no es texto.')
    name = '' if name is None else str(name)
  elif len(name) > NAME_MAX:
    errors.append(f'nombre supera {NAME_MAX} caracteres.')

  state = values['estado_catalogo']
  if state not in KNOWN_STATES:
    errors.append(f'estado_catalogo desconocido: {state!r}.')
  exclude = values['excluir_de_ventas_nuevas']
  if exclude not in (0, 1):
    errors.append(f'excluir_de_ventas_nuevas fuera de 0/1: {exclude!r}.')

  raw = {'values': values, 'types': types}
  return SourceRow(
    source_id=source_id,
    sku=sku,
    name=name,
    raw=raw,
    content_sha256=hashlib.sha256(_canonical(raw).encode('utf-8')).hexdigest(),
    errors=errors,
  )


def build_plan(*, business: Business, path: Path, rows: list[SourceRow] | None = None, digest: str | None = None) -> Plan:
  rows = read_source(path) if rows is None else rows
  digest = digest or file_sha256(path)
  content = hashlib.sha256('\n'.join(r.content_sha256 for r in rows).encode('ascii')).hexdigest()

  scope = dict(business=business, system=SYSTEM, source_db=SOURCE_DB, entity=ExternalSourceRecord.Entity.PRODUCT)
  records = list(ExternalSourceRecord.objects.filter(**scope))
  by_id = {r.source_id: r for r in records}
  by_code = {r.source_code: r for r in records}
  traced_product_ids = {r.product_id for r in records if r.product_id}

  untraced = Product.objects.filter(business=business).exclude(pk__in=traced_product_ids)
  sku_lookup: dict[str, Product] = {}
  name_lookup: dict[str, Product] = {}
  for product in untraced.only('id', 'sku', 'name'):
    if product.sku:
      sku_lookup.setdefault(product.sku.lower(), product)
    name_lookup.setdefault(' '.join(product.name.split()).lower(), product)

  actions: list[tuple[str, SourceRow | None, str]] = []
  seen_ids: dict[str, int] = {}
  seen_skus: dict[str, int] = {}
  for row in rows:
    seen_ids[row.source_id] = seen_ids.get(row.source_id, 0) + 1
    seen_skus[row.sku.lower()] = seen_skus.get(row.sku.lower(), 0) + 1

  for row in rows:
    if row.errors:
      actions.append(('error', row, ' '.join(row.errors)))
      continue
    if seen_ids[row.source_id] > 1:
      actions.append(('error', row, 'id_sh repetido en el archivo.'))
      continue
    if seen_skus[row.sku.lower()] > 1:
      actions.append(('error', row, 'SKU repetido en el archivo (sin distinguir mayúsculas).'))
      continue
    record = by_id.get(row.source_id)
    if record is not None:
      if record.source_code != row.sku or record.content_sha256 != row.content_sha256:
        actions.append(('changed', row, 'La ficha ya se importó con otro contenido; IMP-1 no actualiza.'))
      else:
        actions.append(('noop', row, ''))
      continue
    if row.sku in by_code:
      actions.append(('conflict_code', row, f'El SKU ya está vinculado a la ficha {by_code[row.sku].source_id}.'))
      continue
    existing = sku_lookup.get(row.sku.lower())
    if existing is not None:
      actions.append(('conflict_sku', row, f'Ya existe el producto «{existing.name}» con SKU «{existing.sku}» ({existing.pk}).'))
      continue
    existing = name_lookup.get(' '.join(row.name.split()).lower())
    if existing is not None:
      actions.append(('conflict_name', row, f'Ya existe el producto «{existing.name}» ({existing.pk}) sin vínculo de origen.'))
      continue
    actions.append(('create', row, ''))

  file_ids = set(seen_ids)
  for record in records:
    if record.source_id not in file_ids:
      actions.append(('missing', None, f'La ficha {record.source_id} ({record.source_code}) ya importada no está en este archivo.'))

  return Plan(file_name=path.name, file_sha256=digest, content_sha256=content, rows=rows, actions=actions)


def _last_applied_batch(business: Business) -> ImportBatch | None:
  return (
    ImportBatch.objects.filter(
      business=business, system=SYSTEM, source_db=SOURCE_DB, stage=STAGE,
      status__in=[ImportBatch.Status.APPLIED, ImportBatch.Status.NO_CHANGES],
    )
    .order_by('-started_at')
    .first()
  )


def _new_content_issue(business: Business, plan: Plan, accept_new_file: bool) -> str | None:
  last = _last_applied_batch(business)
  if last is None or last.content_sha256 == plan.content_sha256 or accept_new_file:
    return None
  return (
    f'El contenido difiere del último lote aplicado ({last.pk}, archivo {last.file_name}, '
    f'{last.content_sha256[:12]}…). Revisá el reporte y repetí con --accept-new-file si corresponde.'
  )


def _create_product(business: Business, row: SourceRow) -> Product:
  # Precio y costo: el 0 es el default del campo, no un dato; queda marcado
  # como pendiente. Activo nunca: ni candidatos ni discontinuados.
  return Product.objects.create(
    business=business,
    name=row.name,
    sku=row.sku,
    is_active=False,
    price_pending=True,
    cost_pending=True,
  )


def run(*, business: Business, path: Path, apply: bool, accept_new_file: bool = False, user=None) -> ImportBatch:
  """Simula (por defecto) o aplica la etapa de catálogo. Siempre deja un lote."""
  digest = file_sha256(path)
  batch = ImportBatch.objects.create(
    business=business, system=SYSTEM, source_db=SOURCE_DB, stage=STAGE,
    file_name=path.name, file_sha256=digest,
    mode=ImportBatch.Mode.APPLY if apply else ImportBatch.Mode.DRY_RUN,
    created_by=user if getattr(user, 'is_authenticated', False) else None,
  )
  try:
    rows = read_source(path)
    if not apply:
      plan = build_plan(business=business, path=path, rows=rows, digest=digest)
      issue = _new_content_issue(business, plan, accept_new_file)
      _finish(batch, plan, ImportBatch.Status.SIMULATED, error=issue or '')
      return batch

    with transaction.atomic():
      # Serializa importaciones del mismo negocio; el plan se rehace bajo el
      # lock para no aplicar lo que vio otra ejecución.
      Business.objects.select_for_update().get(pk=business.pk)
      plan = build_plan(business=business, path=path, rows=rows, digest=digest)
      issue = _new_content_issue(business, plan, accept_new_file)
      if plan.blocking or issue:
        reason = issue or 'Hay filas bloqueantes: no se aplicó ninguna.'
        _finish(batch, plan, ImportBatch.Status.REJECTED, error=reason)
        return batch
      created = 0
      for status, row, _detail in plan.actions:
        if status != 'create':
          continue
        product = _create_product(business, row)
        ExternalSourceRecord.objects.create(
          business=business, system=SYSTEM, source_db=SOURCE_DB,
          entity=ExternalSourceRecord.Entity.PRODUCT,
          source_id=row.source_id, source_code=row.sku,
          content_sha256=row.content_sha256, raw=row.raw,
          product=product, first_batch=batch,
        )
        created += 1
      _finish(batch, plan, ImportBatch.Status.APPLIED if created else ImportBatch.Status.NO_CHANGES)
    return batch
  except SourceFileError as exc:
    batch.status = ImportBatch.Status.REJECTED
    batch.error_message = str(exc)
    batch.finished_at = timezone.now()
    batch.save(update_fields=['status', 'error_message', 'finished_at'])
    return batch
  except Exception as exc:
    # La transacción ya revirtió productos y vínculos; el lote queda como
    # evidencia del intento fallido.
    batch.status = ImportBatch.Status.FAILED
    batch.error_message = f'{type(exc).__name__}: {exc}'
    batch.finished_at = timezone.now()
    batch.save(update_fields=['status', 'error_message', 'finished_at'])
    raise


def _finish(batch: ImportBatch, plan: Plan, status: str, *, error: str = '') -> None:
  batch.status = status
  batch.content_sha256 = plan.content_sha256
  batch.row_count = len(plan.rows)
  batch.counts = plan.counts
  batch.issues = plan.issues()
  batch.error_message = error
  batch.finished_at = timezone.now()
  batch.save(update_fields=[
    'status', 'content_sha256', 'row_count', 'counts', 'issues', 'error_message', 'finished_at',
  ])
