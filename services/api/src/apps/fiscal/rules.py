"""Reglas fiscales: clase de comprobante, receptor y validaciones.

Matriz respaldada por ARCA (docs/.../DISENO_TUSFACTURAS_ARCA.md §6):
- afip.gob.ar/facturacion/regimen-general/comprobantes.asp (RG 5762 derogó la
  RG 1575 y la clase M desde el 01/12/2025).
- afip.gob.ar/monotributo/ayuda/facturacion.asp.
Todo caso no listado se bloquea explícitamente.
"""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field

from .constants import PROVINCE_CODES

BLOCKING = 'blocking'
WARNING = 'warning'


@dataclass(frozen=True)
class Issue:
    code: str
    message: str
    severity: str = BLOCKING
    detail: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        data = {'code': self.code, 'message': self.message, 'severity': self.severity}
        if self.detail:
            data['detail'] = self.detail
        return data


def only_digits(value: str | None) -> str:
    return ''.join(ch for ch in str(value or '') if ch.isdigit())


_CUIT_WEIGHTS = (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)


def is_valid_cuit(value: str | None) -> bool:
    raw = str(value or '').strip()
    if any(not (ch.isdigit() or ch in '- ') for ch in raw):
        return False
    digits = only_digits(raw)
    if len(digits) != 11:
        return False
    total = sum(int(d) * w for d, w in zip(digits[:10], _CUIT_WEIGHTS))
    check = 11 - (total % 11)
    if check == 11:
        check = 0
    if check == 10:
        return False
    return check == int(digits[10])


def _normalize(text: str) -> str:
    plain = unicodedata.normalize('NFKD', text or '')
    plain = ''.join(ch for ch in plain if not unicodedata.combining(ch))
    return ' '.join(plain.upper().split())


def province_code(text: str | None) -> int | None:
    """Código del proveedor para el nombre de provincia. Solo coincidencia
    exacta (sin distinguir mayúsculas ni acentos); no se infieren alias."""
    return PROVINCE_CODES.get(_normalize(text or ''))


# Condición del receptor (Customer.tax_condition) → código del proveedor.
RECEIVER_CONDITION = {
    'consumer': 'CF',
    'registered': 'RI',
    'monotax': 'M',
    'exempt': 'E',
}

# Documento del receptor (Customer.doc_type) → código del proveedor.
RECEIVER_DOCUMENT = {
    'dni': 'DNI',
    'cuit': 'CUIT',
    'passport': 'PASAPORTE',
}


def voucher_class(*, issuer_vat_condition: str, class_a_authorization: str, receiver_condition: str) -> tuple[str | None, list[Issue]]:
    """Letra del comprobante según emisor y receptor (códigos del proveedor
    para el receptor: CF, RI, M, E). Devuelve (letra, bloqueos)."""
    if issuer_vat_condition in ('monotributo', 'exento'):
        # Monotributistas y exentos emiten C a todos (salvo exportación, E).
        return 'C', []

    if issuer_vat_condition != 'responsable_inscripto':
        return None, [Issue(
            'issuer_condition_unsupported',
            'La condición de IVA del emisor no permite emitir comprobantes desde Mi Rubro.',
            detail={'issuer_vat_condition': issuer_vat_condition or None},
        )]

    if receiver_condition in ('CF', 'E'):
        return 'B', []

    if receiver_condition in ('RI', 'M'):
        if class_a_authorization == 'plain':
            # A también al monotributista; la leyenda del crédito fiscal
            # (Ley 27.618) la imprime el proveedor y no se envía.
            return 'A', []
        if class_a_authorization in ('cbu', 'retention'):
            return None, [Issue(
                'class_a_variant_unsupported',
                'El emisor está autorizado a una clase A con leyenda, que todavía no está soportada.',
                detail={'class_a_authorization': class_a_authorization},
            )]
        return None, [Issue(
            'class_a_authorization_missing',
            'Falta declarar la autorización del emisor para comprobantes clase A.',
        )]

    return None, [Issue(
        'receiver_condition_unsupported',
        'La condición de IVA del receptor no está soportada.',
        detail={'receiver_condition': receiver_condition or None},
    )]
