"""Transporte HTTPS para `TusFacturasClient`: un solo intento, sin reintentos.

Se pasa explícitamente al cliente; el cliente sigue sin transporte por defecto.
Usa la biblioteca estándar (urllib) con verificación TLS del sistema. Nunca
registra el cuerpo enviado (contiene credenciales).
"""
from __future__ import annotations

import json
import socket
import ssl
import urllib.error
import urllib.request

from django.conf import settings

from .client import TransportError, TransportTimeout


class TransportTLSError(TransportError):
    """Falla de TLS/certificado."""


class TransportConnectionError(TransportError):
    """DNS, conexión rechazada o cortada."""


class DemoProviderRequired(TransportError):
    """Credenciales de la demo local hacia un destino que no es el proveedor falso."""


def https_post_json(url: str, payload: dict, timeout: float) -> tuple[int, str]:
    if not url.startswith('https://'):
        raise TransportError('Solo se admite HTTPS.')
    # Segunda barrera (cubre también los scripts): las credenciales de la demo
    # local nunca viajan a un destino que no sea el proveedor falso.
    from .demo_guard import issues as demo_issues

    if demo_issues(payload, url):
        raise DemoProviderRequired()
    data = json.dumps(payload).encode('utf-8')
    request = urllib.request.Request(
        url, data=data, method='POST',
        headers={'Content-Type': 'application/json; charset=utf-8', 'Accept': 'application/json'},
    )
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    # Solo desarrollo y pruebas: confiar además en la CA del proveedor falso
    # local. Con DEBUG=False se ignora.
    dev_ca = getattr(settings, 'FISCAL_DEV_PROVIDER_CA_FILE', '') if settings.DEBUG else ''
    if dev_ca:
        context.load_verify_locations(cafile=dev_ca)
    # Sin redirecciones automáticas que reenvíen el cuerpo a otro destino.
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context), _NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError as exc:  # 4xx/5xx/3xx: hay respuesta
        body = exc.read().decode('utf-8', errors='replace') if exc.fp else ''
        return exc.code, body
    except (socket.timeout, TimeoutError) as exc:
        raise TransportTimeout() from exc
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise TransportTimeout() from exc
        if isinstance(reason, ssl.SSLError):
            raise TransportTLSError() from exc
        raise TransportConnectionError() from exc
    except ssl.SSLError as exc:
        raise TransportTLSError() from exc
    except OSError as exc:
        raise TransportConnectionError() from exc


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
