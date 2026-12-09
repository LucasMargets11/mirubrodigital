"""Regla única de «producto vendible» para toda venta nueva (IMP-1).

Una venta nueva (Gestión, Caja en línea, sincronización offline, pedidos de
venta y pedidos/mostrador del módulo de pedidos) solo acepta productos activos
y con precio aprobado. No se aplica a:
- consultar ventas o documentos existentes;
- anular ventas (no resuelve productos);
- reconocer un reintento de una venta ya registrada (el POS responde por
  client_order_id antes de validar, ver sales/pos_views.py);
- confirmar, entregar o cobrar un documento cuyos renglones ya existían.
"""
from __future__ import annotations

from .models import Product

PRODUCT_NOT_SELLABLE = 'PRODUCT_NOT_SELLABLE'


ORDER_PRICE_NEEDS_REVIEW = 'ORDER_PRICE_NEEDS_REVIEW'


def zero_price_line_needs_review(product: Product | None, unit_price, line_created_at) -> bool:
  """Renglón de borrador en 0 que heredó el 0 de un precio pendiente.

  - Precio de renglón > 0, o producto que nunca tuvo el precio pendiente:
    no se revisa (los precios 0 siguen permitidos).
  - Renglón en 0 creado ANTES de que se aprobara el precio del producto: su
    intención no se puede determinar → revisión. Nunca se reemplaza por el
    precio actual. Editarlo después (cantidad, nota, o un formulario que
    reenvía unit_price=0) NO es una aprobación: por eso se compara el alta
    del renglón y no su última modificación. La única evidencia de
    aprobación es aceptarlo al confirmar (accept_zero_price_item_ids), que
    queda registrada.
  - Renglón en 0 creado DESPUÉS de aprobar el precio: el 0 no viene del dato
    pendiente; se conserva.
  """
  if product is None or unit_price is None or unit_price != 0:
    return False
  confirmed_at = product.price_confirmed_at
  return confirmed_at is not None and (line_created_at is None or line_created_at < confirmed_at)


def parse_accepted_item_ids(raw) -> set:
  """Ids de renglón cuyo 0 el usuario acepta explícitamente al confirmar."""
  if not raw:
    return set()
  if not isinstance(raw, (list, tuple)):
    raw = [raw]
  return {str(value) for value in raw}


def product_not_sellable_reason(product: Product) -> str | None:
  """Motivo por el que no puede entrar en una venta nueva, o None."""
  if product.price_pending:
    return f'«{product.name}» tiene el precio pendiente de carga: no se puede vender.'
  if not product.is_active:
    return f'«{product.name}» está inactivo: no se puede vender.'
  return None
