"""PROD-14 PR 4.1 — Platform Admin › WhatsApp (operación centralizada).

Lectura (superadmin u operations; `no-store`, sin auditoría, como el GET de
conexiones por cliente):

  GET whatsapp/overview/              KPIs, señales operativas y último chequeo
  GET whatsapp/channels/              canales de todos los comercios (filtros, paginado)
  GET whatsapp/signups/               altas de Embedded Signup
  GET whatsapp/disconnections/        desconexiones (abiertas, escaladas, sin credencial)
  GET whatsapp/credential-incidents/  rechazos de credencial informados por el agente
  GET whatsapp/isolation/             violaciones de aislamiento (en vivo) y chequeos
  GET whatsapp/deletion-requests/     solicitudes de eliminación (solo seguimiento)
  GET whatsapp/audit/                 auditoría WHATSAPP_* (detalles filtrados)

Operaciones (todas reutilizan servicios existentes, exigen `confirm: true`,
quedan auditadas y comparten el throttle `admin_whatsapp_ops`):

  POST whatsapp/isolation/check/                    superadmin u operations. Corre
       el chequeo detectivo (solo lectura + auditoría). Body vacío.
  POST whatsapp/disconnections/<id>/retry/          superadmin. `request_manual_retry`.
  POST whatsapp/disconnections/<id>/close/          superadmin. `close_unconfirmed`.
  POST whatsapp/incidents/resolution/               superadmin. Registra en la
       auditoría la resolución manual de un incidente; NO cambia su estado.

Cierre PR 4.1 — datos restringidos por rol (mismo `internal_role` que ya decide
lectura/escritura): el código público de seguimiento de una solicitud de
eliminación completo y las notas de texto libre del equipo solo se devuelven a
superadmin (quien puede escribirlas); operations ve el código enmascarado y si
existe una nota (`note_restricted`).

Ninguna respuesta incluye tokens, códigos de autorización, PIN, secretos ni
contenido de conversaciones. No hay operación para eliminar datos ni para
marcar solicitudes de eliminación como eliminadas (PR 4.2).
"""
from __future__ import annotations

import datetime as dt
import uuid

from django.db import transaction
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.accounts.models import AccessAuditLog
from apps.accounts.platform_audit import record_platform_action
from apps.accounts.platform_permissions import HasInternalRole, IsPlatformStaff, _current_profile

from .models import WhatsAppCredentialRejection, WhatsAppDisconnection, WhatsAppEmbeddedSignup
from .services import whatsapp_disconnection as wd
from .services import whatsapp_operations as ops
from .services.waba_isolation_check import AUDIT_ACTION as ISOLATION_VIOLATION_ACTION
from .services.waba_isolation_check import run_waba_isolation_check

READ_ROLES = ['superadmin', 'operations']
WRITE_ROLES = ['superadmin']
NOTE_MAX = 280
# PR 4.1: entre dos reintentos manuales de la misma desconexión.
MANUAL_RETRY_COOLDOWN = dt.timedelta(minutes=10)

RESOLUTION_OUTCOMES = ('resolved_manually', 'no_action_required', 'escalated_externally')
ESCALATION_ERRORS = {
    'reviewer_not_staff': (403, 'Solo el equipo de la plataforma puede operar.'),
    'note_required': (400, 'Motivo requerido (1 a 280 caracteres).'),
    'already_completed': (409, 'La desconexión ya está completada.'),
    wd.CREDENTIAL_UNAVAILABLE: (409, 'La credencial propia de la desconexión ya no existe o es ilegible: '
                                     'corresponde cerrarla como no confirmada.'),
    wd.CREDENTIAL_NOT_OWNED: (409, 'La credencial no es propia del comercio: corresponde cerrarla como no confirmada.'),
}


def sees_restricted(request) -> bool:
    """Notas libres y códigos de seguimiento completos: solo WRITE_ROLES."""
    profile = _current_profile(request.user)
    return bool(profile and profile.internal_role in WRITE_ROLES)


def _no_store(body: dict, status: int = 200) -> Response:
    response = Response(body, status=status)
    response['Cache-Control'] = 'no-store'
    return response


def _error(status: int, code: str, detail: str, field: str | None = None, retryable: bool = False) -> Response:
    return _no_store({'code': code, 'detail': detail, 'field': field, 'retryable': retryable}, status)


class WhatsAppOpsThrottle(ScopedRateThrottle):
    """Throttle por usuario de las operaciones (mismo patrón que la vinculación)."""
    scope_attr = 'ops_throttle_scope'


class _ReadView(APIView):
    http_method_names = ['get', 'head', 'options']
    permission_classes = [IsAuthenticated, IsPlatformStaff, HasInternalRole]
    allowed_internal_roles = READ_ROLES
    filters: dict[str, tuple] = {}

    def _filters(self, request) -> tuple[dict | None, Response | None]:
        values = {}
        for name, allowed in self.filters.items():
            value = (request.query_params.get(name) or '').strip()
            if value and value not in allowed:
                return None, _error(400, 'invalid_filter', f'Filtro inválido: {name}.', name)
            values[name] = value or None
        values['search'] = (request.query_params.get('search') or '').strip()[:80] or None
        values['page'] = request.query_params.get('page')
        values['page_size'] = request.query_params.get('page_size')
        return values, None


class AdminWhatsAppOverviewView(_ReadView):
    def get(self, request):
        return _no_store(ops.overview())


class AdminWhatsAppChannelsView(_ReadView):
    filters = {
        'status': ops.CHANNEL_STATUS_FILTERS, 'origin': ops.CHANNEL_ORIGIN_FILTERS,
        'attention': ops.CHANNEL_ATTENTION_FILTERS,
    }

    def get(self, request):
        values, invalid = self._filters(request)
        if invalid:
            return invalid
        return _no_store(ops.list_channels(**values))


class AdminWhatsAppSignupsView(_ReadView):
    filters = {'state': ops.SIGNUP_FILTERS}

    def get(self, request):
        values, invalid = self._filters(request)
        if invalid:
            return invalid
        values['state'] = values['state'] or 'open'
        return _no_store(ops.list_signups(**values))


class AdminWhatsAppDisconnectionsView(_ReadView):
    filters = {'state': ops.DISCONNECTION_FILTERS}

    def get(self, request):
        values, invalid = self._filters(request)
        if invalid:
            return invalid
        values['state'] = values['state'] or 'open'
        return _no_store(ops.list_disconnections(**values))


class AdminWhatsAppCredentialIncidentsView(_ReadView):
    filters = {'state': ops.REJECTION_FILTERS}

    def get(self, request):
        values, invalid = self._filters(request)
        if invalid:
            return invalid
        values['state'] = values['state'] or 'open'
        return _no_store(ops.list_credential_incidents(**values, include_notes=sees_restricted(request)))


class AdminWhatsAppIsolationView(_ReadView):
    def get(self, request):
        return _no_store(ops.isolation_status(include_notes=sees_restricted(request)))


class AdminWhatsAppDeletionRequestsView(_ReadView):
    filters = {'state': ops.DELETION_FILTERS}

    def get(self, request):
        values, invalid = self._filters(request)
        if invalid:
            return invalid
        return _no_store(ops.list_deletion_requests(
            state=values['state'] or 'open', page=values['page'], page_size=values['page_size'],
            full_codes=sees_restricted(request),
        ))


class AdminWhatsAppAuditView(_ReadView):
    def get(self, request):
        values, invalid = self._filters(request)
        if invalid:
            return invalid
        action = (request.query_params.get('action') or '').strip()
        if action and not action.startswith('WHATSAPP_'):
            return _error(400, 'invalid_filter', 'Filtro inválido: action.', 'action')
        return _no_store(ops.list_audit(
            action=action or None, search=values['search'],
            entity_type=(request.query_params.get('entity_type') or '').strip() or None,
            entity_id=(request.query_params.get('entity_id') or '').strip() or None,
            page=values['page'], page_size=values['page_size'], include_notes=sees_restricted(request),
        ))


# ── Operaciones ──────────────────────────────────────────────────────────────

def _parse_body(data, fields: tuple[str, ...]) -> tuple[dict | None, Response | None]:
    """Body exacto: `fields` (texto) + `confirm: true`. Sin repetir valores en errores."""
    if not isinstance(data, dict):
        return None, _error(400, 'invalid_request', 'El cuerpo debe ser un objeto JSON.')
    unexpected = sorted(set(data) - set(fields) - {'confirm'})
    if unexpected:
        return None, _error(400, 'unexpected_fields', f'Campos no admitidos: {", ".join(unexpected)}.', unexpected[0])
    if data.get('confirm') is not True:
        return None, _error(400, 'confirmation_required', 'Confirmación explícita requerida.', 'confirm')
    values = {}
    for field in fields:
        value = data.get(field)
        if not isinstance(value, str) or not value.strip() or len(value) > (NOTE_MAX if field in ('reason', 'note') else 64):
            return None, _error(400, 'invalid_field', 'Campo requerido o inválido.', field)
        values[field] = value.strip()
    return values, None


class _WriteView(APIView):
    http_method_names = ['post', 'options']
    permission_classes = [IsAuthenticated, IsPlatformStaff, HasInternalRole]
    allowed_internal_roles = WRITE_ROLES
    throttle_classes = [WhatsAppOpsThrottle]
    ops_throttle_scope = 'admin_whatsapp_ops'


def _disconnection_response(item, *, outcome: str) -> Response:
    now = timezone.now()
    names = ops._business_names([item.business_id])
    return _no_store({
        'contract_version': ops.CONTRACT_VERSION, 'outcome': outcome, 'evaluated_at': now.isoformat(),
        'disconnection': ops.disconnection_row(item, now, names),
    })


def _escalation_error(code: str) -> Response:
    status, detail = ESCALATION_ERRORS.get(code, (409, 'Operación no permitida en el estado actual.'))
    return _error(status, code, detail, 'reason' if code == 'note_required' else None)


class AdminWhatsAppDisconnectionRetryView(_WriteView):
    """Reintento manual de la limpieza remota. Restricciones (además de las del
    servicio: credencial propia vigente, no completada): solo `action_required`
    (no mientras un trabajador la tiene tomada) y un reintento manual cada
    `MANUAL_RETRY_COOLDOWN` por desconexión."""

    def post(self, request, disconnection_id):
        body, invalid = _parse_body(request.data, ('reason',))
        if invalid:
            return invalid
        item = WhatsAppDisconnection.objects.filter(pk=disconnection_id).first()
        if item is None:
            return _error(404, 'not_found', 'Desconexión no encontrada.')
        if item.status == WhatsAppDisconnection.Status.COMPLETED:
            return _escalation_error('already_completed')
        if item.status != WhatsAppDisconnection.Status.ACTION_REQUIRED:
            return _error(409, 'retry_not_applicable', 'La limpieza remota está en curso: esperar su resultado.',
                          retryable=True)
        recent = AccessAuditLog.objects.filter(
            action='WHATSAPP_DISCONNECTION_RETRY_REQUESTED', entity_type='whatsapp_disconnection',
            entity_id=str(item.pk), created_at__gte=timezone.now() - MANUAL_RETRY_COOLDOWN,
        ).exists()
        if recent:
            return _error(409, 'retry_cooldown', 'Ya se pidió un reintento manual hace menos de 10 minutos.',
                          retryable=True)
        try:
            item = wd.request_manual_retry(item.pk, reviewer=request.user, note=body['reason'])
        except wd.EscalationError as exc:
            return _escalation_error(exc.code)
        return _disconnection_response(item, outcome='retry_scheduled')


class AdminWhatsAppDisconnectionCloseView(_WriteView):
    """Cierre manual como `unconfirmed` (descarta la credencial propia; no afirma
    que Meta haya dejado de enviar avisos ni revoca permisos en Meta)."""

    def post(self, request, disconnection_id):
        body, invalid = _parse_body(request.data, ('reason',))
        if invalid:
            return invalid
        if not WhatsAppDisconnection.objects.filter(pk=disconnection_id).exists():
            return _error(404, 'not_found', 'Desconexión no encontrada.')
        try:
            item = wd.close_unconfirmed(disconnection_id, reason='manual', reviewer=request.user, note=body['reason'])
        except wd.EscalationError as exc:
            return _escalation_error(exc.code)
        return _disconnection_response(item, outcome='closed_unconfirmed')


def _uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except (TypeError, ValueError):
        return None


class AdminWhatsAppIncidentResolutionView(_WriteView):
    """Registra la resolución manual de un incidente que quedó para el equipo.
    Solo AUDITORÍA (`WHATSAPP_INCIDENT_RESOLUTION_NOTED`): no cambia el estado
    técnico del incidente, no invalida ni restaura credenciales y no toca
    canales. El incidente sigue visible con la resolución registrada."""

    def post(self, request):
        body, invalid = _parse_body(request.data, ('entity_type', 'entity_id', 'outcome', 'note'))
        if invalid:
            return invalid
        if body['outcome'] not in RESOLUTION_OUTCOMES:
            return _error(400, 'invalid_field', 'Resultado inválido.', 'outcome')
        entity_type, entity_id = body['entity_type'], body['entity_id']
        business, platform_scope = None, False
        if entity_type == 'whatsapp_credential_rejection':
            pk = _uuid(entity_id)
            item = WhatsAppCredentialRejection.objects.filter(pk=pk).select_related('business').first() if pk else None
            if item is None:
                return _error(404, 'not_found', 'Incidente no encontrado.')
            if item.status not in ops.REVIEW_REJECTION_STATUSES:
                return _error(409, 'incident_not_reviewable', 'Ese rechazo no está pendiente de revisión del equipo.')
            business, entity_id = item.business, str(item.pk)
        elif entity_type == 'whatsapp_embedded_signup':
            pk = _uuid(entity_id)
            item = WhatsAppEmbeddedSignup.objects.filter(pk=pk).select_related('business').first() if pk else None
            if item is None:
                return _error(404, 'not_found', 'Alta no encontrada.')
            if item.status != WhatsAppEmbeddedSignup.Status.FAILED:
                return _error(409, 'incident_not_reviewable', 'Solo se registran resoluciones de altas fallidas.')
            business, entity_id = item.business, str(item.pk)
        elif entity_type == 'waba_isolation_violation':
            if not entity_id.isdigit() or not AccessAuditLog.objects.filter(
                pk=int(entity_id), action=ISOLATION_VIOLATION_ACTION,
            ).exists():
                return _error(404, 'not_found', 'Detección no encontrada.')
            platform_scope = True
        else:
            return _error(400, 'invalid_field', 'Tipo de incidente no admitido.', 'entity_type')
        with transaction.atomic():
            audit = record_platform_action(
                action=ops.INCIDENT_RESOLUTION_ACTION, actor=request.user, business=business,
                platform_scope=platform_scope, entity_type=entity_type, entity_id=entity_id,
                details={
                    'source': 'platform_admin', 'outcome': body['outcome'], 'note': body['note'],
                    'local_effect': 'none',
                },
            )
        return _no_store({
            'contract_version': ops.CONTRACT_VERSION, 'recorded': True, 'state_changed': False,
            'audit_id': audit.pk, 'entity_type': entity_type, 'entity_id': entity_id, 'outcome': body['outcome'],
        }, 201)


class AdminWhatsAppIsolationCheckView(_WriteView):
    """Ejecuta ahora el chequeo detectivo de aislamiento (solo lectura de datos;
    deja el latido y, si hay violaciones, su evidencia en la auditoría)."""
    allowed_internal_roles = READ_ROLES

    def post(self, request):
        data = request.data
        if not isinstance(data, dict):
            return _error(400, 'invalid_request', 'El cuerpo debe ser un objeto JSON.')
        unexpected = sorted(set(data) - {'confirm'})
        if unexpected:
            return _error(400, 'unexpected_fields', f'Campos no admitidos: {", ".join(unexpected)}.', unexpected[0])
        if data.get('confirm') is not True:
            return _error(400, 'confirmation_required', 'Confirmación explícita requerida.', 'confirm')
        run_waba_isolation_check(actor=request.user)
        return _no_store(ops.isolation_status(include_notes=sees_restricted(request)))
