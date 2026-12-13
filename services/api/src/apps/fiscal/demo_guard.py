"""Protección de la demo local: sus credenciales nunca salen de esta máquina.

Las credenciales de los puntos de venta de demo (`scripts/fiscal_dev_demo.py`)
empiezan con `DEMO_CREDENTIAL_PREFIX`. Si un envío o una consulta las usa y el
proveedor configurado no es el falso local (https en 127.0.0.1/localhost), la
operación falla de forma explícita con `demo_requires_fake_provider`, antes de
consumir autorizaciones o abrir conexiones. La protección depende de los datos,
no del entorno: también actúa si se olvidó cargar las variables de la demo.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from django.conf import settings

from .models import CREDENTIAL_FIELDS

DEMO_CREDENTIAL_PREFIX = 'demo-local-'
LOCAL_HOSTS = ('127.0.0.1', 'localhost')
CODE = 'demo_requires_fake_provider'


def is_demo_credentials(values: dict) -> bool:
    return any(str(values.get(name) or '').startswith(DEMO_CREDENTIAL_PREFIX) for name in CREDENTIAL_FIELDS)


def is_local_provider(url: str) -> bool:
    parts = urlsplit(url or '')
    return parts.scheme == 'https' and parts.hostname in LOCAL_HOSTS


def issues(credentials: dict, url: str | None = None) -> list[str]:
    """`[CODE]` si son credenciales de demo y el destino no es el proveedor falso local."""
    if not is_demo_credentials(credentials):
        return []
    return [] if is_local_provider(url or settings.FISCAL_PROVIDER_BASE_URL) else [CODE]
