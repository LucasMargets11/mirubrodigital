"""P13: contención del importador XLSX anterior (Stock › Importar).

El importador `.xlsx` crea o actualiza productos emparejando por SKU o por
nombre y ajusta stock siempre en la ubicación principal, sin elegir destino.
Para dos clases de negocio eso es un riesgo que no se puede deshacer:

- con catálogo preparado desde SH (productos con traza `ExternalSourceRecord`):
  podría pisar nombres, precios o costos de productos aprobados, o crear
  duplicados por nombre;
- con más de una ubicación de stock (contando las inactivas, que se pueden
  reactivar): cargaría en la principal (Local) existencias de otra
  ubicación (Depósito).

Para esos negocios el flujo queda bloqueado en el servidor: subida, vista
previa y aplicación, incluida la aplicación de un job preparado antes de que
el negocio quedara restringido. El rechazo no escribe nada: no modifica el
job, ni productos, saldos o movimientos. El resto de los negocios conserva el
comportamiento actual.

Esto contiene el riesgo; no corrige los defectos internos del importador
(contrato de importación Chascomús, §16).
"""
from __future__ import annotations

from apps.business.models import Business

from .models import StockLocation

LEGACY_XLSX_IMPORT_BLOCKED = 'LEGACY_XLSX_IMPORT_BLOCKED'

BLOCKED_MESSAGE = (
  'La importación por Excel no está disponible para este negocio. '
  'Las existencias se cargan con el procedimiento por ubicación y catálogo aprobado.'
)

REASONS = {
  'sh_catalog': 'El catálogo de este negocio se preparó desde el sistema anterior y está aprobado: el Excel podría modificarlo.',
  'multiple_locations': 'Este negocio tiene más de una ubicación de stock y el Excel no permite elegir en cuál cargar.',
}


def legacy_xlsx_import_block_reasons(business: Business) -> list[str]:
  """Códigos de motivo por los que el importador XLSX anterior está bloqueado ([] = permitido)."""
  from apps.imports.models import ExternalSourceRecord

  reasons = []
  if ExternalSourceRecord.objects.filter(business=business, entity=ExternalSourceRecord.Entity.PRODUCT).exists():
    reasons.append('sh_catalog')
  if StockLocation.objects.filter(business=business).count() > 1:
    reasons.append('multiple_locations')
  return reasons


def blocked_payload(reasons: list[str]) -> dict:
  return {
    'detail': BLOCKED_MESSAGE,
    'code': LEGACY_XLSX_IMPORT_BLOCKED,
    'reasons': [{'code': code, 'message': REASONS[code]} for code in reasons],
  }
