"""PROD-14 PR 4.2 — cliente HMAC Mi Rubro → agente para privacidad.

    POST {AGENT_TAKEOVER_BASE_URL}/integrations/mirubro/privacy/erasures

Mismo esquema HMAC y MISMA credencial que `human_message_client` (Contract V1
§9): el agente no tiene un secreto separado para esta dirección. Un único
endpoint con `mode`:

- `dry_run`: cuenta, por categoría, lo que el agente tiene de ese alcance
  hasta el corte (sin contenido) y aparte cuántos registros son posteriores. No modifica nada. También se usa para VERIFICAR después de
  ejecutar (todo en cero).
- `execute`: elimina ese alcance en el agente. Idempotente por
  `execution_key`, que queda LIGADA al alcance aprobado: comercio, tipo,
  contacto, corte y `expected_scope_digest` (huella de la identidad de los
  registros y sus relaciones que dio la simulación). Rechaza (409
  `data_changed`) si hay datos posteriores al corte o si la huella actual no
  es la aprobada, y (409 `execution_key_conflict`) la misma clave con otro
  alcance. El agente además exige su propia bandera de ejecución.

La simulación devuelve, además de las cantidades, `scope_digest`: sha256 de
los ids de cada registro y sus relaciones (conversación, lead, mensaje). Dos
conjuntos distintos con las mismas cantidades dan huellas distintas.

Bandera `WHATSAPP_PRIVACY_REMOTE_ENABLED` (apagada): no se hace ninguna
llamada. Nunca se loguea el body (lleva el teléfono), la firma ni el secreto.
`call` nunca lanza por transporte: devuelve un `PrivacyAgentResponse`.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import requests
from django.conf import settings

from .contract import body_sha256, canonical_string, compute_signature, format_utc

PATH = '/integrations/mirubro/privacy/erasures'
HTTP_METHOD = 'POST'
MODES = ('dry_run', 'execute')
_DIGEST = re.compile(r'^[0-9a-f]{64}$')
SCOPES = ('contact', 'business')

KIND_OK = 'ok'
KIND_RETRYABLE = 'retryable'
KIND_TERMINAL = 'terminal'
KIND_DISABLED = 'disabled'   # bandera local apagada o cliente sin configurar: no se llamó

# Categorías que el agente puede informar (cualquier otra clave se descarta).
AGENT_CATEGORIES = (
    'conversations', 'messages', 'leads', 'lead_handoff_reasons', 'lead_notifications', 'proposal_confirmations',
    'integration_outbox', 'human_message_deliveries',
)
KNOWN_AGENT_ERROR_CODES = frozenset({
    'invalid_payload', 'invalid_signature', 'privacy_disabled', 'erasure_execution_disabled', 'takeover_disabled',
    'tls_required', 'data_changed', 'execution_key_conflict',
})


@dataclass(frozen=True)
class PrivacyCommand:
    business_id: int
    scope: str
    mode: str
    cutoff_at: dt.datetime
    execution_key: uuid.UUID
    phone_e164: str | None = None
    # Solo `execute`: huella del alcance aprobado (la de la simulación).
    expected_scope_digest: str | None = None
    event_id: uuid.UUID = field(default_factory=uuid.uuid4)


@dataclass(frozen=True)
class PrivacyAgentResponse:
    kind: str
    http_status: int | None = None
    result: str | None = None
    counts: dict | None = None
    # Registros del alcance POSTERIORES al corte (el contacto volvió a escribir).
    newer_than_cutoff: int = 0
    # Solo `dry_run`: huella de la identidad del alcance hasta el corte.
    scope_digest: str | None = None
    error_code: str | None = None


def remote_enabled() -> bool:
    return bool(getattr(settings, 'WHATSAPP_PRIVACY_REMOTE_ENABLED', False))


def build_body(command: PrivacyCommand) -> bytes:
    if command.mode not in MODES or command.scope not in SCOPES:
        raise ValueError('invalid privacy command')
    if (command.scope == 'contact') != bool(command.phone_e164):
        raise ValueError('contact scope needs exactly one phone')
    if (command.mode == 'execute') != bool(command.expected_scope_digest):
        raise ValueError('execute needs exactly one expected scope digest')
    if command.expected_scope_digest and not _DIGEST.fullmatch(command.expected_scope_digest):
        raise ValueError('invalid expected scope digest')
    body = {
        'event_id': str(command.event_id).lower(),
        'business_id': int(command.business_id),
        'scope': command.scope,
        'mode': command.mode,
        'cutoff_at': format_utc(command.cutoff_at),
        'execution_key': str(command.execution_key).lower(),
    }
    if command.phone_e164:
        body['phone_e164'] = command.phone_e164
    if command.expected_scope_digest:
        body['expected_scope_digest'] = command.expected_scope_digest
    return json.dumps(body, separators=(',', ':')).encode('utf-8')


def _config() -> tuple[str, str, str] | None:
    base_url = getattr(settings, 'AGENT_TAKEOVER_BASE_URL', '') or ''
    key_id = getattr(settings, 'AGENT_TAKEOVER_KEY_ID', '') or ''
    secret = getattr(settings, 'AGENT_TAKEOVER_SECRET', '') or ''
    return (base_url, key_id, secret) if base_url and key_id and secret else None


def build_request(command: PrivacyCommand, *, base_url: str, key_id: str, secret: str, timestamp: int,
                  request_id: str) -> tuple[str, bytes, dict[str, str]]:
    path = urlsplit(base_url).path.rstrip('/') + PATH
    body = build_body(command)
    canonical = canonical_string(
        method=HTTP_METHOD, path=path, timestamp=str(timestamp), request_id=request_id, key_id=key_id,
        body_hash=body_sha256(body),
    )
    parts = urlsplit(base_url)
    headers = {
        'Content-Type': 'application/json',
        'X-Mirubro-Key-Id': key_id,
        'X-Mirubro-Timestamp': str(timestamp),
        'X-Request-Id': request_id,
        'X-Mirubro-Signature': compute_signature(secret, canonical),
    }
    return f'{parts.scheme}://{parts.netloc}{path}', body, headers


def _counts(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    out = {}
    for key in AGENT_CATEGORIES:
        value = raw.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return None
        out[key] = value
    return out


def classify_response(status_code: int, body: bytes, mode: str) -> PrivacyAgentResponse:
    try:
        data = json.loads(body.decode('utf-8')) if body else None
    except (UnicodeDecodeError, ValueError):
        data = None
    if status_code == 200:
        counts = _counts(data.get('counts')) if isinstance(data, dict) else None
        results = ('scanned',) if mode == 'dry_run' else ('erased', 'duplicate')
        if isinstance(data, dict) and data.get('ok') is True and data.get('result') in results and counts is not None:
            newer = data.get('newer_than_cutoff', 0)
            newer = newer if isinstance(newer, int) and not isinstance(newer, bool) and newer >= 0 else 0
            digest = data.get('scope_digest')
            digest = digest if isinstance(digest, str) and _DIGEST.fullmatch(digest) else None
            if mode == 'dry_run' and digest is None:
                # Sin huella de identidad no hay simulación aprobable.
                return PrivacyAgentResponse(kind=KIND_RETRYABLE, http_status=status_code,
                                            error_code='invalid_response')
            return PrivacyAgentResponse(kind=KIND_OK, http_status=200, result=data['result'], counts=counts,
                                        newer_than_cutoff=newer, scope_digest=digest)
        return PrivacyAgentResponse(kind=KIND_RETRYABLE, http_status=status_code, error_code='invalid_response')
    code = None
    if isinstance(data, dict) and isinstance(data.get('error'), dict):
        raw = data['error'].get('code')
        code = raw if raw in KNOWN_AGENT_ERROR_CODES else None
    code = code or f'http_{status_code}'
    if status_code >= 500 or status_code in (408, 429):
        return PrivacyAgentResponse(kind=KIND_RETRYABLE, http_status=status_code, error_code=code)
    return PrivacyAgentResponse(kind=KIND_TERMINAL, http_status=status_code, error_code=code)


def call(command: PrivacyCommand, *, session=None) -> PrivacyAgentResponse:
    """Un intento HTTP (request_id/timestamp/firma nuevos), sin redirects."""
    if not remote_enabled():
        return PrivacyAgentResponse(kind=KIND_DISABLED, error_code='privacy_remote_disabled')
    config = _config()
    if config is None:
        return PrivacyAgentResponse(kind=KIND_DISABLED, error_code='agent_client_not_configured')
    base_url, key_id, secret = config
    url, body, headers = build_request(
        command, base_url=base_url, key_id=key_id, secret=secret, timestamp=int(time.time()),
        request_id=str(uuid.uuid4()),
    )
    http = session or requests
    try:
        response = http.request(
            HTTP_METHOD, url, data=body, headers=headers,
            timeout=getattr(settings, 'AGENT_TAKEOVER_TIMEOUT_SECONDS', 10), allow_redirects=False,
        )
    except requests.Timeout:
        return PrivacyAgentResponse(kind=KIND_RETRYABLE, error_code='timeout')
    except requests.RequestException:
        return PrivacyAgentResponse(kind=KIND_RETRYABLE, error_code='network_error')
    return classify_response(response.status_code, response.content or b'', command.mode)
