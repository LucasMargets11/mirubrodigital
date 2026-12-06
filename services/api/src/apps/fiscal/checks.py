"""Chequeo de la clave de cifrado fiscal.

Sin `FISCAL_PROVIDER_ENCRYPTION_KEY` no hay error: la integración queda sin
poder guardar ni usar credenciales y el resto de Mi Rubro funciona. Una clave
presente pero inválida sí es un error de configuración.
"""
from __future__ import annotations

from django.conf import settings
from django.core import checks

from .crypto import is_valid_fernet_key


@checks.register(checks.Tags.security)
def check_fiscal_encryption_key(app_configs=None, **kwargs):
    key = getattr(settings, 'FISCAL_PROVIDER_ENCRYPTION_KEY', '') or ''
    if key and not is_valid_fernet_key(key):
        return [checks.Error(
            'FISCAL_PROVIDER_ENCRYPTION_KEY no es una clave Fernet válida.',
            hint='Generá una con Fernet.generate_key() o dejala vacía (integración sin credenciales).',
            id='fiscal.E001',
        )]
    return []
