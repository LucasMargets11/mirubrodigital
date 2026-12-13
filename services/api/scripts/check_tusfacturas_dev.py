"""Comprueba el archivo privado de credenciales API DEV de TusFacturasAPP.

Informa solo si cada campo está completo; nunca muestra valores ni hace
llamadas de red. No necesita Django ni base de datos.

Uso (desde services/api):
    python scripts/check_tusfacturas_dev.py [--file RUTA]

Sin --file usa FISCAL_DEV_CREDENTIALS_FILE o, si no está, la ruta por
defecto (~/Secretos/tusfacturas-dev/credenciales.env).
Código de salida: 0 completo, 1 incompleto, 2 archivo inexistente o no usable.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))

from apps.fiscal.dev_credentials import (  # noqa: E402
    FIELD_KEYS,
    OPTIONAL_FIELD_KEYS,
    STATUS_OK,
    default_path,
    inspect_file,
)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--file', help='Ruta del archivo de credenciales.')
    args = parser.parse_args(argv)

    path = Path(args.file or os.getenv('FISCAL_DEV_CREDENTIALS_FILE') or default_path()).expanduser()
    print(f'Archivo: {path}')
    report = inspect_file(path)
    if not report.path_exists:
        print('Estado: el archivo no existe.')
        return 2
    if report.inside_repository:
        print('Estado: el archivo está dentro del repositorio; no se usa.')
        return 2

    for name, key in FIELD_KEYS.items():
        status = report.fields[name]
        mark = 'OK ' if status == STATUS_OK else '-- '
        print(f'  {mark}{key}: {status}')
    for name, key in OPTIONAL_FIELD_KEYS.items():
        status = report.optional_fields[name]
        mark = 'OK ' if status == STATUS_OK else '.. '
        print(f'  {mark}{key} (opcional): {status}')
    if report.malformed_lines:
        print('  Líneas sin "=": ' + ', '.join(str(n) for n in report.malformed_lines))
    if report.unknown_lines:
        print('  Líneas con clave no reconocida (se ignoran): ' + ', '.join(str(n) for n in report.unknown_lines))
    print('Resultado: ' + ('COMPLETO' if report.complete else 'INCOMPLETO'))
    return 0 if report.complete else 1


if __name__ == '__main__':
    sys.exit(main())
