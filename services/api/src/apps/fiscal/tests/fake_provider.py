"""Proveedor falso local (HTTPS en 127.0.0.1) para las pruebas del incremento 3.

Atiende `nuevo_encola` y `consulta_avanzada` con escenarios. Nunca sale a
internet. Genera una CA y un certificado de servidor efímeros: el transporte
real (`https_post_json`) los acepta solo con DEBUG y `FISCAL_DEV_PROVIDER_CA_FILE`.

No guarda valores de credenciales: solo registra si llegaron.
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import json
import ssl
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

CREDENTIAL_KEYS = ('apitoken', 'apikey', 'usertoken')


def _certificates(folder: Path) -> tuple[str, str, str]:
    now = dt.datetime.now(dt.timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'CA de prueba fiscal')])
    ca_ski = x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key())
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name)
          .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False,
                                       data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                       crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
          .add_extension(ca_ski, critical=False)
          .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski), critical=False)
          .sign(ca_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, '127.0.0.1')]))
            .issuer_name(ca_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),
                           critical=False)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                         crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski), critical=False)
            .sign(ca_key, hashes.SHA256()))
    ca_file, cert_file, key_file = folder / 'ca.pem', folder / 'server.pem', folder / 'server.key'
    ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    cert_file.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return str(ca_file), str(cert_file), str(key_file)


class FakeProvider:
    """Escenarios:
    - `enqueue`: ok | reject (HTTP 200 + error S) | slow (responde después del
      timeout; el comprobante SÍ llegó) | http500 | garbage | no_echo
    - `consult`: auto (devuelve lo recibido como `consult_status`) | not_found
    """

    def __init__(self, port: int = 0):
        self._dir = tempfile.TemporaryDirectory()
        self.ca_file, cert, key = _certificates(Path(self._dir.name))
        self.enqueue_mode = 'ok'
        self.consult_mode = 'auto'
        self.consult_status = 'EMITIDO'
        self.slow_seconds = 2.5
        self.lock = threading.Lock()
        self.received: dict[str, dict] = {}
        self.enqueue_calls = 0
        self.consult_calls = 0
        self.credentials_seen: list[bool] = []
        self.next_number = 1
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # sin logs
                pass

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length) or b'{}')
                provider.credentials_seen.append(all(body.get(k) for k in CREDENTIAL_KEYS))
                clean = {k: v for k, v in body.items() if k not in CREDENTIAL_KEYS}
                if self.path.endswith('/facturacion/nuevo_encola'):
                    status, payload = provider._enqueue(clean)
                elif self.path.endswith('/facturacion/consulta_avanzada'):
                    status, payload = provider._consult(clean)
                else:
                    status, payload = 404, {'error': 'S'}
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                try:
                    self.send_response(status)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError, ssl.SSLError, OSError):
                    pass  # el cliente ya cortó por timeout

        self.server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
        self.server.daemon_threads = True
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f'https://127.0.0.1:{self.server.server_address[1]}/app/api/v2'

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self._dir.cleanup()

    def _enqueue(self, body):
        comp = body.get('comprobante') or {}
        reference = comp.get('external_reference', '')
        with self.lock:
            self.enqueue_calls += 1
            mode = self.enqueue_mode
            if mode in ('ok', 'slow', 'no_echo'):
                self.received[reference] = body
        if mode == 'reject':
            return 200, {'error': 'S', 'errores': ['TFC-9999: dato de prueba inválido'], 'rta': '',
                         'external_reference': reference}
        if mode == 'http500':
            return 500, {'error': 'S'}
        if mode == 'garbage':
            return 200, b'<html>no es json</html>'
        if mode == 'slow':
            time.sleep(self.slow_seconds)
        return 200, {'error': 'N', 'errores': [], 'rta': 'El comprobante se ha guardado correctamente',
                     'cae': ' ', 'comprobante_nro': '00003-00000000',
                     'external_reference': '' if mode == 'no_echo' else reference}

    def _consult(self, body):
        reference = (body.get('comprobante') or {}).get('external_reference', '')
        with self.lock:
            self.consult_calls += 1
            sent = self.received.get(reference) if self.consult_mode == 'auto' else None
            number = self.next_number
        if sent is None:
            return 200, {'error': 'N', 'errores': [], 'total': 0, 'comprobantes': []}
        comp, client = sent.get('comprobante') or {}, sent.get('cliente') or {}
        return 200, {'error': 'N', 'errores': [], 'total': 1, 'comprobantes': [{
            'cliente': {'documento_tipo': client.get('documento_tipo'), 'documento_nro': client.get('documento_nro')},
            'comprobante': {'tipo': comp.get('tipo'), 'punto_venta': comp.get('punto_venta'), 'numero': number,
                            'total': comp.get('total'), 'external_reference': reference,
                            'status': self.consult_status, 'cae': ' ', 'vencimiento_cae': ''},
        }]}
