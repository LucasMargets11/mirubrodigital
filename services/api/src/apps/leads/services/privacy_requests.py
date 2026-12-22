"""PROD-14 PR 4.2 — solicitudes de privacidad y eliminación coordinada.

Flujo (ver docs/PROD14_PR4_2_PRIVACIDAD_RETENCION_ELIMINACION.md):

  recepción → revisión de identidad y autoridad → (alcance fijado por tipo)
  → simulación (dry-run) → aprobación ligada a la huella → ejecución
  controlada (bandera) → verificación → completada | ejecución parcial
  (reintento seguro) | rechazada | cerrada sin datos

Reglas que este módulo garantiza:
- Un solo comercio por solicitud, fijado en la revisión de identidad y nunca
  cambiado: toda consulta y todo borrado filtran por ese comercio. No existe
  búsqueda entre comercios.
- La identidad no se infiere de nombres ni de un teléfono declarado: se
  registra un MÉTODO de verificación permitido para el tipo, una base de
  autoridad y una referencia de evidencia (sin datos personales). Sin eso la
  solicitud queda en revisión.
- La simulación no modifica nada y no devuelve contenido: categorías,
  cantidades, dependencias e impedimentos.
- La ejecución exige la bandera `WHATSAPP_PRIVACY_DELETION_EXECUTION_ENABLED`
  y la huella aprobada: si los datos cambiaron desde la simulación vuelve a
  revisión (`data_changed`).
- Antes de borrar se escribe la marca (`PrivacyErasureTombstone`) que impide
  que un evento tardío del agente recree lo eliminado.
- «Completada» solo después de VERIFICAR en ambos sistemas (todo en cero); un
  error deja `partially_completed` con el detalle por sistema y se reintenta
  de forma idempotente (`execution_key`).
- Módulos ajenos a la Recepcionista IA (turnos, clientes, ventas, facturación,
  inventario, notificaciones) no se tocan: se informan como dependencias.
- Meta, el proveedor de IA, los respaldos y los logs NO se borran desde acá:
  la simulación los lista como «no cubiertos».
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import re
import uuid

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from apps.accounts.platform_audit import record_platform_action
from apps.business.models import Business
from apps.leads import privacy_client as pc
from apps.leads.crypto import decrypt_agent_secret, encrypt_agent_secret
from apps.leads.models import (
    E164_REGEX, AgentChannel, AppointmentProposal, ConversationControl, Lead, LeadActivity, LeadAgentMessage,
    LeadNote, LeadStaffMessage, MetaDataDeletionRequest, PrivacyErasureTombstone, PrivacyRequest, ReceptionistConfig,
    TakeoverCommand, WhatsAppDisconnection,
)

Kind = PrivacyRequest.Kind
Status = PrivacyRequest.Status

AUDIT_PREFIX = 'WHATSAPP_PRIVACY_'
DRY_RUN_MAX_AGE = dt.timedelta(hours=24)
REFERENCE_RE = re.compile(r'^[A-Za-z0-9._:#/-]{1,64}$')
_E164 = re.compile(E164_REGEX)

# Métodos de verificación y bases de autoridad permitidos por tipo. Ninguno
# es «coincide el nombre» ni «el teléfono que declaró».
IDENTITY_METHODS = {
    Kind.CONTACT_DATA_DELETION: {
        # El comercio confirmó que el pedido llegó desde el MISMO número de
        # WhatsApp de la conversación (control del número).
        'contact_same_whatsapp_number': ('data_subject',),
        # El equipo revisó un documento de identidad fuera del sistema.
        'contact_identity_document_reviewed': ('data_subject',),
        'legal_representative_document_reviewed': ('legal_representative',),
        # El dueño del comercio (membresía activa verificada) lo pide sobre un
        # contacto de SU comercio.
        'business_owner_verified': ('business_controller',),
    },
    Kind.RECEPTIONIST_DATA_DELETION: {
        'business_owner_verified': ('business_controller',),
    },
    Kind.META_DATA_DELETION: {
        # La firma de Meta prueba que la pidió un usuario de Facebook de la
        # app: NO que sea un contacto ni un comercio.
        'meta_signed_request': ('meta_user',),
    },
}
OWNER_METHODS = {'business_owner_verified'}

# Lo que esta herramienta NO puede eliminar (sin mecanismo comprobado).
# YC-1: `ycloud` = YCloud como proveedor de WhatsApp en coexistencia. Recibe y
# conserva en su plataforma los mensajes del número (aunque no exista un webhook
# hacia nosotros). Ningún procedimiento de Mi Rubro borra datos en YCloud, y
# desconectar o revocar la conexión tampoco los elimina allá.
NOT_COVERED = ('meta_whatsapp', 'ycloud', 'ai_provider', 'database_backups', 'operational_logs')

MIRUBRO_CATEGORIES = (
    'leads', 'agent_messages', 'staff_messages', 'notes', 'activities', 'appointment_proposals',
    'conversation_controls', 'takeover_commands',
)


class PrivacyError(Exception):
    def __init__(self, code: str, status: int = 409):
        super().__init__(code)
        self.code = code
        self.status = status


# ── Utilidades ───────────────────────────────────────────────────────────────

def execution_enabled() -> bool:
    return bool(getattr(settings, 'WHATSAPP_PRIVACY_DELETION_EXECUTION_ENABLED', False))


def subject_digest(business_id: int, phone_e164: str) -> str:
    """HMAC del contacto POR COMERCIO: el mismo número en otro comercio da otro
    valor (no sirve para cruzar comercios)."""
    return hmac.new(
        settings.SECRET_KEY.encode(), f'privacy-contact:{int(business_id)}:{phone_e164}'.encode(), hashlib.sha256,
    ).hexdigest()


def _audit(action: str, actor, req: PrivacyRequest, **details) -> None:
    business = req.business if req.business_id else None
    record_platform_action(
        action=f'{AUDIT_PREFIX}{action}', actor=actor, business=business, platform_scope=business is None,
        entity_type='privacy_request', entity_id=str(req.pk),
        details={'source': 'platform_admin', 'kind': req.kind, 'status': req.status, **details},
    )


def _lock(req_id) -> PrivacyRequest:
    req = PrivacyRequest.objects.select_for_update().filter(pk=req_id).first()
    if req is None:
        raise PrivacyError('not_found', 404)
    return req


def _phone(req: PrivacyRequest) -> str | None:
    if not req.subject_phone_encrypted:
        return None
    return decrypt_agent_secret(req.subject_phone_encrypted)


def _scope(req: PrivacyRequest) -> str:
    return 'contact' if req.kind == Kind.CONTACT_DATA_DELETION else 'business'


# ── Recepción ────────────────────────────────────────────────────────────────

def create_request(*, actor, kind: str, received_via: str, requester_type: str,
                   meta_request_code: str | None = None, parent_id=None) -> PrivacyRequest:
    """Registra una solicitud. No identifica comercio ni contacto (eso es la
    revisión). Una Meta B se crea solo desde una `MetaDataDeletionRequest`."""
    if kind not in Kind.values:
        raise PrivacyError('invalid_kind', 400)
    if received_via not in PrivacyRequest.ReceivedVia.values or requester_type not in PrivacyRequest.RequesterType.values:
        raise PrivacyError('invalid_field', 400)
    meta_request = parent = None
    if kind == Kind.META_DATA_DELETION:
        meta_request = MetaDataDeletionRequest.objects.filter(confirmation_code=(meta_request_code or '').upper()).first()
        if meta_request is None:
            raise PrivacyError('meta_request_not_found', 404)
        if hasattr(meta_request, 'privacy_request'):
            raise PrivacyError('duplicate_open_request')
        received_via, requester_type = PrivacyRequest.ReceivedVia.META_CALLBACK, PrivacyRequest.RequesterType.META_USER
    elif meta_request_code:
        raise PrivacyError('invalid_field', 400)
    if parent_id is not None:
        parent = PrivacyRequest.objects.filter(pk=parent_id).first()
        if parent is None or parent.kind != Kind.META_DATA_DELETION or kind != Kind.CONTACT_DATA_DELETION:
            raise PrivacyError('invalid_parent', 400)
        if parent.status in PrivacyRequest.FINAL:
            raise PrivacyError('parent_closed')
    with transaction.atomic():
        req = PrivacyRequest.objects.create(
            kind=kind, received_via=received_via, requester_type=requester_type, meta_request=meta_request,
            parent=parent, created_by=actor, status=Status.REVIEW_PENDING,
        )
        _audit('REQUEST_CREATED', actor, req, received_via=received_via, requester_type=requester_type,
               parent=str(parent.pk) if parent else None)
    return req


# ── Identidad, autoridad y alcance ───────────────────────────────────────────

def record_identity_review(*, actor, req_id, decision: str, method: str, authority: str, reference: str,
                           business_id: int | None = None, phone_e164: str | None = None,
                           owner_user_id: int | None = None) -> PrivacyRequest:
    """Registra la revisión. `decision='insufficient'` deja la solicitud en
    revisión (nunca se avanza por coincidencias parciales). `verified` exige:
    método y autoridad permitidos para el tipo, referencia de evidencia sin
    datos personales, el comercio (C y D) y el contacto en E.164 (C). Para
    `business_owner_verified` se comprueba en la base que `owner_user_id` es
    dueño activo de ESE comercio. El comercio y el contacto no se cambian
    después de una verificación."""
    if decision not in ('verified', 'insufficient'):
        raise PrivacyError('invalid_field', 400)
    if not isinstance(reference, str) or not REFERENCE_RE.fullmatch(reference.strip()):
        raise PrivacyError('invalid_reference', 400)
    with transaction.atomic():
        req = _lock(req_id)
        if req.status not in (Status.RECEIVED, Status.REVIEW_PENDING):
            raise PrivacyError('identity_already_reviewed')
        allowed = IDENTITY_METHODS.get(req.kind, {})
        if method not in allowed or authority not in allowed[method]:
            raise PrivacyError('method_not_allowed', 400)
        evidence = {'reference': reference.strip(), 'checked_at': timezone.now().isoformat()}
        req.identity_method, req.authority_basis = method, authority
        req.identity_reviewed_by, req.identity_reviewed_at = actor, timezone.now()
        if decision == 'insufficient':
            req.identity_status = PrivacyRequest.IdentityStatus.INSUFFICIENT
            req.identity_evidence = evidence
            req.status = Status.REVIEW_PENDING
            req.save()
            _audit('IDENTITY_REVIEWED', actor, req, outcome='insufficient', method=method)
            return req
        if req.kind != Kind.META_DATA_DELETION:
            business = Business.objects.filter(pk=business_id).first() if business_id else None
            if business is None:
                raise PrivacyError('business_required', 400)
            if method in OWNER_METHODS:
                from apps.accounts.models import Membership

                if not owner_user_id or not Membership.objects.filter(
                    business=business, user_id=owner_user_id, role='owner', status='active',
                ).exists():
                    raise PrivacyError('owner_not_verified', 400)
                evidence['owner_membership_verified'] = True
            req.business, req.business_ref = business, business.pk
            if req.kind == Kind.CONTACT_DATA_DELETION:
                phone = (phone_e164 or '').strip()
                if not _E164.fullmatch(phone):
                    raise PrivacyError('invalid_phone', 400)
                digest = subject_digest(business.pk, phone)
                if PrivacyRequest.objects.filter(
                    kind=Kind.CONTACT_DATA_DELETION, business_ref=business.pk, subject_digest=digest,
                    status__in=PrivacyRequest.OPEN,
                ).exclude(pk=req.pk).exists():
                    raise PrivacyError('duplicate_open_request')
                req.subject_digest, req.subject_last4 = digest, phone[-4:]
                req.subject_phone_encrypted = encrypt_agent_secret(phone)
            elif PrivacyRequest.objects.filter(
                kind=Kind.RECEPTIONIST_DATA_DELETION, business_ref=business.pk, status__in=PrivacyRequest.OPEN,
            ).exclude(pk=req.pk).exists():
                raise PrivacyError('duplicate_open_request')
        elif business_id or phone_e164:
            # B no tiene comercio ni contacto propios: se completan con hijas C.
            raise PrivacyError('meta_request_has_no_scope', 400)
        req.identity_status = PrivacyRequest.IdentityStatus.VERIFIED
        req.identity_evidence = evidence
        req.status = Status.IDENTITY_VERIFIED
        req.save()
        _audit('IDENTITY_REVIEWED', actor, req, outcome='verified', method=method, authority=authority)
    return req


# ── Inventario en Mi Rubro (sin contenido) ──────────────────────────────────

def _scope_leads(req: PrivacyRequest, cutoff):
    qs = Lead.objects.filter(business_id=req.business_ref)
    if req.kind == Kind.CONTACT_DATA_DELETION:
        # Coincidencia exacta del número en la réplica, SOLO en este comercio.
        phone = _phone(req)
        qs = qs.filter(agent_state__phone_e164=phone)
    if cutoff is not None:
        qs = qs.filter(created_at__lte=cutoff)
    return qs


def mirubro_inventory(req: PrivacyRequest, cutoff=None) -> dict:
    leads = _scope_leads(req, cutoff)
    lead_ids = list(leads.values_list('pk', flat=True))
    conv_ids = sorted(set(leads.exclude(agent_state__isnull=True).values_list(
        'agent_state__external_conversation_id', flat=True)))
    controls = ConversationControl.objects.filter(business_id=req.business_ref)
    if req.kind == Kind.CONTACT_DATA_DELETION:
        controls = controls.filter(external_conversation_id__in=conv_ids)
    ids = {
        'leads': lead_ids,
        'agent_messages': list(LeadAgentMessage.objects.filter(lead_id__in=lead_ids).values_list('pk', flat=True)),
        'staff_messages': list(LeadStaffMessage.objects.filter(lead_id__in=lead_ids).values_list('pk', flat=True)),
        'notes': list(LeadNote.objects.filter(lead_id__in=lead_ids).values_list('pk', flat=True)),
        'activities': list(LeadActivity.objects.filter(lead_id__in=lead_ids).values_list('pk', flat=True)),
        'appointment_proposals': list(
            AppointmentProposal.objects.filter(lead_id__in=lead_ids).values_list('pk', flat=True)),
        'conversation_controls': list(controls.values_list('pk', flat=True)),
        'takeover_commands': list(
            TakeoverCommand.objects.filter(conversation_control__in=controls).values_list('pk', flat=True)),
    }
    counts = {key: len(value) for key, value in ids.items()}
    impediments, dependencies = [], []
    delivering = LeadStaffMessage.objects.filter(lead_id__in=lead_ids, status='delivering').count()
    if delivering:
        impediments.append({'code': 'staff_messages_delivering', 'count': delivering})
    commands = TakeoverCommand.objects.filter(
        conversation_control__in=controls, status__in=('pending', 'delivering')).count()
    if commands:
        impediments.append({'code': 'takeover_commands_pending', 'count': commands})
    pending_staff = LeadStaffMessage.objects.filter(lead_id__in=lead_ids, status='pending').count()
    if pending_staff:
        dependencies.append({'category': 'pending_staff_messages', 'count': pending_staff, 'action': 'cancelled'})
    if req.kind == Kind.RECEPTIONIST_DATA_DELETION:
        active = AgentChannel.objects.filter(business_id=req.business_ref, is_active=True).count()
        if active:
            impediments.append({'code': 'channel_still_active', 'count': active})
        if ReceptionistConfig.objects.filter(business_id=req.business_ref, automatic_attention_enabled=True).exists():
            impediments.append({'code': 'automatic_attention_enabled', 'count': 1})
        open_disconnections = WhatsAppDisconnection.objects.filter(business_id=req.business_ref).exclude(
            status=WhatsAppDisconnection.Status.COMPLETED).count()
        if open_disconnections:
            impediments.append({'code': 'disconnection_in_progress', 'count': open_disconnections})
    # Copias en módulos ajenos: se informan y se conservan (decisión pendiente).
    appointments = Lead.objects.filter(pk__in=lead_ids, appointment__isnull=False).count() + \
        AppointmentProposal.objects.filter(lead_id__in=lead_ids, appointment__isnull=False).count()
    if appointments:
        dependencies.append({'category': 'appointments_with_contact_copy', 'module': 'appointments',
                             'count': appointments, 'action': 'preserved'})
    customers = Lead.objects.filter(pk__in=lead_ids, customer__isnull=False).count()
    if customers:
        dependencies.append({'category': 'linked_customers', 'module': 'customers', 'count': customers,
                             'action': 'preserved'})
    dependencies.append({'category': 'ai_execution_telemetry', 'module': 'leads', 'action': 'preserved',
                         'reason': 'no_personal_data'})
    dependencies.append({'category': 'audit_log', 'module': 'accounts', 'action': 'preserved',
                         'reason': 'evidence'})
    return {'ids': ids, 'counts': counts, 'impediments': impediments, 'dependencies': dependencies,
            'material': _mirubro_material(ids)}


def _mirubro_material(ids: dict) -> dict:
    """Identidad del alcance local: ids de cada registro y las relaciones que
    cambian lo que se borra (turno y cliente vinculados al lead, réplica del
    agente, turno de la propuesta, conversación del control). Sin contenido.
    Dos conjuntos con las mismas cantidades dan materiales distintos."""
    def rows(qs, *fields):
        return sorted([['' if v is None else str(v) for v in row] for row in qs.values_list(*fields)])

    return {
        'leads': rows(Lead.objects.filter(pk__in=ids['leads']), 'pk', 'appointment_id', 'customer_id',
                      'agent_state__external_lead_id', 'agent_state__external_conversation_id'),
        'appointment_proposals': rows(AppointmentProposal.objects.filter(pk__in=ids['appointment_proposals']),
                                      'pk', 'lead_id', 'appointment_id'),
        'conversation_controls': rows(ConversationControl.objects.filter(pk__in=ids['conversation_controls']),
                                      'pk', 'external_conversation_id'),
        **{key: sorted(str(v) for v in ids[key]) for key in (
            'agent_messages', 'staff_messages', 'notes', 'activities', 'takeover_commands')},
    }


def _fingerprint(req: PrivacyRequest, cutoff_iso: str, material: dict, agent_digest: str | None) -> str:
    """Huella que liga la aprobación a: solicitud, tipo, comercio, contacto,
    corte, identidad de cada registro local con sus relaciones y la huella de
    identidad del agente. Cualquier cambio exige simular y aprobar de nuevo."""
    blob = {
        'request': str(req.pk), 'kind': req.kind, 'scope': _scope(req), 'business': req.business_ref,
        'subject': req.subject_digest, 'cutoff_at': cutoff_iso, 'mirubro': material, 'agent': agent_digest,
    }
    return hashlib.sha256(json.dumps(blob, sort_keys=True).encode()).hexdigest()


def _same_material(material: dict, snapshot: dict) -> bool:
    return json.loads(json.dumps(material)) == (snapshot or {}).get('mirubro')


def _agent_command(req: PrivacyRequest, mode: str, cutoff) -> pc.PrivacyCommand:
    return pc.PrivacyCommand(
        business_id=req.business_ref, scope=_scope(req), mode=mode, cutoff_at=cutoff,
        execution_key=req.execution_key or uuid.uuid4(), phone_e164=_phone(req) if _scope(req) == 'contact' else None,
        expected_scope_digest=(req.scope_snapshot or {}).get('agent_scope_digest') if mode == 'execute' else None,
    )


def _agent_scan(req: PrivacyRequest, cutoff, session=None) -> dict:
    response = pc.call(_agent_command(req, 'dry_run', cutoff), session=session)
    if response.kind == pc.KIND_OK:
        return {'status': 'scanned', 'categories': response.counts, 'newer_than_cutoff': response.newer_than_cutoff,
                'scope_digest': response.scope_digest}
    status = 'not_checked' if response.kind == pc.KIND_DISABLED else 'error'
    return {'status': status, 'code': response.error_code}


def tombstone_lock(business_id: int, *, shared: bool) -> None:
    """Serializa la marca anti-recreación con el receiver (PostgreSQL): cada
    `lead.sync` toma el candado COMPARTIDO del comercio y vuelve a leer las
    marcas dentro de su transacción; escribir una marca toma el EXCLUSIVO.
    Un evento en vuelo termina antes de que la marca exista (y su efecto
    queda dentro del alcance, que la ejecución vuelve a comparar), y uno
    posterior ve la marca. Debe llamarse dentro de `transaction.atomic()`."""
    if connection.vendor != 'postgresql':
        return
    fn = 'pg_advisory_xact_lock_shared' if shared else 'pg_advisory_xact_lock'
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT {fn}(hashtextextended(%s, 0))', [f'privacy-tombstone:{int(business_id)}'])


# ── Simulación ───────────────────────────────────────────────────────────────

def run_dry_run(*, actor, req_id, session=None) -> PrivacyRequest:
    """No modifica datos. Corte = ahora: la ejecución no podrá tocar nada
    posterior y cualquier cambio dentro del alcance invalida la aprobación.
    Desde una ejecución parcial solo se repite cuando el alcance cambió (la
    aprobación anterior ya fue anulada): lo ya ejecutado queda en el
    historial y la nueva aprobación lleva otra `execution_key`."""
    with transaction.atomic():
        req = _lock(req_id)
        if req.kind == Kind.META_DATA_DELETION:
            raise PrivacyError('meta_request_has_no_scope')
        resumable_partial = req.status == Status.PARTIALLY_COMPLETED and not req.approved_fingerprint
        if req.status not in (Status.IDENTITY_VERIFIED, Status.DRY_RUN_READY) and not resumable_partial:
            raise PrivacyError('invalid_state')
        cutoff = timezone.now()
        local = mirubro_inventory(req, cutoff)
        agent = _agent_scan(req, cutoff, session=session)
        impediments = list(local['impediments'])
        if agent['status'] != 'scanned':
            impediments.append({'code': f'agent_{agent["status"]}', 'detail': agent.get('code')})
        agent_counts = agent.get('categories')
        total = sum(local['counts'].values()) + (sum(agent_counts.values()) if agent_counts else 0)
        req.dry_run = {
            'scope': _scope(req), 'cutoff_at': cutoff.isoformat(),
            'mirubro': {'categories': local['counts']},
            'agent': {k: v for k, v in agent.items() if k != 'scope_digest'},
            'dependencies': local['dependencies'], 'impediments': impediments,
            'not_covered': list(NOT_COVERED), 'total_records': total,
            'agent_total_known': agent_counts is not None,
        }
        req.scope_snapshot = {
            'cutoff_at': cutoff.isoformat(), 'mirubro': json.loads(json.dumps(local['material'])),
            'agent_scope_digest': agent.get('scope_digest'),
        }
        req.dry_run_fingerprint = _fingerprint(req, cutoff.isoformat(), local['material'], agent.get('scope_digest'))
        req.dry_run_at, req.dry_run_by = cutoff, actor
        req.approved_fingerprint, req.approved_by, req.approved_at = '', None, None
        if req.execution:
            history = list((req.execution or {}).get('history') or [])
            history.append({k: v for k, v in req.execution.items() if k != 'history'})
            req.execution = {'history': history}
        req.execution_key = None
        req.status = Status.DRY_RUN_READY
        req.last_error_code = ''
        req.save()
        _audit('DRY_RUN', actor, req, total_records=total, impediments=len(impediments),
               agent=agent['status'], local_effect='none')
    return req


# ── Aprobación ───────────────────────────────────────────────────────────────

def approve(*, actor, req_id, fingerprint: str) -> PrivacyRequest:
    with transaction.atomic():
        req = _lock(req_id)
        if req.status != Status.DRY_RUN_READY:
            raise PrivacyError('invalid_state')
        if not fingerprint or fingerprint != req.dry_run_fingerprint:
            raise PrivacyError('fingerprint_mismatch')
        if req.dry_run_at is None or req.dry_run_at < timezone.now() - DRY_RUN_MAX_AGE:
            raise PrivacyError('dry_run_expired')
        if req.dry_run.get('impediments'):
            raise PrivacyError('impediments_present')
        if not req.dry_run.get('total_records'):
            raise PrivacyError('nothing_to_delete')
        req.approved_fingerprint, req.approved_by, req.approved_at = fingerprint, actor, timezone.now()
        # Una clave por aprobación: el agente la liga a este alcance y corte;
        # los reintentos de ESTA aprobación la reutilizan (idempotencia).
        req.execution_key = uuid.uuid4()
        req.status = Status.APPROVED
        req.save()
        _audit('APPROVED', actor, req, local_effect='none')
    return req


# ── Ejecución coordinada ─────────────────────────────────────────────────────

EXECUTION_LEASE = dt.timedelta(minutes=10)


def _step_done(execution: dict, step: str) -> bool:
    return ((execution or {}).get(step) or {}).get('status') == 'done'


def _scope_changed(req: PrivacyRequest, actor, code: str = 'data_changed') -> PrivacyRequest:
    """El alcance aprobado ya no es el actual: se anula la aprobación y se
    exige una simulación nueva. Sin nada ejecutado vuelve a «identidad
    verificada»; con una parte ejecutada queda parcial (sin aprobación)."""
    executed = _step_done(req.execution, 'agent') or _step_done(req.execution, 'mirubro')
    req.status = Status.PARTIALLY_COMPLETED if executed else Status.IDENTITY_VERIFIED
    req.approved_fingerprint, req.approved_by, req.approved_at = '', None, None
    req.execution_lease_until = None
    req.last_error_code = code
    req.save()
    _audit('EXECUTION_BLOCKED', actor, req, code=code, local_effect='none', new_dry_run_required=True)
    return req


def _delete_mirubro(req_id, cutoff, attempt: int) -> dict:
    """Borrado local acotado al alcance y al corte, en UNA transacción que
    también registra el resultado (una interrupción no lo pierde). Bloquea los
    leads y sus mensajes salientes antes de comparar: un envío que empezó
    después de aprobar es un impedimento, y cualquier registro nuevo dentro
    del alcance (aunque las cantidades no cambien) anula la aprobación."""
    with transaction.atomic():
        req = _lock(req_id)
        if req.execution_attempts != attempt or req.status != Status.EXECUTING:
            raise PrivacyError('execution_superseded')
        leads = _scope_leads(req, cutoff).select_for_update(of=('self',))
        lead_ids = list(leads.values_list('pk', flat=True))
        list(LeadStaffMessage.objects.select_for_update().filter(lead_id__in=lead_ids).values_list('pk', flat=True))
        if LeadStaffMessage.objects.filter(lead_id__in=lead_ids, status='delivering').exists():
            raise PrivacyError('staff_messages_delivering')
        local = mirubro_inventory(req, cutoff)
        if not _same_material(local['material'], req.scope_snapshot):
            raise PrivacyError('data_changed')
        counts = local['counts']
        # Propuestas antes que los leads (protegen su mensaje de confirmación).
        AppointmentProposal.objects.filter(lead_id__in=lead_ids).delete()
        Lead.objects.filter(pk__in=lead_ids).delete()
        remaining_conv = set(Lead.objects.filter(business_id=req.business_ref).exclude(
            agent_state__isnull=True).values_list('agent_state__external_conversation_id', flat=True))
        ConversationControl.objects.filter(pk__in=local['ids']['conversation_controls']).exclude(
            external_conversation_id__in=remaining_conv).delete()
        execution = dict(req.execution or {})
        execution['mirubro'] = {'status': 'done', 'counts': counts, 'at': timezone.now().isoformat()}
        req.execution = execution
        req.save(update_fields=['execution', 'updated_at'])
    return counts


def _write_tombstone(req: PrivacyRequest, cutoff) -> None:
    """Dentro de la transacción de inicio de la ejecución, con el candado
    exclusivo del comercio. Una simulación nueva (corte posterior) amplía la
    marca existente: nunca la reduce."""
    tombstone_lock(req.business_ref, shared=False)
    external = {str(v) for v in _scope_leads(req, cutoff).exclude(agent_state__isnull=True).values_list(
        'agent_state__external_lead_id', flat=True)}
    tomb = PrivacyErasureTombstone.objects.select_for_update().filter(privacy_request=req).first()
    if tomb is None:
        PrivacyErasureTombstone.objects.create(
            business_id=req.business_ref, privacy_request=req, scope=_scope(req), subject_digest=req.subject_digest,
            cutoff_at=cutoff, erased_external_lead_ids=sorted(external),
        )
        return
    tomb.cutoff_at = max(tomb.cutoff_at, cutoff)
    tomb.erased_external_lead_ids = sorted(external | set(tomb.erased_external_lead_ids or []))
    tomb.save(update_fields=['cutoff_at', 'erased_external_lead_ids'])


def _verify(req: PrivacyRequest, cutoff, session=None) -> dict:
    local = mirubro_inventory(req, cutoff)['counts']
    agent = _agent_scan(req, cutoff, session=session)
    agent_zero = agent['status'] == 'scanned' and not any(agent['categories'].values())
    agent.pop('scope_digest', None)
    return {
        'mirubro': {'remaining': local, 'clean': not any(local.values())},
        'agent': {**agent, 'clean': agent_zero},
        'checked_at': timezone.now().isoformat(),
    }


def result_summary(req: PrivacyRequest) -> dict:
    """Qué significa «completada»: SOLO el alcance técnico de la Recepcionista
    IA verificado en Mi Rubro y el agente. Lo demás se enumera aparte."""
    preserved = [d for d in (req.dry_run or {}).get('dependencies', [])
                 if d.get('action') == 'preserved' and d.get('module') in ('appointments', 'customers')]
    return {
        'scope': 'receptionist_ai_only',
        'verified_deleted': ['mirubro_receptionist_data', 'agent_data'],
        'preserved_in_other_modules': preserved,
        'outside_direct_control': ['meta_whatsapp', 'ycloud', 'ai_provider'],
        'backups_pending_expiry': ['database_backups'],
        'additional_review': ['operational_logs', 'audit_log_evidence'],
        'all_personal_data_deleted': False,
    }


def execute(*, actor, req_id, fingerprint: str, session=None) -> PrivacyRequest:
    """Ejecuta (o reintenta) la eliminación aprobada. Orden:
    1. marca anti-recreación; 2. agente (idempotente por `execution_key`,
    ligada al alcance aprobado, que el agente vuelve a comparar con sus
    registros bloqueados); 3. Mi Rubro (una transacción que compara, borra y
    registra); 4. verificación en ambos. «Completada» solo si las dos partes
    terminaron y la verificación da cero en ambos.

    Concurrencia: una ejecución a la vez por solicitud (estado + arrendamiento)
    y por comercio (C contra D). Un intento interrumpido se retoma al vencer
    el arrendamiento; el resultado de un intento reemplazado no se escribe."""
    if not execution_enabled():
        raise PrivacyError('execution_disabled', 403)
    now = timezone.now()
    with transaction.atomic():
        req = _lock(req_id)
        if req.status == Status.EXECUTING and req.execution_lease_until and req.execution_lease_until > now:
            raise PrivacyError('execution_in_progress')
        if req.status not in (Status.APPROVED, Status.PARTIALLY_COMPLETED, Status.EXECUTING):
            raise PrivacyError('invalid_state')
        if not req.approved_fingerprint or fingerprint != req.approved_fingerprint:
            raise PrivacyError('fingerprint_mismatch')
        Business.objects.select_for_update().filter(pk=req.business_ref).first()
        if PrivacyRequest.objects.filter(
            business_ref=req.business_ref, status=Status.EXECUTING, execution_lease_until__gt=now,
        ).exclude(pk=req.pk).exists():
            raise PrivacyError('another_execution_in_progress')
        cutoff = dt.datetime.fromisoformat(req.dry_run['cutoff_at'])
        if not _step_done(req.execution, 'mirubro'):
            # Chequeo temprano (el definitivo va bloqueado en `_delete_mirubro`).
            if not _same_material(mirubro_inventory(req, cutoff)['material'], req.scope_snapshot):
                return _scope_changed(req, actor)
        req.status = Status.EXECUTING
        req.execution_attempts += 1
        req.executed_by = actor
        req.execution_started_at = req.execution_started_at or now
        req.execution_lease_until = now + EXECUTION_LEASE
        req.last_error_code = ''
        req.save()
        _write_tombstone(req, cutoff)
        _audit('EXECUTION_STARTED', actor, req, attempts=req.execution_attempts)
    attempt = req.execution_attempts

    changed = False
    agent_step = None
    if not _step_done(req.execution, 'agent'):
        response = pc.call(_agent_command(req, 'execute', cutoff), session=session)
        if response.kind == pc.KIND_OK:
            agent_step = {'status': 'done', 'result': response.result, 'counts': response.counts,
                          'at': timezone.now().isoformat()}
        else:
            changed = response.error_code == 'data_changed'
            agent_step = {'status': 'failed', 'code': response.error_code,
                          'retryable': response.kind == pc.KIND_RETRYABLE, 'at': timezone.now().isoformat()}
    mirubro_failure = None
    if not changed and not _step_done(req.execution, 'mirubro'):
        try:
            _delete_mirubro(req_id, cutoff, attempt)
        except PrivacyError as exc:
            if exc.code == 'execution_superseded':
                current = PrivacyRequest.objects.get(pk=req_id)
                _audit('EXECUTION_SUPERSEDED', actor, current, attempts=attempt, local_effect='none')
                return current
            changed = exc.code == 'data_changed'
            mirubro_failure = {'status': 'failed', 'code': exc.code, 'retryable': True,
                               'at': timezone.now().isoformat()}

    verification = None if changed else _verify(req, cutoff, session=session)
    with transaction.atomic():
        req = _lock(req_id)
        if req.execution_attempts != attempt or req.status != Status.EXECUTING:
            _audit('EXECUTION_SUPERSEDED', actor, req, attempts=attempt, local_effect='none')
            return req
        execution = dict(req.execution or {})
        if agent_step is not None:
            execution['agent'] = agent_step
        if mirubro_failure is not None:
            execution['mirubro'] = mirubro_failure
        req.execution = execution
        req.execution_lease_until = None
        if changed:
            req.save()
            return _scope_changed(req, actor)
        req.verification = verification
        both_done = _step_done(execution, 'agent') and _step_done(execution, 'mirubro')
        if both_done and verification['mirubro']['clean'] and verification['agent']['clean']:
            now = timezone.now()
            req.status, req.verified_at, req.completed_at = Status.COMPLETED, now, now
            req.verification = {**verification, 'result': result_summary(req)}
            req.subject_phone_encrypted = ''  # ya no hace falta: se descarta
            req.last_error_code = ''
        else:
            req.status = Status.PARTIALLY_COMPLETED
            failed = [s for s in ('agent', 'mirubro') if not _step_done(execution, s)]
            req.last_error_code = (execution.get(failed[0]) or {}).get('code', 'verification_failed') if failed \
                else 'verification_failed'
        req.save()
        _audit('EXECUTION_RESULT', actor, req, outcome=req.status, code=req.last_error_code or None,
               attempts=req.execution_attempts, scope='receptionist_ai_only',
               local_effect='deleted' if _step_done(execution, 'mirubro') else 'none')
    return req


# ── Cierre y solicitudes de Meta ─────────────────────────────────────────────

CLOSE_OUTCOMES = (Status.REJECTED, Status.CLOSED_NO_DATA)
CLOSE_REASONS = (
    'identity_not_verified', 'authority_not_verified', 'scope_not_determinable', 'requester_withdrew',
    'no_data_found', 'duplicate',
)


def close(*, actor, req_id, outcome: str, reason: str) -> PrivacyRequest:
    """Rechazo (identidad o autoridad no acreditadas) o cierre sin datos (la
    simulación dio cero). Nunca completa una eliminación. Una B solo se
    rechaza (p. ej. duplicada): su resolución es `resolve_meta_scope`. Si una
    ejecución anterior dejó una marca sin haber borrado nada, se retira: no
    debe bloquear conversaciones de una eliminación que no ocurrirá."""
    if outcome not in CLOSE_OUTCOMES or reason not in CLOSE_REASONS:
        raise PrivacyError('invalid_field', 400)
    with transaction.atomic():
        req = _lock(req_id)
        if req.status in PrivacyRequest.FINAL or req.status in (Status.EXECUTING, Status.PARTIALLY_COMPLETED):
            raise PrivacyError('invalid_state')
        if req.kind == Kind.META_DATA_DELETION:
            if outcome != Status.REJECTED:
                raise PrivacyError('meta_use_resolve', 400)
            if req.children.exclude(status__in=PrivacyRequest.FINAL).exists():
                raise PrivacyError('children_open')
        elif outcome == Status.CLOSED_NO_DATA and (
            req.status != Status.DRY_RUN_READY or req.dry_run.get('total_records')
            or not req.dry_run.get('agent_total_known')
        ):
            raise PrivacyError('no_data_not_verified')
        executed = _step_done(req.execution, 'agent') or _step_done(req.execution, 'mirubro')
        if not executed and req.business_ref:
            tombstone_lock(req.business_ref, shared=False)
            PrivacyErasureTombstone.objects.filter(privacy_request=req).delete()
        req.status, req.closed_reason = outcome, reason
        req.subject_phone_encrypted = ''
        req.execution_lease_until = None
        req.save()
        _audit('CLOSED', actor, req, outcome=outcome, reason=reason, local_effect='none')
    return req


META_PLATFORM_DATA = ('no_platform_records', 'platform_records_reviewed')


def meta_children_summary(req: PrivacyRequest) -> dict:
    children = list(req.children.all())
    by_status: dict[str, int] = {}
    for child in children:
        by_status[child.status] = by_status.get(child.status, 0) + 1
    return {
        'total': len(children), 'by_status': by_status,
        'open': sum(1 for c in children if c.status not in PrivacyRequest.FINAL),
        'partial_errors': sum(1 for c in children if c.status == Status.PARTIALLY_COMPLETED or (
            c.status not in PrivacyRequest.FINAL and c.last_error_code)),
    }


def resolve_meta_scope(*, actor, req_id, scope_review: str, platform_data: str, reference: str) -> PrivacyRequest:
    """Resuelve una B por decisión explícita, nunca porque una hija terminó.
    Exige: alcance completo revisado (`scope_review='children_complete'`: no
    quedan contactos por asociar, sin presuponer que el usuario de Facebook
    es un contacto de WhatsApp), todas las hijas cerradas y sin errores
    parciales, y la revisión de datos de plataforma (autorizaciones de la app)
    registrada. NO declara cumplimiento ante Meta ni cambia el estado público
    de la solicitud de Meta: eso espera la validación del procedimiento."""
    if scope_review != 'children_complete' or platform_data not in META_PLATFORM_DATA:
        raise PrivacyError('invalid_field', 400)
    if not isinstance(reference, str) or not REFERENCE_RE.fullmatch(reference.strip()):
        raise PrivacyError('invalid_reference', 400)
    with transaction.atomic():
        req = _lock(req_id)
        if req.kind != Kind.META_DATA_DELETION:
            raise PrivacyError('invalid_kind', 400)
        if req.status in PrivacyRequest.FINAL:
            raise PrivacyError('invalid_state')
        list(req.children.select_for_update().values_list('pk', flat=True))
        summary = meta_children_summary(req)
        if summary['open']:
            raise PrivacyError('children_open')
        if summary['partial_errors']:
            raise PrivacyError('children_partial')
        now = timezone.now()
        req.status = Status.SCOPE_RESOLVED
        req.verification = {
            'children': summary, 'scope_review': scope_review, 'platform_data': platform_data,
            'reference': reference.strip(), 'checked_at': now.isoformat(),
            'meta_compliance': 'not_declared_pending_procedure_validation', 'meta_public_status_changed': False,
            'children_result_scope': 'receptionist_ai_only',
        }
        req.save()
        _audit('META_SCOPE_RESOLVED', actor, req, children_total=summary['total'], platform_data=platform_data,
               meta_public_status_changed=False, local_effect='record_only')
    return req
