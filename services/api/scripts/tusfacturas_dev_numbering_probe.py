"""Prueba controlada: UNA consulta de numeración a TusFacturasAPP (plan API DEV).

- Solo consulta (`/facturacion/numeracion`); no crea comprobantes.
- Una sola llamada, sin reintentos. Sin --ejecutar no sale a la red (ensayo).
- Credenciales desde el archivo privado (dev_credentials), solo con DEBUG=True.
- Nunca imprime credenciales ni el cuerpo enviado. Registra una línea JSON
  saneada en --registro (por defecto junto al archivo de credenciales).

Uso (desde services/api):
    $env:DJANGO_DEBUG='True'; $env:FISCAL_DEV_CREDENTIALS_FILE='...'
    python scripts/tusfacturas_dev_numbering_probe.py --tipo "FACTURA B"            # ensayo
    python scripts/tusfacturas_dev_numbering_probe.py --tipo "FACTURA B" --ejecutar \
        --panel-confirmado                                                          # llamada real
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import uuid
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / 'src'
sys.path.insert(0, str(SRC))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

ALLOWED_TYPES = ('FACTURA A', 'FACTURA B', 'FACTURA C')

# Palabras clave (sin acentos, minúsculas) para clasificar errores del proveedor.
_CLASSES = (
    ('ip', ('ip ', ' ip', 'whitelist', 'lista blanca', 'direccion ip', 'origen')),
    ('credenciales', ('token', 'apikey', 'api key', 'credencial', 'usuario', 'autentic', 'acceso denegado')),
    ('plan', ('plan', 'suscrip', 'cupo', 'vencid', 'credito', 'abono', 'api dev')),
    ('parametros', ('tipo', 'punto de venta', 'punto_venta', 'comprobante', 'operacion', 'parametro', 'json')),
)


def _norm(text: str) -> str:
    import unicodedata
    return ''.join(c for c in unicodedata.normalize('NFD', text.lower()) if unicodedata.category(c) != 'Mn')


def classify(query) -> str:
    from apps.fiscal.models import ElectronicVoucherAttempt as A

    if query.outcome == A.Outcome.OK:
        return 'ok'
    detail = query.error_detail
    if detail == 'timeout' or detail.startswith('transport_error'):
        return 'transporte'
    rta = query.response_clean.get('rta', '') if isinstance(query.response_clean, dict) else ''
    text = _norm(' '.join(query.errors) + ' ' + str(rta or ''))
    for name, words in _CLASSES:
        if any(w in f' {text} ' for w in words):
            return name
    if query.http_status in (401, 403):
        return 'credenciales o IP (HTTP sin detalle)'
    if query.http_status in (400, 404, 405):
        return 'parametros'
    return 'sin clasificar'


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--tipo', required=True, choices=ALLOWED_TYPES)
    parser.add_argument('--ejecutar', action='store_true', help='Hace la llamada real (una sola).')
    parser.add_argument('--panel-confirmado', action='store_true',
                        help='Confirmado: espacio con API DEV activo y sin enlace con ARCA.')
    parser.add_argument('--registro', help='Archivo JSONL del registro saneado.')
    args = parser.parse_args(argv)

    import django
    django.setup()
    from django.conf import settings

    from apps.fiscal.client import TusFacturasClient
    from apps.fiscal.dev_credentials import DevCredentialsError, load_dev_credentials
    from apps.fiscal.http_transport import https_post_json

    try:
        creds = load_dev_credentials()
    except DevCredentialsError as exc:
        print(f'No se usa el archivo: {exc}')
        return 2
    if creds.point_of_sale > 9999:
        print('punto_venta tiene más de 4 dígitos (la documentación admite hasta 4). No se llama.')
        return 2

    correlation_id = str(uuid.uuid4())
    if args.ejecutar:
        if not args.panel_confirmado:
            print('Falta --panel-confirmado (API DEV activo y sin ARCA). No se llama.')
            return 2
        transport, mode = https_post_json, 'real'
    else:
        def transport(url, payload, timeout):  # ensayo: no sale a la red
            assert set(payload) == {'apikey', 'apitoken', 'usertoken', 'comprobante'}
            body = {'error': 'N', 'errores': [''], 'rta': 'OK',
                    'comprobante': dict(payload['comprobante'], numero=0)}
            return 200, json.dumps(body)
        mode = 'ensayo (sin red)'

    client = TusFacturasClient(transport)
    query = client.query_numbering(creds.provider_credentials(), point_of_sale_number=creds.point_of_sale,
                                   voucher_type=args.tipo)
    clean = query.response_clean if isinstance(query.response_clean, dict) else None
    record = {
        'correlation_id': correlation_id,
        'timestamp_utc': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
        'ambiente': 'DEV',
        'modo': mode,
        'operacion': 'numeracion',
        'endpoint': client.NUMBERING_PATH,
        'request': query.request_redacted,
        'duracion_ms': query.duration_ms,
        'http_status': query.http_status,
        'resultado': query.outcome,
        'clasificacion': classify(query),
        'ultimo_numero': query.last_number,
        'errores_proveedor': list(query.errors),
        'rta': clean.get('rta') if clean else None,
        'comprobante_respuesta': clean.get('comprobante') if clean else None,
        'detalle': query.error_detail,
    }
    line = json.dumps(record, ensure_ascii=False)
    for secret in creds.provider_credentials().values():
        if secret and secret in line:
            print('El registro contendría una credencial; se descarta sin imprimir.')
            return 3
    print(json.dumps(record, ensure_ascii=False, indent=2))
    log = Path(args.registro) if args.registro else Path(settings.FISCAL_DEV_CREDENTIALS_FILE).with_name(
        'registro-pruebas.jsonl')
    with log.open('a', encoding='utf-8') as fh:
        fh.write(line + '\n')
    print(f'Registro agregado en: {log}')
    return 0 if query.outcome == 'ok' else 1


if __name__ == '__main__':
    sys.exit(main())
