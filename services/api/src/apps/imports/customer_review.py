"""IMP-2: «Datos por revisar» de un cliente importado de SH.

Los avisos se derivan de la traza (`ExternalSourceRecord.raw['review']`), que
conserva el estado técnico del origen y el valor original retenido. No se
guarda un estado aparte en el cliente:

- Un aviso sigue pendiente mientras el dato correspondiente del cliente esté
  vacío. Editar otra cosa (por ejemplo, solo el nombre) no lo resuelve; cargar
  el dato sí.
- La ficha muestra solo el motivo legible (`pending_review`). El valor
  original y el detalle técnico se consultan aparte, con `manage_customers`
  (`review_detail`): son los datos que hay que revisar para cargarlos.
- Un valor retenido nunca se usa para WhatsApp, envíos ni emparejamiento:
  solo vive en la traza.
"""
from __future__ import annotations

from typing import Any

from apps.customers.models import Customer

from .models import ExternalSourceRecord

FIELD_LABELS = {'document': 'Documento', 'phone': 'Teléfono', 'email': 'Email'}

REASONS = {
  'document_pending': (
    'No se cargó el documento: en el sistema anterior falta el número o el tipo no es reconocible. '
    'Confirmalo con el cliente antes de cargarlo.'
  ),
  'phone_not_normalizable': (
    'No se cargó el teléfono: en el sistema anterior tiene varios números o texto. '
    'Elegí el número correcto para que funcionen Turnos y WhatsApp.'
  ),
  'phone_two_fields': (
    'No se cargó el teléfono: el sistema anterior tenía dos teléfonos en campos distintos. Elegí cuál cargar.'
  ),
  'phone_several_numbers': (
    'No se cargó el teléfono: el sistema anterior tiene varios números en el mismo campo. Elegí cuál cargar.'
  ),
  'phone_too_few_digits': (
    'No se cargó el teléfono: en el sistema anterior tiene muy pocos dígitos y no se reconstruyó.'
  ),
  'email_invalid': (
    'No se cargó el email: en el sistema anterior no tiene un formato válido y no se corrigió.'
  ),
}


def _field_missing(customer: Customer, field: str) -> bool:
  if field == 'document':
    return not (customer.doc_type and customer.doc_number)
  return not getattr(customer, field)


def _record(customer: Customer) -> ExternalSourceRecord | None:
  return (
    ExternalSourceRecord.objects.filter(
      business_id=customer.business_id, customer=customer, entity=ExternalSourceRecord.Entity.CUSTOMER,
    )
    .select_related('first_batch')
    .first()
  )


def _pending_items(customer: Customer, record: ExternalSourceRecord | None) -> list[dict[str, Any]]:
  if record is None:
    return []
  items = record.raw.get('review') or []
  return [item for item in items if _field_missing(customer, item.get('field', ''))]


def pending_review(customer: Customer) -> list[dict[str, str]]:
  """Avisos pendientes con motivo legible (sin valores originales)."""
  return [
    {
      'field': item['field'],
      'label': FIELD_LABELS.get(item['field'], item['field']),
      'reason': REASONS.get(item.get('code', ''), 'Dato del sistema anterior pendiente de revisión.'),
    }
    for item in _pending_items(customer, _record(customer))
  ]


def review_detail(customer: Customer) -> dict[str, Any]:
  """Avisos pendientes con el valor original y el estado técnico del origen."""
  record = _record(customer)
  return {
    'source': None if record is None else {
      'system': record.system,
      'source_db': record.source_db,
      'source_id': record.source_id,
      'source_code': record.source_code,
      'batch_id': str(record.first_batch_id),
      'imported_at': record.created_at,
    },
    'items': [
      {
        'field': item['field'],
        'label': FIELD_LABELS.get(item['field'], item['field']),
        'reason': REASONS.get(item.get('code', ''), 'Dato del sistema anterior pendiente de revisión.'),
        'code': item.get('code', ''),
        'source_status': item.get('source_status', ''),
        'original': item.get('original'),
      }
      for item in _pending_items(customer, record)
    ],
  }
