"""Demo local de la pantalla de emisión simulada (incremento 4).

Nunca llama a TusFacturasAPP: el proveedor es el falso de las pruebas
(`apps/fiscal/tests/fake_provider.py`), en 127.0.0.1, con una CA efímera.

Comandos (desde services/api):

  python scripts/fiscal_dev_demo.py provider --out DIR [--port 18443] [--control-port 18444]
      Levanta el proveedor falso. Escribe DIR/ca.pem. El control local
      (http://127.0.0.1:18444/) cambia el escenario:
        /mode?enqueue=ok|reject|slow|http500|garbage|no_echo&consult=auto|not_found&slow=40
        /state  → contadores (nunca valores de credenciales)

  python scripts/fiscal_dev_demo.py seed --out DIR
      Requiere DEBUG=True y una base en 127.0.0.1. Crea dos negocios de demo
      con credenciales ficticias (cifradas con la clave de demo de DIR) y
      usuarios de prueba. Las contraseñas generadas quedan en
      DIR/usuarios-demo.txt (se crea; nunca se sobrescribe) y no se imprimen.

  python scripts/fiscal_dev_demo.py key --out DIR
      Crea DIR/clave-demo.key (Fernet) si no existe. No la imprime.

Las credenciales de los puntos de venta de demo son ficticias, llevan el
prefijo de demo (apps/fiscal/demo_guard.py: sin el proveedor falso local, el
envío y la conciliación fallan con `demo_requires_fake_provider`) y la clave
de demo no descifra las credenciales reales del espacio DEV.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / 'src'
sys.path.insert(0, str(SRC))

DEMO_TAG = 'Demo pantalla fiscal'


def _write_new(path: Path, content: str) -> None:
    """Crea el archivo; si ya existe, no lo toca."""
    with open(path, 'x', encoding='utf-8') as fh:
        fh.write(content)


def cmd_key(out: Path) -> Path:
    from cryptography.fernet import Fernet

    out.mkdir(parents=True, exist_ok=True)
    key_file = out / 'clave-demo.key'
    if not key_file.exists():
        _write_new(key_file, Fernet.generate_key().decode())
        print(f'Clave de demo creada en {key_file}')
    else:
        print(f'Clave de demo existente: {key_file}')
    return key_file


def cmd_provider(out: Path, port: int, control_port: int) -> None:
    from apps.fiscal.tests.fake_provider import FakeProvider

    out.mkdir(parents=True, exist_ok=True)
    provider = FakeProvider(port=port)
    ca_target = out / 'ca.pem'
    ca_target.write_bytes(Path(provider.ca_file).read_bytes())  # certificado público de la CA efímera

    class Control(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _reply(self, payload: dict) -> None:
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            url = urlsplit(self.path)
            query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            if url.path == '/mode':
                if query.get('enqueue') in ('ok', 'reject', 'slow', 'http500', 'garbage', 'no_echo'):
                    provider.enqueue_mode = query['enqueue']
                if query.get('consult') in ('auto', 'not_found'):
                    provider.consult_mode = query['consult']
                if query.get('slow'):
                    provider.slow_seconds = float(query['slow'])
            self._reply({
                'enqueue_mode': provider.enqueue_mode,
                'consult_mode': provider.consult_mode,
                'slow_seconds': provider.slow_seconds,
                'enqueue_calls': provider.enqueue_calls,
                'consult_calls': provider.consult_calls,
                'credentials_present': provider.credentials_seen[-20:],
                'references_received': len(provider.received),
            })

    control = ThreadingHTTPServer(('127.0.0.1', control_port), Control)
    threading.Thread(target=control.serve_forever, daemon=True).start()
    print(f'Proveedor falso: {provider.base_url}')
    print(f'CA: {ca_target}')
    print(f'Control: http://127.0.0.1:{control_port}/mode')
    sys.stdout.flush()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        control.shutdown()
        provider.close()


def cmd_seed(out: Path) -> None:
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
    import django

    django.setup()
    from django.conf import settings
    from django.db import connection

    if not settings.DEBUG:
        sys.exit('seed requiere DJANGO_DEBUG=True.')
    host = connection.settings_dict.get('HOST')
    if host not in ('127.0.0.1', 'localhost'):
        sys.exit('seed solo corre contra una base en 127.0.0.1.')
    if not settings.FISCAL_PROVIDER_ENCRYPTION_KEY:
        sys.exit('Falta FISCAL_PROVIDER_ENCRYPTION_KEY (usá la clave de demo).')

    from django.contrib.auth import get_user_model
    from django.db import transaction

    from apps.accounts.models import Membership
    from apps.business.models import Business
    from apps.fiscal.models import FiscalPointOfSale
    from apps.fiscal.tests.factories import (
        FAKE_CREDENTIALS, ISSUER_CUIT, OTHER_ISSUER_CUIT, make_business, make_customer, make_product, make_sale,
    )
    from apps.fiscal.demo_guard import DEMO_CREDENTIAL_PREFIX

    # Con el prefijo de demo: el sistema rechaza usarlas contra cualquier
    # proveedor que no sea el falso local (apps/fiscal/demo_guard.py).
    DEMO_CREDENTIALS = {name: f'{DEMO_CREDENTIAL_PREFIX}{name}' for name in FAKE_CREDENTIALS}

    out.mkdir(parents=True, exist_ok=True)
    users_file = out / 'usuarios-demo.txt'
    if users_file.exists():
        sys.exit(f'Ya existe {users_file}: la demo ya está sembrada.')
    User = get_user_model()
    lines = ['# Usuarios de prueba de la demo local (base fiscaldev-db). Sin valor fuera de esta demo.', '']

    def member(business, role, email):
        password = secrets.token_urlsafe(12)
        user = User.objects.create_user(username=email, email=email, password=password, first_name=role.capitalize(),
                                        last_name='Demo')
        Membership.objects.create(user=user, business=business, role=role)
        lines.append(f'{business.name} | {role} | {email} | {password}')
        return user

    def sales(business, count):
        product = make_product(business, name='Látex interior 4 L (demo)', sku=f'DEMO-{business.pk}')
        customer = make_customer(business, tax_condition='consumer', doc_type='dni', doc_number='30111222')
        return [make_sale(business, [(product, '1', '1210.00')], customer=customer) for _ in range(count)]

    with transaction.atomic():
        if Business.objects.filter(name__startswith=DEMO_TAG).exists():
            sys.exit('Los negocios de demo ya existen.')
        a = make_business(f'{DEMO_TAG} A', cuit=ISSUER_CUIT)
        b = make_business(f'{DEMO_TAG} B', cuit=OTHER_ISSUER_CUIT)
        for business in (a, b):
            pos = FiscalPointOfSale.objects.get(business=business)
            pos.billing_scope = 'products_services'
            pos.save(update_fields=['billing_scope'])
            pos.set_credentials(DEMO_CREDENTIALS)  # ficticias, cifradas con la clave de demo
        member(a, 'owner', 'duenio-a@demo.local')
        member(a, 'manager', 'encargado-a@demo.local')
        member(b, 'owner', 'duenio-b@demo.local')
        sales_a = sales(a, 8)
        sales_b = sales(b, 2)

    lines += ['', 'Ventas negocio A:'] + [f'  #{s.number} {s.pk}' for s in sales_a]
    lines += ['Ventas negocio B:'] + [f'  #{s.number} {s.pk}' for s in sales_b]
    _write_new(users_file, '\n'.join(lines) + '\n')
    print(f'Demo sembrada: 2 negocios, 3 usuarios, {len(sales_a) + len(sales_b)} ventas.')
    print(f'Usuarios y ventas en {users_file} (las contraseñas no se imprimen).')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('provider')
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--port', type=int, default=18443)
    p.add_argument('--control-port', type=int, default=18444)
    s = sub.add_parser('seed')
    s.add_argument('--out', type=Path, required=True)
    k = sub.add_parser('key')
    k.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if args.command == 'provider':
        cmd_provider(args.out, args.port, args.control_port)
    elif args.command == 'seed':
        cmd_seed(args.out)
    else:
        cmd_key(args.out)


if __name__ == '__main__':
    main()
