"""Administración de cajas físicas (CashRegister) desde Gestión — bloque A13.

Una caja física es el puesto de cobro donde se abre una sesión de caja. NO es
una ubicación de stock: elegir o renombrar una caja no cambia de dónde sale la
mercadería (la venta sigue descontando de la ubicación principal).

Reglas:
- Nombre obligatorio, espacios colapsados, único por negocio con el contrato
  del modelo (`cash_register_unique_name_per_business`, nombre exacto).
- Sin borrado físico: las sesiones referencian la caja con PROTECT y los
  reportes la siguen mostrando. Se desactiva y se reactiva.
- Renombrar solo cambia `name`: sesiones, pagos y totales siguen apuntando al
  mismo id.
- No se desactiva una caja con una sesión abierta.
- Las inactivas no se ofrecen para abrir (POS ni Gestión) pero siguen en
  listados y filtros de reportes.

Concurrencia (orden de locks): fila de CashRegister FOR UPDATE antes de leer
o insertar CashSession. La desactivación y las dos aperturas (POS y Gestión,
vía `lock_register_for_open`) siguen ese orden, así que:
- si la apertura gana, la desactivación ve la sesión abierta y se rechaza;
- si la desactivación gana, la apertura relee la fila inactiva y se rechaza.
"""
from __future__ import annotations

from typing import Any, Dict

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from rest_framework import serializers

from .models import CashRegister, CashSession

REGISTER_NAME_MAX_LENGTH = CashRegister._meta.get_field('name').max_length


class CashRegisterError(ValidationError):
  """Rechazo de negocio de una operación sobre una caja, con código estable."""

  def __init__(self, message: str, *, code: str, detail: Dict[str, Any] | None = None):
    super().__init__(message, code=code)
    self.error_code = code
    self.detail = detail or {}


def normalize_register_name(raw: Any) -> str:
  name = ' '.join(str(raw or '').split())
  if not name:
    raise CashRegisterError('El nombre de la caja es obligatorio.', code='NAME_REQUIRED')
  if len(name) > REGISTER_NAME_MAX_LENGTH:
    raise CashRegisterError(
      f'El nombre no puede superar {REGISTER_NAME_MAX_LENGTH} caracteres.', code='NAME_TOO_LONG',
    )
  return name


def _duplicate_name_error(name: str) -> CashRegisterError:
  return CashRegisterError(f'Ya existe una caja llamada «{name}» en este negocio.', code='DUPLICATE_NAME')


def _save_register_name(register: CashRegister, name: str, *, creating: bool) -> CashRegister:
  duplicate = CashRegister.objects.filter(business_id=register.business_id, name=name)
  if not creating:
    duplicate = duplicate.exclude(pk=register.pk)
  if duplicate.exists():
    raise _duplicate_name_error(name)
  register.name = name
  try:
    # Savepoint: cubre la carrera entre dos altas/renombres con el mismo nombre.
    with transaction.atomic():
      if creating:
        register.save()
      else:
        register.save(update_fields=['name', 'updated_at'])
  except IntegrityError as exc:
    raise _duplicate_name_error(name) from exc
  return register


def _lock_register(business, register_id) -> CashRegister:
  return CashRegister.objects.select_for_update().get(pk=register_id, business=business)


def register_has_open_session(register: CashRegister) -> bool:
  return CashSession.objects.filter(register=register, status=CashSession.Status.OPEN).exists()


@transaction.atomic
def create_cash_register(*, business, name: Any) -> CashRegister:
  normalized = normalize_register_name(name)
  register = CashRegister(business=business, is_active=True)
  return _save_register_name(register, normalized, creating=True)


@transaction.atomic
def rename_cash_register(*, business, register_id, name: Any) -> CashRegister:
  normalized = normalize_register_name(name)
  register = _lock_register(business, register_id)
  if register.name == normalized:
    return register
  return _save_register_name(register, normalized, creating=False)


@transaction.atomic
def deactivate_cash_register(*, business, register_id) -> CashRegister:
  """Desactiva una caja sin sesión abierta. Idempotente si ya estaba inactiva."""
  register = _lock_register(business, register_id)
  if not register.is_active:
    return register
  open_session = (
    CashSession.objects.filter(register=register, status=CashSession.Status.OPEN)
    .values_list('id', flat=True)
    .first()
  )
  if open_session is not None:
    raise CashRegisterError(
      f'La caja «{register.name}» tiene una sesión abierta. Cerrala antes de desactivarla.',
      code='REGISTER_IN_USE',
      detail={'session_id': str(open_session)},
    )
  register.is_active = False
  register.save(update_fields=['is_active', 'updated_at'])
  return register


@transaction.atomic
def reactivate_cash_register(*, business, register_id) -> CashRegister:
  """Vuelve a ofrecer la caja para nuevas aperturas. Idempotente."""
  register = _lock_register(business, register_id)
  if register.is_active:
    return register
  register.is_active = True
  register.save(update_fields=['is_active', 'updated_at'])
  return register


def inactive_register_error(register: CashRegister) -> str:
  return f'La caja «{register.name}» está desactivada. Elegí otra caja.'


def active_registers(business):
  """Cajas en las que se puede abrir una sesión: las activas del negocio."""
  return CashRegister.objects.filter(business=business, is_active=True).order_by('name')


def resolve_register_for_open(business, register_id) -> CashRegister | None:
  """Caja de una apertura nueva. Regla única para POS y Gestión (A10 + A13.1).

  - `register_id` dado: debe ser una caja del negocio, activa y libre.
  - Omitido o null: 0 activas → None (sesión sin caja, operatoria previa);
    1 → esa; varias → 400 «Elegí la caja».
  - Una caja ocupada o inactiva se rechaza: nunca se cae en una sesión sin caja.

  Lectura previa para dar el mensaje; `lock_register_for_open` repite las
  comprobaciones bajo lock en la transacción del INSERT.
  """
  if register_id is not None:
    try:
      register = CashRegister.objects.get(pk=register_id, business=business)
    except CashRegister.DoesNotExist as exc:
      raise serializers.ValidationError(
        {'register_id': 'No encontramos la caja seleccionada en este negocio.'}
      ) from exc
    if not register.is_active:
      raise serializers.ValidationError({'register_id': inactive_register_error(register)})
  else:
    candidates = list(active_registers(business)[:2])
    if not candidates:
      return None
    if len(candidates) > 1:
      raise serializers.ValidationError({'register_id': 'Elegí la caja en la que vas a trabajar.'})
    register = candidates[0]
  if register_has_open_session(register):
    raise serializers.ValidationError({'register_id': busy_register_error(register)})
  return register


def busy_register_error(register: CashRegister) -> str:
  return f'La caja «{register.name}» ya está en uso por otra sesión abierta.'


def lock_register_for_open(register: CashRegister) -> CashRegister:
  """Lock de apertura: debe correr dentro de la transacción que inserta la sesión.

  Relee la caja FOR UPDATE (mismo orden que la desactivación) y rechaza si quedó
  inactiva o si otra apertura ya la ocupó mientras esperábamos el lock.
  Devuelve la fila releída. Los mensajes van bajo `register_id`, como el resto
  de los rechazos de caja de la apertura.
  """
  if not transaction.get_connection().in_atomic_block:  # pragma: no cover - defensa
    raise RuntimeError('lock_register_for_open requiere una transacción abierta.')
  locked = CashRegister.objects.select_for_update().get(pk=register.pk)
  if not locked.is_active:
    raise serializers.ValidationError({'register_id': inactive_register_error(locked)})
  if register_has_open_session(locked):
    raise serializers.ValidationError({'register_id': busy_register_error(locked)})
  return locked
