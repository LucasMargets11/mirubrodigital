"""Precios y costos aprobados para el catálogo SH (contrato §19).

  # 1. Plantilla de revisión (no escribe en la base):
  python manage.py import_sh_prices plantilla --business <slug|id> --output <plantilla.csv>
  # 2. Simulación de la lista completada (deja un lote `simulated`):
  python manage.py import_sh_prices lista --business <slug|id> --file <lista.csv>
  # 3. Aplicación de esa misma lista, con el lote de simulación revisado:
  python manage.py import_sh_prices lista --business <slug|id> --file <lista.csv> \\
      --apply --confirm-database <NAME> --simulacion <lote>

Cargar precio no activa productos: la habilitación es un paso aparte.
"""
from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from apps.business.models import Business
from apps.imports import sh_prices
from apps.imports.models import ImportBatch


class Command(BaseCommand):
  help = 'Genera la plantilla o simula/aplica la lista de precios aprobados del catálogo SH.'

  def add_arguments(self, parser):
    parser.add_argument('stage', choices=['plantilla', 'lista'])
    parser.add_argument('--business', required=True, help='Slug o id del negocio.')
    parser.add_argument('--output', default='', help='plantilla: ruta del CSV a generar.')
    parser.add_argument('--file', default='', help='lista: CSV completado y aprobado.')
    parser.add_argument('--apply', action='store_true', help='Escribir. Sin esto, solo simula.')
    parser.add_argument('--confirm-database', default='', help='Nombre de la base conectada; obligatorio con --apply.')
    parser.add_argument('--simulacion', default='', help='Lote de simulación revisado; obligatorio con --apply.')
    parser.add_argument('--usuario', default='', help='Email del usuario de Mi Rubro que ejecuta (miembro con manage_products); obligatorio con --apply.')
    parser.add_argument('--report', default='', help='Ruta donde guardar el reporte JSON completo.')

  def handle(self, *args, **options):
    database = connection.settings_dict.get('NAME')
    business = self._business(options['business'])
    self.stdout.write(f'Base de datos: {database}')
    self.stdout.write(f'Negocio: {business.name} ({business.pk}, slug={business.slug})')

    if options['stage'] == 'plantilla':
      if not options['output']:
        raise CommandError('plantilla exige --output.')
      text = sh_prices.build_template(business)
      Path(options['output']).write_text(text, encoding='utf-8')
      rows = text.count('\n') - text.count('\n# ') - 2
      self.stdout.write(f'Plantilla: {options["output"]} · {rows} fichas · precio y costo vacíos')
      return

    if not options['file']:
      raise CommandError('lista exige --file.')
    if options['apply']:
      if options['confirm_database'] != database:
        raise CommandError(f'--apply exige --confirm-database {database!r} (base conectada). No se escribió nada.')
      if not options['simulacion']:
        raise CommandError('--apply exige --simulacion <lote> (la simulación revisada de este mismo archivo). No se escribió nada.')
    user = self._user(business, options['usuario']) if (options['apply'] or options['usuario']) else None
    self.stdout.write(f'Modo: {"APLICAR" if options["apply"] else "simulación"}')
    batch = sh_prices.run(
      business=business, path=Path(options['file']), apply=options['apply'],
      simulation_id=options['simulacion'] or None, user=user,
    )
    self._print(batch)
    if options['report']:
      Path(options['report']).write_text(json.dumps(self._report(batch), ensure_ascii=False, indent=2, default=str), encoding='utf-8')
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

  def _user(self, business: Business, email: str):
    from django.contrib.auth import get_user_model

    from apps.accounts.models import Membership
    from apps.accounts.rbac import permissions_for_service

    if not email:
      raise CommandError('--apply exige --usuario <email>: queda registrado como quien ejecutó. No se escribió nada.')
    user = get_user_model().objects.filter(email__iexact=email).first()
    membership = user and Membership.objects.filter(user=user, business=business).first()
    if membership is None:
      raise CommandError(f'{email} no es miembro de este negocio. No se escribió nada.')
    if not permissions_for_service('gestion', membership.role, business).get('manage_products'):
      raise CommandError(f'{email} no tiene permiso para modificar productos (manage_products). No se escribió nada.')
    return user

  def _print(self, batch: ImportBatch) -> None:
    self.stdout.write(f'Lote: {batch.pk} · estado {batch.status}')
    self.stdout.write(f'Archivo: {batch.file_name} sha256={batch.file_sha256}')
    approval = batch.declared_approval
    if approval:
      self.stdout.write(
        f'Lista: {approval["currency"]} · vigencia {approval["effective_date"]} · referencia «{approval["approval_reference"]}»'
      )
      self.stdout.write(f'Aprobación declarada en el archivo (no verificada): {approval["declared_by"]} · {approval["declared_at"]}')
    summary = batch.summary
    if summary:
      self.stdout.write(
        f'Precio: cargados {summary["price_set"]} · ya aprobados {summary["price_noop"]} · '
        f'siguen pendientes {summary["price_left_pending"]} · 0 retenidos {summary["price_zero_held"]}'
      )
      self.stdout.write(
        f'Costo: cargados {summary["cost_set"]} · ya aprobados {summary["cost_noop"]} · '
        f'siguen pendientes {summary["cost_left_pending"]} · 0 retenidos {summary["cost_zero_held"]}'
      )
      self.stdout.write(
        f'Bloqueantes {summary["blocking_rows"]} · ausentes del archivo {summary["absent_products"]} · '
        f'discontinuados con precio {summary["discontinued_priced"]} (siguen inactivos)'
      )
      self.stdout.write('Ningún producto se activa con esta carga.')
      if batch.mode == ImportBatch.Mode.DRY_RUN and batch.status == ImportBatch.Status.SIMULATED:
        if summary['blocking_rows']:
          self.stdout.write('Hay filas bloqueantes: este archivo no se puede aplicar. Corregilo y volvé a simular.')
        else:
          self.stdout.write(f'Para aplicar este mismo archivo: --apply --confirm-database <base> --usuario <email> --simulacion {batch.pk}')
    if batch.error_message:
      self.stdout.write(f'Motivo: {batch.error_message}')
    for issue in batch.issues[:20]:
      self.stdout.write(f'  - {issue["status"]} id={issue["source_id"]} sku={issue["code"]!r} precio={issue["price"]} costo={issue["cost"]}: {issue["detail"]}')
    if len(batch.issues) > 20:
      self.stdout.write(f'  … {len(batch.issues) - 20} más (usar --report).')

  @staticmethod
  def _report(batch: ImportBatch) -> dict:
    return {
      'batch_id': str(batch.pk), 'stage': batch.stage, 'status': batch.status, 'mode': batch.mode,
      'file_name': batch.file_name, 'file_sha256': batch.file_sha256, 'content_sha256': batch.content_sha256,
      'declared_approval': batch.declared_approval, 'created_by': batch.created_by_id,
      'row_count': batch.row_count, 'counts': batch.counts, 'summary': batch.summary, 'issues': batch.issues,
      'error_message': batch.error_message,
    }
