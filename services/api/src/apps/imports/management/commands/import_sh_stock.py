"""IMP-3: correspondencia aprobada y apertura de existencias por ubicación.

Simula por defecto. Para escribir hay que pasar --apply y repetir el nombre de
la base de datos conectada en --confirm-database.

  python manage.py import_sh_stock correspondencia --business <slug|id> --file <correspondencia.csv>
  python manage.py import_sh_stock apertura --business <slug|id> --file <apertura.csv>
  … --apply --confirm-database <NAME>

La ubicación (por `ubicacion_id`), el origen, el corte y la aprobación declarada se leen de la
cabecera del archivo (contrato de importación Chascomús, §18).
"""
from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from apps.business.models import Business
from apps.imports import sh_stock
from apps.imports.models import ImportBatch

STAGES = {
  'correspondencia': sh_stock.run_correspondence,
  'apertura': sh_stock.run_opening,
}


class Command(BaseCommand):
  help = 'Simula o aplica la correspondencia aprobada o la apertura de existencias de una ubicación (IMP-3).'

  def add_arguments(self, parser):
    parser.add_argument('stage', choices=sorted(STAGES))
    parser.add_argument('--business', required=True, help='Slug o id del negocio destino.')
    parser.add_argument('--file', required=True, help='Archivo CSV UTF-8 con cabecera declarada.')
    parser.add_argument('--apply', action='store_true', help='Escribir. Sin esto, solo simula.')
    parser.add_argument('--confirm-database', default='', help='Nombre de la base conectada; obligatorio con --apply.')
    parser.add_argument('--report', default='', help='Ruta donde guardar el reporte JSON completo.')

  def handle(self, *args, **options):
    database = connection.settings_dict.get('NAME')
    business = self._business(options['business'])
    if options['apply'] and options['confirm_database'] != database:
      raise CommandError(f'--apply exige --confirm-database {database!r} (base conectada). No se escribió nada.')

    self.stdout.write(f'Base de datos: {database}')
    self.stdout.write(f'Negocio: {business.name} ({business.pk}, slug={business.slug})')
    self.stdout.write(f'Etapa: {options["stage"]} · modo {"APLICAR" if options["apply"] else "simulación"}')
    batch = STAGES[options['stage']](business=business, path=Path(options['file']), apply=options['apply'])
    self._print(batch)
    if options['report']:
      Path(options['report']).write_text(json.dumps(self._report(batch), ensure_ascii=False, indent=2), encoding='utf-8')
      self.stdout.write(f'Reporte: {options["report"]}')
    if batch.status in (ImportBatch.Status.REJECTED, ImportBatch.Status.FAILED):
      raise CommandError(f'Lote {batch.pk}: {batch.status}. {batch.error_message}')

  def _business(self, value: str) -> Business:
    business = Business.objects.filter(slug=value).first()
    if business is None and value.isdigit():
      business = Business.objects.filter(pk=int(value)).first()
    if business is None:
      raise CommandError(f'No existe el negocio {value!r}.')
    return business

  def _print(self, batch: ImportBatch) -> None:
    self.stdout.write(f'Lote: {batch.pk} · estado {batch.status}')
    self.stdout.write(f'Archivo: {batch.file_name} sha256={batch.file_sha256}')
    if batch.location_id:
      self.stdout.write(f'Ubicación: {batch.location.name} · origen {batch.source_db}')
    if batch.cutoff_text:
      self.stdout.write(f'Corte: {batch.cutoff_text}')
    if batch.declared_approval:
      approval = batch.declared_approval
      self.stdout.write(f'Aprobación declarada en el archivo (no verificada): {approval["declared_by"]} · {approval["declared_at"]}')
    self.stdout.write(f'Conteos: {json.dumps(batch.counts, sort_keys=True)}')
    summary = batch.summary
    if summary:
      scope = 'COMPLETA' if summary['complete'] else 'PARCIAL'
      self.stdout.write(
        f'Cobertura de la ubicación: {scope} · abiertas {summary["opened_rows"]} '
        f'(ceros contados {summary["opened_zero_rows"]}) · ya abiertas {summary["already_opened_rows"]} · '
        f'retenidas {summary["held_rows"]} · sin contar {summary["not_counted_rows"]} · '
        f'ausentes {summary["absent_products"]} · bloqueantes {summary["blocking_rows"]} · '
        f'productos con apertura {summary["products_with_opening"]} de {summary["location_products"]}'
      )
      if batch.status == ImportBatch.Status.APPLIED_PARTIAL:
        self.stdout.write('ATENCIÓN: apertura PARCIAL. No es el inventario completo de la ubicación.')
    if batch.error_message:
      self.stdout.write(f'Motivo: {batch.error_message}')
    for kind, label in (('blocking', 'Bloqueantes'), ('held', 'Retenidas'), ('info', 'Informativas')):
      issues = [i for i in batch.issues if i['kind'] == kind]
      if not issues:
        continue
      self.stdout.write(f'{label}: {len(issues)}')
      for issue in issues[:15]:
        self.stdout.write(f'  - {issue["status"]} id={issue["source_id"]} código={issue["code"]!r}: {issue["detail"]}')
        for movement in issue.get('movements', [])[:5]:
          marker = 'posterior al corte' if movement['after_cutoff'] else 'anterior al corte'
          self.stdout.write(f'      · {movement["type"]} {movement["quantity"]} {movement["created_at"]} ({marker})')
      if len(issues) > 15:
        self.stdout.write(f'  … {len(issues) - 15} más (usar --report).')

  @staticmethod
  def _report(batch: ImportBatch) -> dict:
    return {
      'batch_id': str(batch.pk), 'stage': batch.stage, 'status': batch.status, 'mode': batch.mode,
      'file_name': batch.file_name, 'file_sha256': batch.file_sha256, 'content_sha256': batch.content_sha256,
      'location': batch.location.name if batch.location_id else None, 'source_db': batch.source_db,
      'cutoff': batch.cutoff_text, 'declared_approval': batch.declared_approval,
      'row_count': batch.row_count, 'counts': batch.counts, 'summary': batch.summary, 'issues': batch.issues,
      'error_message': batch.error_message,
    }
