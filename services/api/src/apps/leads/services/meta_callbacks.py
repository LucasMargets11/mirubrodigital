"""Callbacks firmados de Meta: desautorización y eliminación de datos — PROD-14 PR 3.

Contrato verificado en la documentación de Meta (2026-12-21):
- Data Deletion Request Callback: POST con el campo `signed_request`; se
  responde JSON `{"url": ..., "confirmation_code": ...}`; la URL muestra a la
  persona, en lenguaje claro, el estado de su solicitud. El `signed_request`
  trae `user_id`, un id de usuario PROPIO de la app (ASID).
- `signed_request` = `<firma base64url>.<payload base64url>`, firma
  HMAC-SHA256 del payload codificado con el App Secret, `algorithm`
  `HMAC-SHA256`.
- Deauthorize Callback: existe y se configura en el panel de la app; Meta NO
  documenta su payload ni si se dispara para tokens de integración de
  Embedded Signup. Se asume el mismo `signed_request` solo para validar la
  firma: el evento se registra y no cambia nada.

Asociación: Mi Rubro no guarda el ASID de nadie (el alta usa el token de
integración del negocio; ni el canje ni la verificación leen `user_id`). Por
eso ninguna de las dos solicitudes se asocia a un comercio ni borra datos: el
id NO verificado contra datos propios no alcanza para elegir qué borrar. Del
id se guarda solo un HMAC, para deduplicar. La revocación real de acceso
llega por `account_update` (ver `whatsapp_account_events`) o por el rechazo de
la credencial en Meta.
"""
from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import hmac
import json
import logging
import re
import secrets

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from ..models import MetaDataDeletionRequest

logger = logging.getLogger('apps.leads.meta_callbacks')

MAX_SIGNED_REQUEST_LENGTH = 8192
ALGORITHM = 'HMAC-SHA256'
_USER_ID_RE = re.compile(r'^[0-9]{1,32}$')
_CODE_RE = re.compile(r'^[A-F0-9]{16}$')
STATUS_PATH = '/privacidad/eliminacion-de-datos'


class SignedRequestError(Exception):
    """Firma o formato inválido. Nunca incluye el contenido recibido."""


def _b64url_decode(value: str) -> bytes:
    if not value or not re.fullmatch(r'[A-Za-z0-9_\-]+=*', value):
        raise SignedRequestError('encoding')
    try:
        return base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))
    except (binascii.Error, ValueError):
        raise SignedRequestError('encoding') from None


def parse_signed_request(raw, *, app_secret: str | None = None) -> dict:
    """Valida firma y forma. Devuelve el payload decodificado."""
    secret = app_secret if app_secret is not None else getattr(settings, 'WHATSAPP_APP_SECRET', '')
    if not secret:
        raise SignedRequestError('not_configured')
    if not isinstance(raw, str) or not (3 <= len(raw) <= MAX_SIGNED_REQUEST_LENGTH) or raw.count('.') != 1:
        raise SignedRequestError('format')
    encoded_signature, encoded_payload = raw.split('.', 1)
    signature = _b64url_decode(encoded_signature)
    expected = hmac.new(secret.encode(), encoded_payload.encode('ascii'), hashlib.sha256).digest()
    if not hmac.compare_digest(signature, expected):
        raise SignedRequestError('signature')
    try:
        payload = json.loads(_b64url_decode(encoded_payload).decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise SignedRequestError('payload') from None
    if not isinstance(payload, dict) or str(payload.get('algorithm', '')).upper() != ALGORITHM:
        raise SignedRequestError('algorithm')
    user_id = payload.get('user_id')
    if isinstance(user_id, int) and not isinstance(user_id, bool):
        user_id = str(user_id)
    if not isinstance(user_id, str) or not _USER_ID_RE.fullmatch(user_id):
        raise SignedRequestError('user_id')
    payload['user_id'] = user_id
    return payload


def _user_digest(user_id: str) -> str:
    return hmac.new(settings.SECRET_KEY.encode(), f'meta-asid:{user_id}'.encode(), hashlib.sha256).hexdigest()


def _issued_at(payload: dict) -> dt.datetime | None:
    value = payload.get('issued_at')
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 2 ** 34:
        return dt.datetime.fromtimestamp(value, tz=dt.timezone.utc)
    return None


def _system_audit(action: str, **details) -> None:
    from apps.accounts.models import AccessAuditLog

    AccessAuditLog.objects.create(
        action=action, actor=None, actor_type=AccessAuditLog.ActorType.SYSTEM, business=None,
        entity_type='meta_callback', details={'source': 'meta', **details},
    )


def handle_deauthorize(payload: dict) -> None:
    """Registro sin efectos: ver docstring del módulo."""
    with transaction.atomic():
        _system_audit(
            'META_DEAUTHORIZE_RECEIVED', user_digest=_user_digest(payload['user_id'])[:16],
            issued_at=(_issued_at(payload).isoformat() if _issued_at(payload) else None), local_effect='none',
        )
    logger.info('meta_callbacks deauthorize recorded')


def status_url(code: str) -> str:
    base = str(getattr(settings, 'FRONTEND_URL', '')).rstrip('/')
    return f'{base}{STATUS_PATH}?codigo={code}'


def handle_data_deletion(payload: dict) -> MetaDataDeletionRequest:
    """Registra (o reutiliza) la solicitud de esa persona. Idempotente por persona.

    PR 3.1: la solicitud pasa de `received` a `review_pending` con
    `identification=unidentifiable` en la misma transacción. No guardar el id
    de Facebook NO prueba que no haya datos de esa persona (pudo escribirle a
    un comercio por WhatsApp): eso solo lo decide una revisión manual. Una
    solicitud repetida después de una decisión final vuelve a revisión."""
    digest = _user_digest(payload['user_id'])
    issued_at = _issued_at(payload)
    for _ in range(3):
        existing = MetaDataDeletionRequest.objects.filter(user_digest=digest).first()
        if existing is not None:
            with transaction.atomic():
                locked = MetaDataDeletionRequest.objects.select_for_update().get(pk=existing.pk)
                locked.requests_count += 1
                fields = ['requests_count', 'updated_at']
                if locked.status in MetaDataDeletionRequest.FINAL or locked.status == Status.ERROR:
                    previous = locked.status
                    locked.status = Status.REVIEW_PENDING
                    fields.append('status')
                    _system_audit(
                        'META_DATA_DELETION_REOPENED', request_id=str(locked.pk), previous_status=previous,
                        status=locked.status, local_effect='none',
                    )
                locked.save(update_fields=fields)
            return locked
        try:
            with transaction.atomic():
                created = MetaDataDeletionRequest.objects.create(
                    confirmation_code=secrets.token_hex(8).upper(), user_digest=digest,
                    status=Status.RECEIVED, issued_at=issued_at,
                )
                _system_audit('META_DATA_DELETION_REQUESTED', request_id=str(created.pk), status=created.status,
                              local_effect='none')
                # Identificación automática: Mi Rubro no indexa datos por el id
                # de usuario de Meta, así que nunca puede asociarla sola.
                created.status = Status.REVIEW_PENDING
                created.identification = Identification.UNIDENTIFIABLE
                created.save(update_fields=['status', 'identification', 'updated_at'])
                _system_audit(
                    'META_DATA_DELETION_REVIEW_REQUIRED', request_id=str(created.pk), status=created.status,
                    identification=created.identification, local_effect='none',
                    reason='requester_not_identifiable_automatically',
                )
            return created
        except IntegrityError:
            continue  # otra solicitud simultánea de la misma persona: se reutiliza
    raise SignedRequestError('conflict')


Status = MetaDataDeletionRequest.Status
Identification = MetaDataDeletionRequest.Identification

_REVIEW_IN_PROGRESS = (
    'Recibimos tu solicitud. No pudimos identificar automáticamente qué datos corresponden a tu cuenta, '
    'porque Mi Rubro no guarda tu identificador de Facebook. Eso no significa que no haya datos: la '
    'solicitud queda pendiente de revisión manual.'
)
STATUS_EXPLANATIONS = {
    Status.RECEIVED: 'Recibimos tu solicitud. Está pendiente de revisión.',
    Status.REVIEW_PENDING: _REVIEW_IN_PROGRESS,
    Status.NO_DATA_CONFIRMED: 'Revisamos tu solicitud y confirmamos que no hay datos tuyos para eliminar.',
    Status.DELETED: 'Revisamos tu solicitud y eliminamos los datos que correspondían.',
    Status.ERROR: (
        'Tuvimos un problema al procesar tu solicitud. La vamos a volver a revisar; si necesitás '
        'ayuda, escribinos.'
    ),
}


class ReviewError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# `deleted` NO se registra por revisión: una decisión administrativa no
# completa una eliminación. Queda habilitado cuando exista el procedimiento
# operativo aprobado (PR 4) que la ejecute y la verifique.
REVIEW_OUTCOMES = (Status.REVIEW_PENDING, Status.NO_DATA_CONFIRMED, Status.ERROR)
_NOTE_MAX = 280


def record_review(code: str, *, outcome: str, reviewer, note: str,
                  identification: str | None = None) -> MetaDataDeletionRequest:
    """Registra la decisión de una revisión manual. NO borra nada y nunca
    marca `deleted` (ver `REVIEW_OUTCOMES`). Requiere un usuario del
    equipo de la plataforma (`is_platform_staff`) y una nota operativa (sin datos personales). Auditado."""
    if outcome == Status.DELETED:
        raise ReviewError('deletion_procedure_not_approved')
    if outcome not in REVIEW_OUTCOMES:
        raise ReviewError('invalid_outcome')
    profile = getattr(reviewer, 'account_profile', None) if reviewer is not None else None
    if profile is None or not profile.is_platform_staff or not reviewer.is_active:
        raise ReviewError('reviewer_not_staff')
    note = (note or '').strip()
    if not note or len(note) > _NOTE_MAX:
        raise ReviewError('note_required')
    if identification is not None and identification not in Identification.values:
        raise ReviewError('invalid_identification')
    if not isinstance(code, str) or not _CODE_RE.fullmatch(code):
        raise ReviewError('not_found')
    with transaction.atomic():
        found = MetaDataDeletionRequest.objects.select_for_update().filter(confirmation_code=code).first()
        if found is None:
            raise ReviewError('not_found')
        previous = found.status
        found.status = outcome
        if identification is not None:
            found.identification = identification
        found.reviewed_by = reviewer
        found.reviewed_at = timezone.now()
        found.review_note = note
        found.save()
        _system_audit(
            'META_DATA_DELETION_REVIEWED', request_id=str(found.pk), previous_status=previous,
            status=found.status, identification=found.identification, reviewer_id=reviewer.pk,
            local_effect='record_only',
        )
    return found


def deletion_status(code) -> dict | None:
    if not isinstance(code, str) or not _CODE_RE.fullmatch(code):
        return None
    found = MetaDataDeletionRequest.objects.filter(confirmation_code=code).first()
    if found is None:
        return None
    return {
        'confirmation_code': found.confirmation_code,
        'status': found.status,
        'identification': found.identification,
        'explanation': STATUS_EXPLANATIONS[found.status],
        'received_at': found.created_at.date().isoformat(),
        'reviewed_at': found.reviewed_at.date().isoformat() if found.reviewed_at else None,
    }
