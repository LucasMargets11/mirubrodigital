"""Credenciales del plan API DEV de TusFacturasAPP, solo para desarrollo local.

Se leen de un archivo privado **fuera del repositorio** (formato `CLAVE=valor`),
nunca de la base ni de variables versionadas. `load_dev_credentials()` exige
`DEBUG=True` y `FISCAL_DEV_CREDENTIALS_FILE`; en producción el setting queda
vacío aunque la variable exista, así que no hay forma de activarlo ahí.

Nada en este módulo devuelve, registra ni incluye en mensajes de error los
valores: solo nombres de campo y estados. Tampoco hace llamadas de red.

El parseo no importa Django, para que `scripts/check_tusfacturas_dev.py` pueda
comprobar el archivo sin configurar el proyecto.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

# campo lógico -> clave en el archivo
FIELD_KEYS = {
    'apikey': 'TUSFACTURAS_DEV_APIKEY',
    'apitoken': 'TUSFACTURAS_DEV_APITOKEN',
    'usertoken': 'TUSFACTURAS_DEV_USERTOKEN',
    'punto_venta': 'TUSFACTURAS_DEV_PUNTO_VENTA',
}
# Opcionales: no hacen falta para consultar ni emitir.
OPTIONAL_FIELD_KEYS = {
    'webhook_token': 'TUSFACTURAS_DEV_WEBHOOK_TOKEN',  # TF-WebhookToken del punto de venta DEV
    'issuer_cuit': 'TUSFACTURAS_DEV_EMISOR_CUIT',  # CUIT configurado en el espacio API DEV
}
STATUS_BAD_CUIT = 'CUIT inválido (11 dígitos con verificador)'


def valid_cuit(value: str) -> bool:
    if len(value) != 11 or not value.isdigit():
        return False
    weights = (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)
    check = 11 - sum(int(d) * w for d, w in zip(value, weights)) % 11
    check = {11: 0, 10: 9}.get(check, check)
    return check == int(value[-1])
_KEY_TO_FIELD = {v: k for k, v in {**FIELD_KEYS, **OPTIONAL_FIELD_KEYS}.items()}

STATUS_OK = 'completo'
STATUS_EMPTY = 'vacío'
STATUS_MISSING = 'falta la línea'
STATUS_DUPLICATED = 'repetido'
STATUS_QUOTED = 'inválido: tiene comillas'
STATUS_SPACES = 'inválido: tiene espacios'
STATUS_BAD_POS = 'inválido: debe ser un entero entre 1 y 99999'


class DevCredentialsError(RuntimeError):
    """El archivo no se puede usar. El mensaje nunca incluye valores."""


def default_path() -> Path:
    return Path.home() / 'Secretos' / 'tusfacturas-dev' / 'credenciales.env'


def _repo_root() -> Path | None:
    for parent in Path(__file__).resolve().parents:
        if (parent / '.git').exists():
            return parent
    return None


def is_inside_repository(path: Path) -> bool:
    root = _repo_root()
    if root is None:
        return False
    try:
        path.resolve().relative_to(root)
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class FileReport:
    path_exists: bool
    inside_repository: bool = False
    fields: dict[str, str] = field(default_factory=dict)
    unknown_lines: tuple[int, ...] = ()
    malformed_lines: tuple[int, ...] = ()
    optional_fields: dict[str, str] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return (
            self.path_exists and not self.inside_repository and not self.malformed_lines
            and all(self.fields.get(name) == STATUS_OK for name in FIELD_KEYS)
        )


def _field_status(name: str, value: str) -> str:
    if not value:
        return STATUS_EMPTY
    if value[0] in '"\'' or value[-1] in '"\'':
        return STATUS_QUOTED
    if any(ch.isspace() for ch in value):
        return STATUS_SPACES
    if name == 'issuer_cuit' and not valid_cuit(value):
        return STATUS_BAD_CUIT
    if name == 'punto_venta':
        if not value.isdigit() or not 1 <= int(value) <= 99999:
            return STATUS_BAD_POS
    return STATUS_OK


def _read(path: Path) -> tuple[dict[str, str], dict[str, int], list[int], list[int]]:
    values: dict[str, str] = {}
    counts: dict[str, int] = {}
    unknown: list[int] = []
    malformed: list[int] = []
    # utf-8-sig: el Bloc de notas puede guardar con BOM.
    text = path.read_text(encoding='utf-8-sig')
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if '=' not in line:
            malformed.append(lineno)
            continue
        key, value = line.split('=', 1)
        key = key.strip()
        if key not in _KEY_TO_FIELD:
            # Solo el número de línea: un valor pegado suelto no debe aparecer.
            unknown.append(lineno)
            continue
        name = _KEY_TO_FIELD[key]
        counts[name] = counts.get(name, 0) + 1
        values[name] = value.strip()
    return values, counts, unknown, malformed


def inspect_file(path: Path) -> FileReport:
    """Estado de cada campo, sin valores."""
    path = Path(path)
    if not path.is_file():
        return FileReport(path_exists=False)
    if is_inside_repository(path):
        return FileReport(path_exists=True, inside_repository=True)
    values, counts, unknown, malformed = _read(path)
    def status(name):
        if counts.get(name, 0) == 0:
            return STATUS_MISSING
        if counts[name] > 1:
            return STATUS_DUPLICATED
        return _field_status(name, values[name])

    fields = {name: status(name) for name in FIELD_KEYS}
    optional = {name: status(name) for name in OPTIONAL_FIELD_KEYS}
    return FileReport(True, False, fields, tuple(unknown), tuple(malformed), optional)


@dataclass(frozen=True)
class DevCredentials:
    apikey: str = field(repr=False)
    apitoken: str = field(repr=False)
    usertoken: str = field(repr=False)
    point_of_sale: int

    def provider_credentials(self) -> dict[str, str]:
        """Las tres claves con los nombres que espera TusFacturasAPP."""
        return {'apikey': self.apikey, 'apitoken': self.apitoken, 'usertoken': self.usertoken}

    def __repr__(self) -> str:
        return f'<DevCredentials point_of_sale={self.point_of_sale} [credenciales ocultas]>'

    __str__ = __repr__


def dev_receiver_enabled() -> bool:
    """DEBUG o el proceso dedicado al webhook (`config.settings_webhook_dev`)."""
    from django.conf import settings

    return bool(settings.DEBUG or getattr(settings, 'FISCAL_DEV_WEBHOOK_RECEIVER', False))


def _optional_value(name: str, *, allow_receiver: bool = False) -> str:
    from django.conf import settings

    configured = getattr(settings, 'FISCAL_DEV_CREDENTIALS_FILE', '') or ''
    enabled = dev_receiver_enabled() if allow_receiver else settings.DEBUG
    if not enabled or not configured:
        return ''
    path = Path(configured).expanduser()
    report = inspect_file(path)
    if not report.path_exists or report.inside_repository:
        return ''
    if report.optional_fields.get(name) != STATUS_OK:
        return ''
    return _read(path)[0][name]


def load_dev_webhook_token() -> str:
    """Token esperado en `TF-WebhookToken`. Vacío si no se cargó."""
    return _optional_value('webhook_token', allow_receiver=True)


def load_dev_issuer_cuit() -> str:
    """CUIT del espacio API DEV, solo desde el archivo privado. Vacío si falta."""
    return _optional_value('issuer_cuit')


def load_dev_credentials() -> DevCredentials:
    """Lee el archivo privado. Solo con DEBUG=True y el setting configurado."""
    from django.conf import settings

    if not settings.DEBUG:
        raise DevCredentialsError('Las credenciales API DEV solo se leen con DEBUG=True.')
    configured = getattr(settings, 'FISCAL_DEV_CREDENTIALS_FILE', '') or ''
    if not configured:
        raise DevCredentialsError('FISCAL_DEV_CREDENTIALS_FILE no está configurada.')
    path = Path(configured).expanduser()
    report = inspect_file(path)
    if not report.path_exists:
        raise DevCredentialsError('El archivo de credenciales API DEV no existe.')
    if report.inside_repository:
        raise DevCredentialsError('El archivo de credenciales está dentro del repositorio; movelo afuera.')
    if not report.complete:
        pending = sorted(name for name, status in report.fields.items() if status != STATUS_OK)
        raise DevCredentialsError(
            'Credenciales API DEV incompletas o inválidas: ' + ', '.join(pending or ['formato del archivo'])
        )
    values, _, _, _ = _read(path)
    return DevCredentials(
        apikey=values['apikey'],
        apitoken=values['apitoken'],
        usertoken=values['usertoken'],
        point_of_sale=int(values['punto_venta']),
    )
