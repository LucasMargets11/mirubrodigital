"""IMP-2: importa los clientes candidatos del Local de SH.

Simula por defecto. Para escribir hay que pasar --apply y repetir el nombre de
la base de datos conectada en --confirm-database (protección contra correr en
una base operativa por error).

  python manage.py import_sh_customers --business <slug|id> --sqlite <ruta.sqlite>
  python manage.py import_sh_customers --business <slug|id> --sqlite <ruta> --apply --confirm-database <NAME>

El reporte separa los perfiles retenidos (no bloquean) de los conflictos que
bloquean la aplicación y de los avisos informativos.
"""
from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from apps.business.models import Business
from apps.imports import sh_customers
from apps.imports.models import ImportBatch


def split_issues(batch: ImportBatch) -> dict[str, list]:
  held = [i for i in batch.issues if i['status'] == 'held']
  notices = [i for i in batch.issues if i['status'] in sh_customers.NOTICES]
  blocking = [i for i in batch.issues if i['status'] in sh_customers.BLOCKING]
  return {'held': held, 'blocking': blocking, 'notices': notices}


class Command(BaseCommand):
  help = 'Simula o aplica la importación de clientes candidatos del Local de SH (IMP-2).'

  def add_arguments(self, parser):
    parser.add_argument('--business', required=True, help='Slug o id del negocio destino.')
    parser.add_argument('--sqlite', required=True, help='Ruta a Local_preparacion_Mi_Rubro.sqlite (copia extraída).')
    parser.add_argument('--apply', action='store_true', help='Escribir. Sin esto, solo simula.')
    parser.add_argument('--confirm-database', default='', help='Nombre de la base conectada; obligatorio con --apply.')
    parser.add_argument('--accept-new-file', action='store_true',
                        help='Aceptar un contenido distinto del último lote aplicado (los cambios igual bloquean).')
    parser.add_argument('--report', default='', help='Ruta donde guardar el reporte JSON completo.')

  def handle(self, *args, **options):
    database = connection.settings_dict.get('NAME')
    business = self._business(options['business'])
    path = Path(options['sqlite'])
    if options['apply'] and options['confirm_database'] != database:
      raise CommandError(f'--apply exige --confirm-database {database!r} (base conectada). No se escribió nada.')

    self.stdout.write(f'Base de datos: {database}')
    self.stdout.write(f'Negocio: {business.name} ({business.pk}, slug={business.slug})')
    self.stdout.write(f'Modo: {"APLICAR" if options["apply"] else "simulación"}')

    batch = sh_customers.run(business=business, path=path, apply=options['apply'], accept_new_file=options['accept_new_file'])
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
    self.stdout.write(f'Contenido: sha256={batch.content_sha256} · perfiles={batch.row_count}')
    self.stdout.write(f'Conteos: {json.dumps(batch.counts, sort_keys=True)}')
    if batch.error_message:
      self.stdout.write(f'Motivo: {batch.error_message}')
    groups = split_issues(batch)
    titles = {
      'held': 'Retenidos (no bloquean, no se crean)',
      'blocking': 'Bloqueantes (impiden aplicar)',
      'notices': 'Avisos informativos (no bloquean)',
    }
    for key, title in titles.items():
      items = groups[key]
      self.stdout.write(f'{title}: {len(items)}')
      for issue in items[:20]:
        self.stdout.write(f'  - {issue["status"]} perfil={issue["source_id"]} código={issue["source_code"]} fichas={issue["cards"]}: {issue["detail"]}')
      if len(items) > 20:
        self.stdout.write(f'  … {len(items) - 20} más (usar --report).')

  @staticmethod
  def _report(batch: ImportBatch) -> dict:
    return {
      'batch_id': str(batch.pk), 'status': batch.status, 'mode': batch.mode,
      'file_name': batch.file_name, 'file_sha256': batch.file_sha256,
      'content_sha256': batch.content_sha256, 'row_count': batch.row_count,
      'counts': batch.counts, **split_issues(batch), 'error_message': batch.error_message,
    }
