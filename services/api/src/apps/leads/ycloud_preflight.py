"""YC-1: preflight de SOLO LECTURA de la migración 0024 (YCloud).

No importa modelos (lo usa también la migración, como validación previa) y
funciona antes de aplicar 0024, después y con 0024 revertida: detecta si las
columnas nuevas existen consultando `information_schema`.

Bloqueantes (la migración aborta sin modificar nada):
- `duplicate_active_pnid`: dos canales ACTIVOS con el mismo phone_number_id
  (de cualquier proveedor). El índice nuevo es por número sin proveedor.
- `unknown_provider`: un proveedor fuera de ('whatsapp_cloud', 'ycloud').
- `duplicate_active_display_phone`: (solo si la columna ya existe) dos
  canales activos con el mismo número visible (54/549 unificados).

Informativos (no bloquean la migración; sí bloquean altas YCloud):
- `unidentifiable_active_channels`: canales activos sin número visible.

Solo ids y conteos: nunca números ni datos de comercios.
"""
from __future__ import annotations

from django.db import connection

PHONE_KEY_SQL = r"regexp_replace(display_phone_e164, '^\+549([0-9]{10})$', '+54\1')"

DUPLICATE_ACTIVE_PNID_SQL = """
SELECT a.id::text, b.id::text
FROM leads_agentchannel a JOIN leads_agentchannel b
  ON a.id < b.id AND a.phone_number_id = b.phone_number_id
WHERE a.is_active AND b.is_active
ORDER BY 1, 2
"""

UNKNOWN_PROVIDER_SQL = """
SELECT id::text FROM leads_agentchannel WHERE provider NOT IN ('whatsapp_cloud', 'ycloud') ORDER BY 1
"""

DUPLICATE_DISPLAY_SQL = f"""
SELECT a.id::text, b.id::text
FROM leads_agentchannel a JOIN leads_agentchannel b
  ON a.id < b.id
 AND {PHONE_KEY_SQL.replace('display_phone_e164', 'a.display_phone_e164')}
   = {PHONE_KEY_SQL.replace('display_phone_e164', 'b.display_phone_e164')}
WHERE a.is_active AND b.is_active AND a.display_phone_e164 IS NOT NULL AND b.display_phone_e164 IS NOT NULL
ORDER BY 1, 2
"""

UNIDENTIFIABLE_SQL_WITH_COLUMN = """
SELECT count(*) FROM leads_agentchannel WHERE is_active AND display_phone_e164 IS NULL
"""
UNIDENTIFIABLE_SQL_WITHOUT_COLUMN = 'SELECT count(*) FROM leads_agentchannel WHERE is_active'

# Para la migración: aborta con un mensaje sin datos si hay bloqueantes.
VALIDATE_SQL = f"""
DO $$
DECLARE n integer;
BEGIN
  SELECT count(*) INTO n FROM ({DUPLICATE_ACTIVE_PNID_SQL.replace('ORDER BY 1, 2', '')}) d;
  IF n > 0 THEN
    RAISE EXCEPTION 'ycloud_preflight: % pares de canales activos con el mismo phone_number_id '
                    '(manage.py ycloud_connection --preflight). No se modificó ningún dato.', n;
  END IF;
  SELECT count(*) INTO n FROM ({UNKNOWN_PROVIDER_SQL.replace('ORDER BY 1', '')}) u;
  IF n > 0 THEN
    RAISE EXCEPTION 'ycloud_preflight: % canales con proveedor desconocido. No se modificó ningún dato.', n;
  END IF;
END $$;
"""


def _has_display_column(cursor) -> bool:
    cursor.execute(
        "SELECT 1 FROM information_schema.columns WHERE table_name = 'leads_agentchannel' "
        "AND column_name = 'display_phone_e164'"
    )
    return cursor.fetchone() is not None


def migration_preflight() -> dict:
    with connection.cursor() as cursor:
        has_display = _has_display_column(cursor)
        cursor.execute(DUPLICATE_ACTIVE_PNID_SQL)
        duplicate_pnid = [list(row) for row in cursor.fetchall()]
        cursor.execute(UNKNOWN_PROVIDER_SQL)
        unknown_provider = [row[0] for row in cursor.fetchall()]
        duplicate_display = []
        if has_display:
            cursor.execute(DUPLICATE_DISPLAY_SQL)
            duplicate_display = [list(row) for row in cursor.fetchall()]
        cursor.execute(UNIDENTIFIABLE_SQL_WITH_COLUMN if has_display else UNIDENTIFIABLE_SQL_WITHOUT_COLUMN)
        unidentifiable = cursor.fetchone()[0]
    blocking = {
        'duplicate_active_pnid': duplicate_pnid,
        'unknown_provider': unknown_provider,
        'duplicate_active_display_phone': duplicate_display,
    }
    return {
        'display_phone_column_present': has_display,
        'compatible': not any(blocking.values()),
        'blocking': blocking,
        'informative': {'unidentifiable_active_channels': unidentifiable},
    }
