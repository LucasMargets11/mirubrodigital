"""IMP-2: clientes candidatos del Local de SH → `customers.Customer`.

Solo lee `clientes_candidatos` y `vinculos_clientes_sh` de la base SQLite de
preparación del Local (solo lectura, con un autorizador de SQLite que impide
leer cualquier otra tabla: las cuentas y saldos nunca se leen). Crea un
cliente por perfil SH, aunque el nombre se repita, y una traza por perfil
(`entity='customer'`) y por cada ficha SH unificada en él
(`entity='customer_card'`).

Contrato: docs/gestion-comercial/CONTRATO_IMPORTACION_CHASCOMUS.md (§14–§15).

Mapeo (sin inventar valores):
- `type = ''` (Sin informar) y `tax_condition = ''`: el origen no los informa.
- Documento solo si el origen lo da como candidato; si no, vacío y aviso.
- Teléfono solo si es texto preservado que normaliza con la regla de Turnos
  (`customers.phone`); si no, no se escribe: queda en la traza y en el aviso.
- Email solo si el origen lo da como candidato de formato básico.
- Ningún consentimiento ni preferencia de contacto, etiqueta, nota o saldo.

Clasificación de cada perfil:
- create: sin vínculo y sin coincidencias de identidad → se crea.
- noop: vínculo con el mismo contenido → no se toca (las ediciones hechas
  después en Mi Rubro se conservan).
- held: retenido por regla (CUIT compartido por tres organismos) → no se crea;
  no bloquea y no es `missing`.
- changed: vínculo con otro contenido → bloquea.
- conflict_document / conflict_email / conflict_phone: un cliente existente
  sin ese vínculo tiene el mismo documento, email o clave de teléfono →
  bloquea; nunca se vincula ni se modifica.
- conflict_card: una ficha SH ya está vinculada a otro perfil → bloquea.
- error: la fila no cumple el formato → bloquea.
Un vínculo existente cuyo perfil ya no está en el archivo → missing (bloquea).
Aviso informativo, no bloqueante: same_name (un cliente existente con el
mismo nombre; los nombres se repiten legítimamente).

Aplicar es todo o nada.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

from apps.business.models import Business
from apps.customers.models import Customer
from apps.customers.phone import normalize_phone_for_matching

from .models import ExternalSourceRecord, ImportBatch
from .sh_catalog import SourceFileError, _canonical, file_sha256

SYSTEM = 'sh'
SOURCE_DB = 'local'
STAGE = 'customers'
PROFILES = 'clientes_candidatos'
CARDS = 'vinculos_clientes_sh'
PROFILE_COLUMNS = [
  'clave_trabajo', 'id_sh', 'codigo_sh', 'nombre', 'direccion_propuesta', 'tipo_documento_propuesto',
  'estado_documento', 'documento_para_revision', 'grupo_conflicto_documento', 'telefono_propuesto',
  'correo_propuesto', 'estado_telefono', 'estado_correo',
]
CARD_COLUMNS = ['id_perfil_sh', 'id_ficha_sh', 'codigo_ficha_sh']
READABLE_TABLES = {PROFILES, CARDS}

DOC_CANDIDATE = 'candidate_not_identity_validated'
DOC_PENDING = 'hold_missing_value_or_unmapped_type'
DOC_SHARED = 'hold_target_unique_document_constraint'
DOC_STATES = {DOC_CANDIDATE, DOC_PENDING, DOC_SHARED}
DOC_TYPES = {'dni': Customer.DocumentType.DNI, 'cuit': Customer.DocumentType.CUIT}

PHONE_ABSENT = 'optional_absent'
PHONE_PRESERVED = 'source_text_preserved'
# Estado de origen del teléfono → código de aviso cuando no se escribe.
PHONE_REVIEW = {
  PHONE_PRESERVED: 'phone_not_normalizable',
  'two_source_fields_preserved_as_text': 'phone_two_fields',
  'confirmed_fixed_numbers_and_preserved_source_cell': 'phone_several_numbers',
  'hold_too_few_digits_no_reconstruction': 'phone_too_few_digits',
}
PHONE_STATES = {PHONE_ABSENT, *PHONE_REVIEW}

EMAIL_ABSENT = 'optional_absent'
EMAIL_CANDIDATE = 'source_basic_format_candidate_not_deliverability_validated'
EMAIL_INVALID = 'hold_invalid_basic_format_no_automatic_correction'
EMAIL_STATES = {EMAIL_ABSENT, EMAIL_CANDIDATE, EMAIL_INVALID}

ADDRESS_KEYS = {'Codigo_Postal', 'Domicilio', 'Domicilio_Numero', 'Localidad'}

_field = Customer._meta.get_field
MAX = {
  'name': _field('name').max_length,
  'doc_number': _field('doc_number').max_length,
  'phone': _field('phone').max_length,
  'email': _field('email').max_length,
  'address_line': _field('address_line').max_length,
  'city': _field('city').max_length,
  'postal_code': _field('postal_code').max_length,
}

BLOCKING = {'error', 'changed', 'missing', 'conflict_document', 'conflict_email', 'conflict_phone', 'conflict_card'}
NOTICES = {'same_name'}


@dataclass
class ProfileRow:
  source_id: str
  source_code: str
  values: dict[str, Any]
  types: dict[str, str]
  cards: list[dict[str, Any]]
  fields: dict[str, Any] = field(default_factory=dict)  # valores destino del Customer
  review: list[dict[str, Any]] = field(default_factory=list)
  held_reason: str = ''
  errors: list[str] = field(default_factory=list)
  content_sha256: str = ''

  @property
  def phone_key(self) -> str | None:
    return normalize_phone_for_matching(self.fields.get('phone') or None)

  @property
  def raw(self) -> dict[str, Any]:
    # La fila completa y sus fichas (lo que firma el contenido) más los avisos
    # derivados, con los valores originales retenidos.
    return {'values': self.values, 'types': self.types, 'cards': self.cards, 'review': self.review}


@dataclass
class Plan:
  file_name: str
  file_sha256: str
  content_sha256: str
  rows: list[ProfileRow]
  actions: list[tuple[str, ProfileRow | None, str]]
  notices: list[tuple[str, ProfileRow, str]]

  @property
  def counts(self) -> dict[str, int]:
    result: dict[str, int] = {}
    for status, _row, _detail in self.actions:
      result[status] = result.get(status, 0) + 1
    for status, _row, _detail in self.notices:
      key = f'notice_{status}'
      result[key] = result.get(key, 0) + 1
    result['cards_create'] = sum(len(row.cards) for status, row, _ in self.actions if status == 'create')
    result['cards_held'] = sum(len(row.cards) for status, row, _ in self.actions if status == 'held')
    result['blocking'] = sum(1 for status, _row, _ in self.actions if status in BLOCKING)
    return result

  @property
  def blocking(self) -> bool:
    return any(status in BLOCKING for status, _row, _detail in self.actions)

  def issues(self) -> list[dict[str, Any]]:
    entries = [
      {
        'status': status,
        'source_id': row.source_id if row else '',
        'source_code': row.source_code if row else '',
        'cards': [card['id_ficha_sh'] for card in row.cards] if row else [],
        'detail': detail,
      }
      for status, row, detail in [*self.actions, *self.notices]
      if status not in ('create', 'noop')
    ]
    return entries


# ---------------------------------------------------------------- lectura


def _authorizer(action, arg1, arg2, _db, _trigger):
  # Solo se pueden leer las dos tablas de la etapa (y el esquema, para
  # PRAGMA table_info). Leer cualquier otra tabla, como las cuentas, falla.
  if action == sqlite3.SQLITE_READ and arg1 not in READABLE_TABLES and not arg1.startswith('sqlite_'):
    return sqlite3.SQLITE_DENY
  return sqlite3.SQLITE_OK


def _columns(connection, table: str) -> list[str]:
  return [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')]


def _select(connection, table: str, columns: list[str]):
  select = ', '.join(f'"{c}", typeof("{c}")' for c in columns)
  for record in connection.execute(f'SELECT {select} FROM "{table}" ORDER BY rowid'):
    yield (
      {columns[i]: record[2 * i] for i in range(len(columns))},
      {columns[i]: record[2 * i + 1] for i in range(len(columns))},
    )


def read_source(path: Path) -> list[ProfileRow]:
  if not path.is_file():
    raise SourceFileError(f'No existe el archivo {path}.')
  try:
    connection = sqlite3.connect(f'file:{path.as_posix()}?mode=ro&immutable=1', uri=True)
  except sqlite3.Error as exc:
    raise SourceFileError(f'No se pudo abrir la base SQLite: {exc}') from exc
  try:
    for table, expected in ((PROFILES, PROFILE_COLUMNS), (CARDS, CARD_COLUMNS)):
      try:
        present = _columns(connection, table)
      except sqlite3.DatabaseError as exc:
        raise SourceFileError(f'El archivo no es una base SQLite válida: {exc}') from exc
      if not present:
        raise SourceFileError(f'La base no tiene la tabla «{table}»: no es la base de preparación del Local.')
      missing = [column for column in expected if column not in present]
      if missing:
        raise SourceFileError(f'Faltan columnas en «{table}»: {", ".join(missing)}.')
    connection.set_authorizer(_authorizer)
    cards_by_profile: dict[Any, list[dict[str, Any]]] = {}
    card_errors: list[str] = []
    for values, types in _select(connection, CARDS, CARD_COLUMNS):
      if any(types[c] != 'integer' for c in CARD_COLUMNS):
        card_errors.append(f'Ficha con identificadores no enteros: {values!r}.')
        continue
      cards_by_profile.setdefault(values['id_perfil_sh'], []).append(
        {'id_ficha_sh': str(values['id_ficha_sh']), 'codigo_ficha_sh': str(values['codigo_ficha_sh'])}
      )
    rows = []
    for values, types in _select(connection, PROFILES, PROFILE_COLUMNS):
      cards = sorted(cards_by_profile.pop(values['id_sh'], []), key=lambda c: int(c['id_ficha_sh']))
      rows.append(_build_row(values, types, cards))
    if card_errors or cards_by_profile:
      orphans = sorted(str(k) for k in cards_by_profile)
      raise SourceFileError(
        'Fichas inválidas o sin perfil en el archivo: '
        + '; '.join(card_errors + ([f'perfiles inexistentes {", ".join(orphans)}'] if orphans else []))
      )
    return rows
  finally:
    connection.close()


def _text(values, types, column, errors, *, required=False) -> str:
  value = values[column]
  if value is None:
    if required:
      errors.append(f'{column} vacío.')
    return ''
  if types[column] != 'text':
    errors.append(f'{column} no es texto ({types[column]}).')
    return str(value)
  if required and not value.strip():
    errors.append(f'{column} vacío.')
  return value


def _limit(value: str, target: str, errors: list[str]) -> None:
  if len(value) > MAX[target]:
    errors.append(f'{target} supera {MAX[target]} caracteres.')


def _build_row(values: dict[str, Any], types: dict[str, str], cards: list[dict[str, Any]]) -> ProfileRow:
  errors: list[str] = []
  for column in ('id_sh', 'codigo_sh'):
    if types[column] != 'integer':
      errors.append(f'{column} no es entero ({types[column]}).')
  row = ProfileRow(
    source_id='' if values['id_sh'] is None else str(values['id_sh']),
    source_code='' if values['codigo_sh'] is None else str(values['codigo_sh']),
    values=values, types=types, cards=cards, errors=errors,
  )
  row.content_sha256 = hashlib.sha256(
    _canonical({'values': values, 'types': types, 'cards': cards}).encode('utf-8')
  ).hexdigest()
  if not cards:
    errors.append('El perfil no tiene fichas SH vinculadas.')

  name = _text(values, types, 'nombre', errors, required=True)
  _limit(name, 'name', errors)
  fields: dict[str, Any] = {
    'name': name,
    'type': Customer.CustomerType.UNSPECIFIED,
    'tax_condition': '',
    'doc_type': '', 'doc_number': '', 'phone': '', 'email': '',
    'address_line': '', 'city': '', 'postal_code': '',
  }

  # Documento
  doc_state = values['estado_documento']
  doc_type = values['tipo_documento_propuesto']
  if doc_state not in DOC_STATES:
    errors.append(f'estado_documento desconocido: {doc_state!r}.')
  elif doc_state == DOC_SHARED:
    row.held_reason = (
      f'CUIT compartido por varios organismos (grupo {values["grupo_conflicto_documento"]!r}): '
      'retenido completo hasta tener una regla aprobada.'
    )
  elif doc_state == DOC_CANDIDATE:
    number = _text(values, types, 'documento_para_revision', errors, required=True)
    if doc_type not in DOC_TYPES:
      errors.append(f'tipo_documento_propuesto no admitido: {doc_type!r}.')
    elif number != number.strip():
      errors.append('documento con espacios al principio o al final.')
    else:
      _limit(number, 'doc_number', errors)
      fields['doc_type'], fields['doc_number'] = DOC_TYPES[doc_type], number
  else:  # DOC_PENDING
    row.review.append({
      'field': 'document', 'code': 'document_pending',
      'source_status': doc_state,
      'original': {'tipo': doc_type, 'numero': values['documento_para_revision']},
    })

  # Teléfono
  phone_state = values['estado_telefono']
  phone = values['telefono_propuesto']
  if phone is not None and types['telefono_propuesto'] != 'text':
    errors.append(f'telefono_propuesto no es texto ({types["telefono_propuesto"]}).')
  elif phone_state not in PHONE_STATES:
    errors.append(f'estado_telefono desconocido: {phone_state!r}.')
  elif phone_state == PHONE_ABSENT:
    if phone:
      errors.append('telefono_propuesto con valor y estado optional_absent.')
  elif phone_state == PHONE_PRESERVED and phone and normalize_phone_for_matching(phone):
    _limit(phone, 'phone', errors)
    fields['phone'] = phone
  else:
    # No se escribe: un teléfono con varios números o texto rompería el
    # vínculo por teléfono de Turnos y el botón de WhatsApp. Se conserva.
    row.review.append({
      'field': 'phone', 'code': PHONE_REVIEW[phone_state],
      'source_status': phone_state, 'original': phone,
    })

  # Email
  email_state = values['estado_correo']
  email = values['correo_propuesto']
  if email is not None and types['correo_propuesto'] != 'text':
    errors.append(f'correo_propuesto no es texto ({types["correo_propuesto"]}).')
  elif email_state not in EMAIL_STATES:
    errors.append(f'estado_correo desconocido: {email_state!r}.')
  elif email_state == EMAIL_CANDIDATE:
    try:
      validate_email(email or '')
    except ValidationError:
      errors.append('correo_propuesto candidato que no valida como email.')
    else:
      _limit(email, 'email', errors)
      fields['email'] = email
  elif email_state == EMAIL_INVALID:
    row.review.append({'field': 'email', 'code': 'email_invalid', 'source_status': email_state, 'original': email})
  elif email:
    errors.append('correo_propuesto con valor y estado optional_absent.')

  # Dirección
  raw_address = values['direccion_propuesta']
  if raw_address is not None:
    try:
      address = json.loads(raw_address) if types['direccion_propuesta'] == 'text' else None
    except ValueError:
      address = None
    if not isinstance(address, dict) or set(address) - ADDRESS_KEYS or any(
      v is not None and not isinstance(v, str) for v in address.values()
    ):
      errors.append('direccion_propuesta no es un JSON de dirección válido.')
    else:
      street = [address.get('Domicilio') or '', address.get('Domicilio_Numero') or '']
      fields['address_line'] = ' '.join(part for part in street if part)
      fields['city'] = address.get('Localidad') or ''
      fields['postal_code'] = address.get('Codigo_Postal') or ''
      for target in ('address_line', 'city', 'postal_code'):
        _limit(fields[target], target, errors)

  row.fields = fields
  return row


# ------------------------------------------------------------------ plan


def _norm_name(value: str) -> str:
  return ' '.join(value.split()).lower()


def build_plan(*, business: Business, path: Path, rows: list[ProfileRow] | None = None, digest: str | None = None) -> Plan:
  rows = read_source(path) if rows is None else rows
  digest = digest or file_sha256(path)
  content = hashlib.sha256('\n'.join(r.content_sha256 for r in rows).encode('ascii')).hexdigest()

  base = dict(business=business, system=SYSTEM, source_db=SOURCE_DB)
  profile_records = {r.source_id: r for r in ExternalSourceRecord.objects.filter(**base, entity=ExternalSourceRecord.Entity.CUSTOMER)}
  profile_codes = {r.source_code: r for r in profile_records.values()}
  card_records = list(ExternalSourceRecord.objects.filter(**base, entity=ExternalSourceRecord.Entity.CUSTOMER_CARD))
  card_ids = {r.source_id: r for r in card_records}
  card_codes = {r.source_code: r for r in card_records}

  # Identidades de TODOS los clientes del negocio: la restricción única de
  # documento y el emparejamiento de Turnos alcanzan también a los ya importados.
  documents: dict[tuple[str, str], Customer] = {}
  emails: dict[str, Customer] = {}
  phones: dict[str, Customer] = {}
  names: dict[str, Customer] = {}
  for customer in Customer.objects.filter(business=business).only('id', 'name', 'doc_type', 'doc_number', 'email', 'phone', 'is_active'):
    if customer.doc_type and customer.doc_number:
      documents.setdefault((customer.doc_type, customer.doc_number.lower()), customer)
    if customer.email:
      emails.setdefault(customer.email.lower(), customer)
    key = normalize_phone_for_matching(customer.phone)
    if key and customer.is_active:
      phones.setdefault(key, customer)
    names.setdefault(_norm_name(customer.name), customer)

  seen: dict[str, dict[Any, int]] = {k: {} for k in ('id', 'code', 'card', 'card_code', 'doc', 'email', 'phone')}

  def bump(kind, key):
    if key:
      seen[kind][key] = seen[kind].get(key, 0) + 1

  for row in rows:
    bump('id', row.source_id)
    bump('code', row.source_code)
    for card in row.cards:
      bump('card', card['id_ficha_sh'])
      bump('card_code', card['codigo_ficha_sh'])
    if row.held_reason:
      continue
    if row.fields.get('doc_number'):
      bump('doc', (row.fields['doc_type'], row.fields['doc_number'].lower()))
    bump('email', (row.fields.get('email') or '').lower())
    bump('phone', row.phone_key)

  actions: list[tuple[str, ProfileRow | None, str]] = []
  notices: list[tuple[str, ProfileRow, str]] = []
  for row in rows:
    if row.errors:
      actions.append(('error', row, ' '.join(row.errors)))
      continue
    duplicated = [
      label for kind, key, label in (
        ('id', row.source_id, 'id_sh'), ('code', row.source_code, 'codigo_sh'),
        *(('card', c['id_ficha_sh'], 'id de ficha') for c in row.cards),
        *(('card_code', c['codigo_ficha_sh'], 'código de ficha') for c in row.cards),
      ) if seen[kind].get(key, 0) > 1
    ]
    if not row.held_reason:
      doc_key = (row.fields['doc_type'], row.fields['doc_number'].lower()) if row.fields['doc_number'] else None
      for kind, key, label in (('doc', doc_key, 'documento'), ('email', row.fields['email'].lower(), 'email'), ('phone', row.phone_key, 'teléfono')):
        if key and seen[kind].get(key, 0) > 1:
          duplicated.append(label)
    if duplicated:
      actions.append(('error', row, f'Repetido dentro del archivo: {", ".join(sorted(set(duplicated)))}.'))
      continue

    record = profile_records.get(row.source_id)
    if record is not None:
      if record.source_code != row.source_code or record.content_sha256 != row.content_sha256:
        actions.append(('changed', row, 'El perfil ya se importó con otro contenido; IMP-2 no actualiza.'))
      else:
        actions.append(('noop', row, ''))
      continue
    if row.held_reason:
      actions.append(('held', row, row.held_reason))
      continue
    if row.source_code in profile_codes:
      actions.append(('conflict_card', row, f'El código SH ya está vinculado al perfil {profile_codes[row.source_code].source_id}.'))
      continue
    linked = [c for c in row.cards if c['id_ficha_sh'] in card_ids or c['codigo_ficha_sh'] in card_codes]
    if linked:
      actions.append(('conflict_card', row, f'Fichas SH ya vinculadas a otro cliente: {", ".join(c["id_ficha_sh"] for c in linked)}.'))
      continue
    fields = row.fields
    conflict = None
    if fields['doc_number'] and (fields['doc_type'], fields['doc_number'].lower()) in documents:
      existing = documents[(fields['doc_type'], fields['doc_number'].lower())]
      conflict = ('conflict_document', f'Ya existe el cliente {existing.pk} con el mismo documento.')
    elif fields['email'] and fields['email'].lower() in emails:
      conflict = ('conflict_email', f'Ya existe el cliente {emails[fields["email"].lower()].pk} con el mismo email.')
    elif row.phone_key and row.phone_key in phones:
      conflict = ('conflict_phone', f'Ya existe el cliente activo {phones[row.phone_key].pk} con el mismo teléfono (anularía el vínculo automático de Turnos).')
    if conflict:
      actions.append((conflict[0], row, conflict[1]))
      continue
    existing = names.get(_norm_name(fields['name']))
    if existing is not None:
      notices.append(('same_name', row, f'Ya existe el cliente {existing.pk} con el mismo nombre; se crea igual, separado.'))
    actions.append(('create', row, ''))

  file_ids = set(seen['id'])
  for record in profile_records.values():
    if record.source_id not in file_ids:
      actions.append(('missing', None, f'El perfil {record.source_id} ({record.source_code}) ya importado no está en este archivo.'))

  return Plan(file_name=path.name, file_sha256=digest, content_sha256=content, rows=rows, actions=actions, notices=notices)


# ---------------------------------------------------------------- aplicar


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


def _write(business: Business, batch: ImportBatch, plan: Plan) -> int:
  to_create = [row for status, row, _detail in plan.actions if status == 'create']
  customers = [Customer(business=business, is_active=True, tags=[], **row.fields) for row in to_create]
  Customer.objects.bulk_create(customers, batch_size=500)
  records = []
  base = dict(business=business, system=SYSTEM, source_db=SOURCE_DB, first_batch=batch)
  for row, customer in zip(to_create, customers):
    records.append(ExternalSourceRecord(
      **base, entity=ExternalSourceRecord.Entity.CUSTOMER,
      source_id=row.source_id, source_code=row.source_code,
      content_sha256=row.content_sha256, raw=row.raw, customer=customer,
    ))
    for card in row.cards:
      records.append(ExternalSourceRecord(
        **base, entity=ExternalSourceRecord.Entity.CUSTOMER_CARD,
        source_id=card['id_ficha_sh'], source_code=card['codigo_ficha_sh'],
        content_sha256=hashlib.sha256(_canonical({'profile': row.source_id, **card}).encode('utf-8')).hexdigest(),
        raw={'id_perfil_sh': row.source_id, **card}, customer=customer,
      ))
  ExternalSourceRecord.objects.bulk_create(records, batch_size=1000)
  return len(customers)


def run(*, business: Business, path: Path, apply: bool, accept_new_file: bool = False, user=None) -> ImportBatch:
  """Simula (por defecto) o aplica la etapa de clientes. Siempre deja un lote."""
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
      _finish(batch, plan, ImportBatch.Status.SIMULATED, error=_new_content_issue(business, plan, accept_new_file) or '')
      return batch
    with transaction.atomic():
      Business.objects.select_for_update().get(pk=business.pk)
      plan = build_plan(business=business, path=path, rows=rows, digest=digest)
      issue = _new_content_issue(business, plan, accept_new_file)
      if plan.blocking or issue:
        reason = issue or (
          f'Hay {plan.counts["blocking"]} perfiles bloqueantes: no se aplicó ninguno. '
          'Los retenidos (held) no bloquean.'
        )
        _finish(batch, plan, ImportBatch.Status.REJECTED, error=reason)
        return batch
      created = _write(business, batch, plan)
      _finish(batch, plan, ImportBatch.Status.APPLIED if created else ImportBatch.Status.NO_CHANGES)
    return batch
  except SourceFileError as exc:
    batch.status = ImportBatch.Status.REJECTED
    batch.error_message = str(exc)
    batch.finished_at = timezone.now()
    batch.save(update_fields=['status', 'error_message', 'finished_at'])
    return batch
  except Exception as exc:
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
  batch.save(update_fields=['status', 'content_sha256', 'row_count', 'counts', 'issues', 'error_message', 'finished_at'])
