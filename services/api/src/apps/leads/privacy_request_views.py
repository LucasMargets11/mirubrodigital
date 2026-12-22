"""PROD-14 PR 4.2 — Platform Admin › WhatsApp › Eliminación de datos.

Lectura (superadmin u operations, `no-store`):

  GET whatsapp/privacy-requests/          solicitudes (filtros state, kind; paginado)
  GET whatsapp/privacy-requests/<id>/     detalle: identidad, simulación, ejecución, verificación

Operaciones (solo superadmin; `confirm: true`; auditadas; throttle `admin_whatsapp_ops`):

  POST whatsapp/privacy-requests/                      registrar una solicitud
  POST whatsapp/privacy-requests/<id>/identity/        revisión de identidad y autoridad
  POST whatsapp/privacy-requests/<id>/dry-run/         simulación (no modifica datos)
  POST whatsapp/privacy-requests/<id>/approve/         aprobación ligada a la huella
  POST whatsapp/privacy-requests/<id>/execute/         ejecución/reintento (bandera
       WHATSAPP_PRIVACY_DELETION_EXECUTION_ENABLED; apagada ⇒ 403 execution_disabled)
  POST whatsapp/privacy-requests/<id>/close/           rechazo o cierre sin datos
  POST whatsapp/privacy-requests/<id>/resolve-meta/    resolución de una solicitud de Meta (B):
       alcance revisado, hijas cerradas sin errores; NO declara cumplimiento
       ante Meta ni cambia su estado público

Nunca devuelve el teléfono (solo •••• y los últimos 4), contenido de
conversaciones, tokens ni credenciales. Ver `services.privacy_requests`.
"""
from __future__ import annotations

import uuid

from django.db.models import Q

from .models import PrivacyRequest
from .services import privacy_requests as pr
from .services import whatsapp_operations as ops
from .whatsapp_operations_views import (
    READ_ROLES, WRITE_ROLES, _error, _no_store, _ReadView, _WriteView, sees_restricted,
)

STATE_FILTERS = ('open', 'intervention', 'final', 'all')
INTERVENTION_STATUSES = ('review_pending', 'partially_completed')

ERROR_DETAILS = {
    'not_found': 'Solicitud no encontrada.',
    'invalid_kind': 'Tipo de solicitud inválido.',
    'invalid_field': 'Campo requerido o inválido.',
    'invalid_parent': 'La solicitud principal debe ser de Meta y la hija de contacto.',
    'parent_closed': 'La solicitud principal ya está cerrada.',
    'meta_request_not_found': 'No existe una solicitud de Meta con ese código.',
    'duplicate_open_request': 'Ya hay una solicitud abierta para ese alcance.',
    'identity_already_reviewed': 'La identidad ya fue verificada: el alcance no se cambia.',
    'method_not_allowed': 'Método de verificación o base de autoridad no admitidos para este tipo.',
    'invalid_reference': 'Referencia de evidencia inválida (1 a 64 caracteres, sin datos personales).',
    'business_required': 'Indicar el comercio.',
    'owner_not_verified': 'El usuario indicado no es dueño activo de ese comercio.',
    'invalid_phone': 'Teléfono inválido (formato E.164).',
    'meta_request_has_no_scope': 'Una solicitud de Meta no tiene comercio ni contacto propios: '
                                 'registrar solicitudes de contacto asociadas.',
    'invalid_state': 'Operación no permitida en el estado actual.',
    'fingerprint_mismatch': 'La huella no coincide con la simulación vigente.',
    'dry_run_expired': 'La simulación tiene más de 24 h: repetirla.',
    'impediments_present': 'La simulación tiene impedimentos: resolverlos y repetirla.',
    'nothing_to_delete': 'La simulación no encontró datos: cerrar como «sin datos».',
    'execution_disabled': 'La ejecución destructiva está deshabilitada en este entorno.',
    'no_data_not_verified': 'Solo se cierra sin datos con una simulación completa (ambos sistemas) en cero.',
    'children_open': 'Hay solicitudes de contacto asociadas abiertas.',
    'children_partial': 'Hay solicitudes de contacto asociadas con errores parciales.',
    'meta_use_resolve': 'Una solicitud de Meta se resuelve con «Resolver alcance», no se cierra sin datos.',
    'execution_in_progress': 'Hay un intento de ejecución en curso para esta solicitud.',
    'another_execution_in_progress': 'Hay otra eliminación en curso en el mismo comercio: reintentar después.',
}


def _business_filter(search):
    term = (search or '').strip()
    if not term:
        return None
    if term.isdigit():
        return Q(business_ref=int(term))
    return Q(business__name__icontains=term[:80])


def _privacy_error(exc: pr.PrivacyError):
    return _error(exc.status, exc.code, ERROR_DETAILS.get(exc.code, 'Operación no permitida.'))


def _operations(req: PrivacyRequest) -> dict:
    S = PrivacyRequest.Status
    status = req.status
    return {
        'identity': status in (S.RECEIVED, S.REVIEW_PENDING),
        'dry_run': req.kind != PrivacyRequest.Kind.META_DATA_DELETION and (
            status in (S.IDENTITY_VERIFIED, S.DRY_RUN_READY)
            or (status == S.PARTIALLY_COMPLETED and not req.approved_fingerprint)),
        'approve': status == S.DRY_RUN_READY and not (req.dry_run or {}).get('impediments')
        and bool((req.dry_run or {}).get('total_records')),
        'execute': bool(req.approved_fingerprint) and status in (S.APPROVED, S.PARTIALLY_COMPLETED),
        'close': status not in (*PrivacyRequest.FINAL, S.EXECUTING, S.PARTIALLY_COMPLETED),
        'add_contact_request': req.kind == PrivacyRequest.Kind.META_DATA_DELETION
        and status not in PrivacyRequest.FINAL,
        'resolve_meta': req.kind == PrivacyRequest.Kind.META_DATA_DELETION
        and status not in PrivacyRequest.FINAL and not req.children.exclude(status__in=PrivacyRequest.FINAL).exists(),
    }


def privacy_row(req: PrivacyRequest, *, restricted: bool, names: dict, detail: bool = False) -> dict:
    meta_code = req.meta_request.confirmation_code if req.meta_request_id else None
    row = {
        'id': str(req.pk),
        'kind': req.kind,
        'status': req.status,
        'requester_type': req.requester_type,
        'received_via': req.received_via,
        'business': ops._business_ref(req.business_ref, names),
        'parent_id': str(req.parent_id) if req.parent_id else None,
        'meta_request_code': (meta_code if restricted else ops.mask_code(meta_code)) if meta_code else None,
        'subject_masked': f'•••• {req.subject_last4}' if req.subject_last4 else None,
        'identity': {
            'status': req.identity_status,
            'method': req.identity_method or None,
            'authority': req.authority_basis or None,
            'reviewed_at': ops._iso(req.identity_reviewed_at),
            'reviewed_by': getattr(req.identity_reviewed_by, 'email', None),
        },
        'last_error_code': req.last_error_code or None,
        'needs_intervention': req.status in INTERVENTION_STATUSES or bool(req.last_error_code) or (
            req.status == PrivacyRequest.Status.DRY_RUN_READY and bool((req.dry_run or {}).get('impediments'))),
        'created_at': ops._iso(req.created_at),
        'updated_at': ops._iso(req.updated_at),
        'completed_at': ops._iso(req.completed_at),
        'closed_reason': req.closed_reason or None,
        'operations': _operations(req),
    }
    if detail:
        row.update({
            'identity_evidence_reference': (req.identity_evidence or {}).get('reference'),
            'owner_membership_verified': bool((req.identity_evidence or {}).get('owner_membership_verified')),
            'children': [{'id': str(c.pk), 'status': c.status, 'business': ops._business_ref(c.business_ref, names),
                          'last_error_code': c.last_error_code or None}
                         for c in req.children.order_by('created_at')],
            'children_summary': pr.meta_children_summary(req) if req.kind == PrivacyRequest.Kind.META_DATA_DELETION
            else None,
            'dry_run': req.dry_run or None,
            'dry_run_fingerprint': req.dry_run_fingerprint or None,
            'dry_run_at': ops._iso(req.dry_run_at),
            'dry_run_by': getattr(req.dry_run_by, 'email', None),
            'approved_fingerprint': req.approved_fingerprint or None,
            'approved_at': ops._iso(req.approved_at),
            'approved_by': getattr(req.approved_by, 'email', None),
            'execution': req.execution or None,
            'execution_attempts': req.execution_attempts,
            'execution_started_at': ops._iso(req.execution_started_at),
            'execution_lease_until': ops._iso(req.execution_lease_until),
            'executed_by': getattr(req.executed_by, 'email', None),
            'verification': req.verification or None,
            'verified_at': ops._iso(req.verified_at),
            'execution_enabled': pr.execution_enabled(),
            'remote_enabled': pr.pc.remote_enabled(),
        })
    return row


def _names_for(reqs) -> dict:
    ids = set()
    for r in reqs:
        ids.add(r.business_ref)
        ids.update(c.business_ref for c in r.children.all())
    return ops._business_names(ids)


class AdminPrivacyRequestsView(_ReadView):
    """GET lista (superadmin u operations) y POST alta (solo superadmin)."""
    http_method_names = ['get', 'post', 'head', 'options']
    filters = {'state': STATE_FILTERS, 'kind': tuple(PrivacyRequest.Kind.values)}

    def get_permissions(self):
        self.allowed_internal_roles = WRITE_ROLES if self.request.method == 'POST' else READ_ROLES
        return super().get_permissions()

    def get_throttles(self):
        if self.request.method == 'POST':
            return [_WriteView.throttle_classes[0]()]
        return super().get_throttles()

    ops_throttle_scope = _WriteView.ops_throttle_scope

    def get(self, request):
        values, invalid = self._filters(request)
        if invalid:
            return invalid
        qs = PrivacyRequest.objects.select_related('meta_request', 'identity_reviewed_by')
        state = values['state'] or 'open'
        if state == 'open':
            qs = qs.filter(status__in=PrivacyRequest.OPEN)
        elif state == 'intervention':
            qs = qs.filter(Q(status__in=INTERVENTION_STATUSES) | ~Q(last_error_code=''))
        elif state == 'final':
            qs = qs.filter(status__in=PrivacyRequest.FINAL)
        if values['kind']:
            qs = qs.filter(kind=values['kind'])
        business_q = _business_filter(values['search'])
        if business_q is not None:
            qs = qs.filter(business_q)
        result = ops.paginate(list(qs.order_by('created_at')[:ops.MAX_EVALUATED_CHANNELS]), values['page'],
                              values['page_size'])
        names = _names_for(result['results'])
        restricted = sees_restricted(request)
        result['results'] = [privacy_row(r, restricted=restricted, names=names) for r in result['results']]
        return _no_store({
            'contract_version': ops.CONTRACT_VERSION, 'execution_enabled': pr.execution_enabled(),
            'remote_enabled': pr.pc.remote_enabled(), **result,
        })

    def post(self, request):
        body, invalid = _fields(request.data, required={'kind': str, 'received_via': str, 'requester_type': str},
                                optional={'meta_request_code': str, 'parent_id': str})
        if invalid:
            return invalid
        parent_id = _uuid(body.get('parent_id')) if body.get('parent_id') else None
        if body.get('parent_id') and parent_id is None:
            return _error(400, 'invalid_field', 'Campo requerido o inválido.', 'parent_id')
        try:
            req = pr.create_request(
                actor=request.user, kind=body['kind'], received_via=body['received_via'],
                requester_type=body['requester_type'], meta_request_code=body.get('meta_request_code'),
                parent_id=parent_id,
            )
        except pr.PrivacyError as exc:
            return _privacy_error(exc)
        return _detail(request, req, 201)


def _uuid(value):
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _fields(data, *, required: dict, optional: dict | None = None):
    """Body exacto con tipos; `confirm: true` obligatorio. No repite valores."""
    optional = optional or {}
    if not isinstance(data, dict):
        return None, _error(400, 'invalid_request', 'El cuerpo debe ser un objeto JSON.')
    unexpected = sorted(set(data) - set(required) - set(optional) - {'confirm'})
    if unexpected:
        return None, _error(400, 'unexpected_fields', f'Campos no admitidos: {", ".join(unexpected)}.', unexpected[0])
    if data.get('confirm') is not True:
        return None, _error(400, 'confirmation_required', 'Confirmación explícita requerida.', 'confirm')
    values = {}
    for name, kind in {**required, **optional}.items():
        if name not in data or data[name] in (None, ''):
            if name in required:
                return None, _error(400, 'invalid_field', 'Campo requerido o inválido.', name)
            continue
        value = data[name]
        if kind is int and (not isinstance(value, int) or isinstance(value, bool) or value <= 0):
            return None, _error(400, 'invalid_field', 'Campo requerido o inválido.', name)
        if kind is str and (not isinstance(value, str) or len(value) > 128):
            return None, _error(400, 'invalid_field', 'Campo requerido o inválido.', name)
        values[name] = value.strip() if isinstance(value, str) else value
    return values, None


def _detail(request, req: PrivacyRequest, status: int = 200):
    req = PrivacyRequest.objects.select_related(
        'meta_request', 'identity_reviewed_by', 'dry_run_by', 'approved_by', 'executed_by',
    ).get(pk=req.pk)
    names = _names_for([req])
    return _no_store({
        'contract_version': ops.CONTRACT_VERSION,
        'request': privacy_row(req, restricted=sees_restricted(request), names=names, detail=True),
    }, status)


class AdminPrivacyRequestDetailView(_ReadView):
    def get(self, request, request_id):
        req = PrivacyRequest.objects.filter(pk=request_id).first()
        if req is None:
            return _error(404, 'not_found', ERROR_DETAILS['not_found'])
        return _detail(request, req)


class _PrivacyWrite(_WriteView):
    required: dict = {}
    optional: dict = {}

    def post(self, request, request_id):
        body, invalid = _fields(request.data, required=self.required, optional=self.optional)
        if invalid:
            return invalid
        try:
            req = self.perform(request, request_id, body)
        except pr.PrivacyError as exc:
            return _privacy_error(exc)
        return _detail(request, req)


class AdminPrivacyIdentityView(_PrivacyWrite):
    required = {'decision': str, 'method': str, 'authority': str, 'reference': str}
    optional = {'business_id': int, 'phone_e164': str, 'owner_user_id': int}

    def perform(self, request, request_id, body):
        return pr.record_identity_review(actor=request.user, req_id=request_id, **body)


class AdminPrivacyDryRunView(_PrivacyWrite):
    def perform(self, request, request_id, body):
        return pr.run_dry_run(actor=request.user, req_id=request_id)


class AdminPrivacyApproveView(_PrivacyWrite):
    required = {'fingerprint': str}

    def perform(self, request, request_id, body):
        return pr.approve(actor=request.user, req_id=request_id, fingerprint=body['fingerprint'])


class AdminPrivacyExecuteView(_PrivacyWrite):
    required = {'fingerprint': str}

    def perform(self, request, request_id, body):
        return pr.execute(actor=request.user, req_id=request_id, fingerprint=body['fingerprint'])


class AdminPrivacyResolveMetaView(_PrivacyWrite):
    required = {'scope_review': str, 'platform_data': str, 'reference': str}

    def perform(self, request, request_id, body):
        return pr.resolve_meta_scope(actor=request.user, req_id=request_id, **body)


class AdminPrivacyCloseView(_PrivacyWrite):
    required = {'outcome': str, 'reason': str}

    def perform(self, request, request_id, body):
        return pr.close(actor=request.user, req_id=request_id, outcome=body['outcome'], reason=body['reason'])
