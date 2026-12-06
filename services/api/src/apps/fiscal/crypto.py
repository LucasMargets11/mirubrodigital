"""Cifrado de las credenciales del proveedor fiscal (TusFacturasAPP).

Mismo patrón que `merchant_payments.crypto` y `leads.crypto`: Fernet con una
clave propia (`FISCAL_PROVIDER_ENCRYPTION_KEY`), separada de las demás para
poder rotarla sin afectar otros secretos.

A diferencia de `EncryptedTextField`, el cifrado es explícito: leer la fila no
descifra nada. Así, sin clave, la configuración fiscal se sigue pudiendo
consultar (estado, faltantes) y solo fallan las operaciones que necesitan las
credenciales. Nunca hay *fallback* a texto plano.
"""
from __future__ import annotations

import json

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings


class FiscalCredentialsError(RuntimeError):
    """No se pudieron cifrar o descifrar credenciales. El mensaje nunca
    incluye valores, texto cifrado ni la clave: puede llegar a logs."""


def is_valid_fernet_key(key) -> bool:
    try:
        Fernet(key.encode() if isinstance(key, str) else key)
    except (ValueError, TypeError):
        return False
    return True


def encryption_available() -> bool:
    key = getattr(settings, 'FISCAL_PROVIDER_ENCRYPTION_KEY', '') or ''
    return bool(key) and is_valid_fernet_key(key)


def _fernet() -> Fernet:
    key = getattr(settings, 'FISCAL_PROVIDER_ENCRYPTION_KEY', '') or ''
    if not key:
        raise FiscalCredentialsError('FISCAL_PROVIDER_ENCRYPTION_KEY no está configurada.')
    if not is_valid_fernet_key(key):
        raise FiscalCredentialsError('FISCAL_PROVIDER_ENCRYPTION_KEY no es una clave Fernet válida.')
    return Fernet(key.encode() if isinstance(key, str) else key)


def encrypt_credentials(values: dict[str, str]) -> str:
    return _fernet().encrypt(json.dumps(values, sort_keys=True).encode()).decode()


def decrypt_credentials(ciphertext: str) -> dict[str, str]:
    if not ciphertext:
        raise FiscalCredentialsError('El punto de venta no tiene credenciales cargadas.')
    try:
        raw = _fernet().decrypt(ciphertext.encode())
    except InvalidToken as exc:
        raise FiscalCredentialsError('No se pudieron descifrar las credenciales guardadas.') from exc
    return json.loads(raw.decode())
