"""
Numeración de ventas (sales.Sale.number).

El número es correlativo **por negocio** (`sales_business_number_unique` =
UNIQUE(business, number)). Antes se calculaba con
`Sale.objects.select_for_update().filter(business=…).order_by('-number').first() + 1`:

  - Con ventas previas, dos transacciones bloqueaban la misma "última" fila;
    al liberarse, PostgreSQL re-evalúa solo esa fila (no el ORDER BY/LIMIT),
    así que la segunda volvía a leer el mismo máximo y chocaba con la
    restricción única (IntegrityError).
  - Sin ventas previas no había fila que bloquear: ambas calculaban 1.

`next_sale_number` serializa la asignación con un lock consultivo de
transacción por negocio (no bloquea filas de Business, que usan otros
módulos) y recién entonces lee el máximo confirmado. Se libera al terminar
la transacción, así que el número y la venta quedan en la misma unidad: si
la venta se rechaza (stock, pagos), no se consume ningún número.

Orden de bloqueos: este lock es el primero de la creación de una venta; los
saldos de inventario se bloquean después, en el orden global de siempre.
"""
from __future__ import annotations

from django.db import connection, transaction
from django.db.models import Max

# Espacio propio para el lock consultivo de numeración de ventas (64 bits):
# 32 bits altos = espacio, 32 bajos = pk del negocio.
_SALE_NUMBER_LOCK_SPACE = 0x5A1E0001


def _sale_number_lock_key(business_pk: int) -> int:
  key = (_SALE_NUMBER_LOCK_SPACE << 32) | (int(business_pk) & 0xFFFFFFFF)
  # pg_advisory_xact_lock(bigint) es con signo.
  return key - (1 << 64) if key >= (1 << 63) else key


def lock_sale_numbering(business) -> None:
  """Bloquea la numeración de ventas del negocio hasta el fin de la transacción."""
  if not transaction.get_connection().in_atomic_block:
    raise RuntimeError('lock_sale_numbering requiere una transacción abierta.')
  if connection.vendor == 'postgresql':
    with connection.cursor() as cursor:
      cursor.execute('SELECT pg_advisory_xact_lock(%s)', [_sale_number_lock_key(business.pk)])
  else:  # pragma: no cover - el proyecto corre sobre PostgreSQL
    from apps.business.models import Business

    Business.objects.select_for_update().filter(pk=business.pk).exists()


def next_sale_number(business) -> int:
  """Siguiente número de venta del negocio, con la numeración ya bloqueada."""
  from .models import Sale

  lock_sale_numbering(business)
  last = Sale.objects.filter(business=business).aggregate(last=Max('number'))['last']
  return (last or 0) + 1
