"use client";

/**
 * PROD-14 PR 4.2 — Platform Admin › WhatsApp › Eliminación de datos:
 * procedimiento de solicitudes de privacidad.
 *
 * Lectura para superadmin y operations; toda operación es solo superadmin,
 * con confirmación explícita y auditada en el backend. Nunca se muestra el
 * teléfono (solo «•••• 1234»), contenido de conversaciones, tokens ni
 * credenciales. La ejecución destructiva depende de una bandera del servidor
 * apagada por defecto: con la bandera apagada el botón queda deshabilitado.
 */
import { useEffect, useState } from 'react';

import { DataTable, type DataTableColumn } from '@/components/admin/data-table';
import { DetailDrawer } from '@/components/admin/detail-drawer';
import { FilterBar } from '@/components/admin/filter-bar';
import { Pagination } from '@/components/admin/pagination';
import { StatusBadge } from '@/components/admin/status-badge';
import { whatsAppFailure, INPUT_CLASS, LABEL_CLASS } from '@/components/admin/whatsapp-admin-shared';
import { Button } from '@/components/ui/button';
import { Modal } from '@/components/ui/modal';
import { formatDateTime } from '@/lib/admin/display';
import {
  approvePrivacyRequest,
  closePrivacyRequest,
  createPrivacyRequest,
  executePrivacyRequest,
  getPrivacyRequest,
  resolveMetaPrivacyRequest,
  reviewPrivacyIdentity,
  runPrivacyDryRun,
  type PrivacyDetail,
  type PrivacyKind,
  type PrivacyPage,
  type PrivacyResult,
  type PrivacyRow,
  type PrivacyStep,
} from '@/lib/admin/whatsapp';

const GREEN = 'bg-emerald-100 text-emerald-700';
const AMBER = 'bg-amber-100 text-amber-700';
const RED = 'bg-red-100 text-red-700';
const SLATE = 'bg-slate-100 text-slate-600';
const BLUE = 'bg-blue-100 text-blue-700';
/** El tema del panel no define `bg-primary`: colores explícitos. */
const PRIMARY = 'bg-brand-600 text-white hover:bg-brand-700';
const DANGER = 'bg-red-600 text-white hover:bg-red-700';

export const PRIVACY_KIND: Record<string, string> = {
  meta_data_deletion: 'Aviso de Meta (Facebook)',
  contact_data_deletion: 'Datos de un contacto',
  receptionist_data_deletion: 'Datos de la Recepcionista IA del comercio',
};

export const PRIVACY_STATUS: Record<string, [string, string]> = {
  received: ['Recibida', BLUE],
  review_pending: ['Revisión pendiente', AMBER],
  identity_verified: ['Identidad verificada', BLUE],
  dry_run_ready: ['Simulación lista', BLUE],
  approved: ['Aprobada', BLUE],
  executing: ['En ejecución', AMBER],
  partially_completed: ['Parcial: requiere intervención', RED],
  completed: ['Eliminación verificada (Recepcionista IA)', GREEN],
  rejected: ['Rechazada', SLATE],
  closed_no_data: ['Cerrada sin datos', SLATE],
  scope_resolved: ['Alcance resuelto · sin declarar cumplimiento ante Meta', SLATE],
};

const REQUESTER: Record<string, string> = {
  contact: 'Titular del contacto',
  business_owner: 'Dueño del comercio',
  business_staff: 'Personal del comercio',
  meta_user: 'Usuario de Facebook (no se asume contacto ni dueño)',
  unknown: 'Sin determinar',
};

const RECEIVED_VIA: Record<string, string> = {
  meta_callback: 'Callback de Meta',
  email: 'Email',
  whatsapp: 'WhatsApp',
  support_ticket: 'Ticket de soporte',
  other: 'Otro',
};

/** Método de verificación → bases de autoridad admitidas (espejo del backend). */
const IDENTITY_METHODS: Record<PrivacyKind, Record<string, { label: string; authorities: string[] }>> = {
  contact_data_deletion: {
    contact_same_whatsapp_number: { label: 'El pedido llegó desde el mismo número de WhatsApp', authorities: ['data_subject'] },
    contact_identity_document_reviewed: { label: 'Documento de identidad revisado fuera del sistema', authorities: ['data_subject'] },
    legal_representative_document_reviewed: { label: 'Documentación de representante legal revisada', authorities: ['legal_representative'] },
    business_owner_verified: { label: 'Dueño activo del comercio (membresía verificada)', authorities: ['business_controller'] },
  },
  receptionist_data_deletion: {
    business_owner_verified: { label: 'Dueño activo del comercio (membresía verificada)', authorities: ['business_controller'] },
  },
  meta_data_deletion: {
    meta_signed_request: { label: 'Pedido firmado recibido por el callback de Meta', authorities: ['meta_user'] },
  },
};

const AUTHORITY: Record<string, string> = {
  data_subject: 'Titular de los datos',
  legal_representative: 'Representante legal',
  business_controller: 'Responsable del comercio',
  meta_user: 'Usuario de Facebook',
};

const CATEGORY: Record<string, string> = {
  leads: 'Leads',
  agent_messages: 'Mensajes del bot',
  staff_messages: 'Mensajes del equipo',
  notes: 'Notas internas',
  activities: 'Actividad del lead',
  appointment_proposals: 'Propuestas de turno',
  conversation_controls: 'Control de conversación',
  takeover_commands: 'Comandos de toma de control',
  conversations: 'Conversaciones',
  messages: 'Mensajes',
  lead_handoff_reasons: 'Motivos de derivación',
  lead_notifications: 'Avisos de derivación',
  proposal_confirmations: 'Confirmaciones de propuesta',
  integration_outbox: 'Envíos pendientes a Mi Rubro',
  human_message_deliveries: 'Entregas de mensajes del equipo',
};

const ISSUE: Record<string, string> = {
  staff_messages_delivering: 'Hay mensajes del equipo en envío: esperar a que terminen.',
  takeover_commands_pending: 'Hay comandos de toma de control pendientes.',
  channel_still_active: 'El canal de WhatsApp sigue activo: desconectarlo primero.',
  automatic_attention_enabled: 'La atención automática está encendida: apagarla primero.',
  disconnection_in_progress: 'Hay una desconexión en curso.',
  agent_not_checked: 'El sistema del bot no se consultó (integración apagada o sin configurar): el alcance no está completo.',
  agent_error: 'El sistema del bot respondió con error: el alcance no está completo.',
};

const DEPENDENCY: Record<string, string> = {
  pending_staff_messages: 'Mensajes del equipo pendientes: se cancelan.',
  appointments_with_contact_copy: 'Turnos con copia de nombre y teléfono: se conservan (módulo Turnos).',
  linked_customers: 'Clientes vinculados: se conservan (módulo Clientes).',
  ai_execution_telemetry: 'Telemetría de IA: se conserva (sin teléfono ni contenido).',
  audit_log: 'Auditoría: se conserva (sin datos personales).',
};

const NOT_COVERED: Record<string, string> = {
  meta_whatsapp: 'Meta / WhatsApp: copia de los mensajes en Meta.',
  ycloud: 'YCloud: copia de los mensajes del número en YCloud (desconectar no la elimina).',
  ai_provider: 'Proveedor de IA: lo enviado al modelo.',
  database_backups: 'Copias de seguridad de la base.',
  operational_logs: 'Registros operativos (logs).',
};

const CLOSE_REASONS: Record<string, string> = {
  identity_not_verified: 'Identidad no verificable',
  authority_not_verified: 'Autoridad no verificable',
  scope_not_determinable: 'Alcance no determinable',
  requester_withdrew: 'El solicitante desistió',
  no_data_found: 'Sin datos (simulación completa en cero)',
  duplicate: 'Duplicada',
};

const ERRORS: Record<string, string> = {
  not_found: 'La solicitud ya no existe.',
  invalid_kind: 'Tipo de solicitud inválido.',
  invalid_parent: 'La solicitud principal debe ser de Meta y la asociada, de un contacto.',
  parent_closed: 'La solicitud principal ya está cerrada.',
  meta_request_not_found: 'No existe un aviso de Meta con ese código.',
  duplicate_open_request: 'Ya hay una solicitud abierta para ese alcance.',
  identity_already_reviewed: 'La identidad ya fue verificada: el alcance no se cambia.',
  method_not_allowed: 'Método de verificación o base de autoridad no admitidos para este tipo.',
  invalid_reference: 'Referencia inválida: 1 a 64 caracteres (letras, números y . _ : # / -), sin datos personales.',
  business_required: 'Indicá el comercio.',
  owner_not_verified: 'El usuario indicado no es dueño activo de ese comercio.',
  invalid_phone: 'Teléfono inválido: usá formato E.164 (+54911…).',
  meta_request_has_no_scope: 'Un aviso de Meta no tiene comercio ni contacto propios: registrá solicitudes de contacto asociadas.',
  invalid_state: 'Operación no permitida en el estado actual: recargá la solicitud.',
  fingerprint_mismatch: 'La simulación cambió: revisala de nuevo antes de continuar.',
  dry_run_expired: 'La simulación tiene más de 24 h: repetila.',
  impediments_present: 'La simulación tiene impedimentos: resolvelos y repetila.',
  nothing_to_delete: 'La simulación no encontró datos: cerrá como «sin datos».',
  execution_disabled: 'La ejecución destructiva está deshabilitada en este entorno.',
  no_data_not_verified: 'Solo se cierra sin datos con una simulación completa (ambos sistemas) en cero.',
  children_open: 'Hay solicitudes de contacto asociadas abiertas.',
  children_partial: 'Hay solicitudes de contacto asociadas con errores parciales.',
  meta_use_resolve: 'Un aviso de Meta se resuelve con «Resolver alcance», no se cierra sin datos.',
  execution_in_progress: 'Hay un intento de ejecución en curso para esta solicitud.',
  another_execution_in_progress: 'Hay otra eliminación en curso en el mismo comercio: reintentá después.',
  confirmation_required: 'Falta la confirmación explícita.',
};

function privacyError(err: unknown): string {
  const code = (err as { payload?: { code?: string } } | null)?.payload?.code;
  if (code && ERRORS[code]) return ERRORS[code];
  return whatsAppFailure(err, { forbidden: 'Solo un superadmin puede operar solicitudes de privacidad.' }).text;
}

function when(iso: string | null | undefined) {
  return iso ? formatDateTime(iso) : '—';
}

function statusBadge(code: string) {
  const [label, color] = PRIVACY_STATUS[code] ?? [code, SLATE];
  return <StatusBadge label={label} colorClass={color} />;
}

function scopeText(r: PrivacyRow) {
  if (r.kind === 'meta_data_deletion') return r.meta_request_code ? `Aviso ${r.meta_request_code}` : 'Aviso de Meta';
  if (r.kind === 'receptionist_data_deletion') return 'Todo el comercio (Recepcionista IA)';
  return r.subject_masked ? `Contacto ${r.subject_masked}` : 'Contacto sin identificar';
}

// ── Panel ────────────────────────────────────────────────────────────────────

export function PrivacyRequestsPanel({ data, params, go, canOperate, onDone }: {
  data: PrivacyPage | null;
  params: Record<string, string>;
  go: (overrides: Record<string, string>) => void;
  canOperate: boolean;
  onDone: (text: string) => void;
}) {
  const [openId, setOpenId] = useState<string | null>(null);
  const [creating, setCreating] = useState<{ parent?: PrivacyDetail } | null>(null);

  const columns: DataTableColumn<PrivacyRow>[] = [
    {
      key: 'kind', header: 'Tipo',
      render: (r) => (
        <div className="text-sm">
          <p>{PRIVACY_KIND[r.kind] ?? r.kind}</p>
          <p className="text-xs text-slate-500">{scopeText(r)}</p>
        </div>
      ),
    },
    {
      key: 'status', header: 'Estado',
      render: (r) => (
        <div className="space-y-1">
          {statusBadge(r.status)}
          {r.needs_intervention && <p className="text-xs font-medium text-red-700">Requiere intervención</p>}
          {r.last_error_code && <p className="font-mono text-xs text-red-700">{r.last_error_code}</p>}
        </div>
      ),
    },
    {
      key: 'business', header: 'Comercio',
      render: (r) => r.business
        ? <span className="text-sm">{r.business.name} <span className="text-xs text-slate-500">· ID {r.business.id}</span></span>
        : <span className="text-xs text-slate-400">Sin atribuir</span>,
    },
    {
      key: 'identity', header: 'Identidad',
      render: (r) => (
        <span className="text-sm">
          {r.identity.status === 'verified' ? 'Verificada' : r.identity.status === 'insufficient' ? 'Insuficiente' : 'Sin verificar'}
        </span>
      ),
    },
    { key: 'updated', header: 'Actualizada', render: (r) => <span className="whitespace-nowrap text-sm">{when(r.updated_at)}</span> },
    {
      key: 'open', header: '',
      render: (r) => <Button size="sm" variant="outline" onClick={() => setOpenId(r.id)}>Ver detalle</Button>,
    },
  ];

  const executionEnabled = data?.execution_enabled ?? false;
  const remoteEnabled = data?.remote_enabled ?? false;

  return (
    <section className="space-y-4" aria-labelledby="privacy-title">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 id="privacy-title" className="text-base font-semibold text-slate-900">Solicitudes de privacidad</h2>
          <p className="text-sm text-slate-500">
            Recepción → revisión de identidad y autoridad → simulación → aprobación → ejecución → verificación.
          </p>
        </div>
        {canOperate && <Button size="sm" className={PRIMARY} onClick={() => setCreating({})}>Registrar solicitud</Button>}
      </div>

      <div className={`rounded-lg border px-4 py-3 text-sm ${executionEnabled ? 'border-amber-300 bg-amber-50 text-amber-900' : 'border-blue-200 bg-blue-50 text-blue-800'}`}>
        {executionEnabled
          ? 'Ejecución destructiva HABILITADA en este entorno: cada ejecución exige una aprobación vigente y confirmación explícita.'
          : 'Ejecución destructiva deshabilitada en este entorno: se pueden registrar, revisar y simular solicitudes, pero no se borra nada.'}
        {' '}
        {remoteEnabled
          ? 'La consulta al sistema del bot está habilitada.'
          : 'La consulta al sistema del bot está apagada: las simulaciones quedan incompletas y no se pueden aprobar.'}
      </div>

      <FilterBar filters={[
        {
          key: 'pstate', label: 'Estado', value: params.pstate ?? '', onChange: (v) => go({ pstate: v, ppage: '' }),
          options: [
            { label: 'Requieren intervención', value: 'intervention' },
            { label: 'Cerradas', value: 'final' },
            { label: 'Todas', value: 'all' },
          ],
        },
        {
          key: 'pkind', label: 'Tipo', value: params.pkind ?? '', onChange: (v) => go({ pkind: v, ppage: '' }),
          options: Object.entries(PRIVACY_KIND).map(([value, label]) => ({ value, label })),
        },
      ]} className="[&>select]:min-w-0 [&>select]:max-w-full" />

      <DataTable
        columns={columns}
        data={(data?.results ?? []) as (PrivacyRow & Record<string, unknown>)[]}
        keyExtractor={(r) => r.id}
        error={data === null ? 'No se pudieron cargar las solicitudes de privacidad.' : null}
        emptyTitle="Sin solicitudes"
        emptyDescription="No hay solicitudes de privacidad con los filtros seleccionados (por defecto: abiertas)."
      />
      {data && (
        <div className="flex flex-wrap items-center justify-between gap-3">
          <p className="text-sm text-slate-500">{data.total} solicitud(es)</p>
          <Pagination page={data.page} totalPages={data.total_pages} onPageChange={(p) => go({ ppage: String(p) })} />
        </div>
      )}

      {openId && (
        <PrivacyDrawer
          id={openId}
          canOperate={canOperate}
          onClose={() => setOpenId(null)}
          onAddChild={(parent) => setCreating({ parent })}
          onChanged={onDone}
        />
      )}
      {creating && (
        <CreateModal
          parent={creating.parent}
          onClose={() => setCreating(null)}
          onCreated={(detail) => {
            setCreating(null);
            setOpenId(detail.id);
            onDone('Solicitud registrada. Siguiente paso: revisar identidad y autoridad.');
          }}
        />
      )}
    </section>
  );
}

// ── Detalle ──────────────────────────────────────────────────────────────────

type Action = 'identity' | 'dry_run' | 'approve' | 'execute' | 'close' | 'resolve_meta';

function PrivacyDrawer({ id, canOperate, onClose, onAddChild, onChanged }: {
  id: string;
  canOperate: boolean;
  onClose: () => void;
  onAddChild: (parent: PrivacyDetail) => void;
  onChanged: (text: string) => void;
}) {
  const [detail, setDetail] = useState<PrivacyDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [action, setAction] = useState<Action | null>(null);

  useEffect(() => {
    let alive = true;
    getPrivacyRequest(id)
      .then((r) => { if (alive) setDetail(r.request); })
      .catch((err) => { if (alive) setError(privacyError(err)); });
    return () => { alive = false; };
  }, [id]);

  const ops = detail?.operations;
  return (
    <DetailDrawer open onClose={onClose} title="Solicitud de privacidad" width="lg"
      description={detail ? `${PRIVACY_KIND[detail.kind] ?? detail.kind} · ${scopeText(detail)}` : undefined}>
      {error && <p className="rounded-md bg-rose-50 px-3 py-2 text-sm text-rose-700">{error}</p>}
      {!detail && !error && <p className="text-sm text-slate-500">Cargando…</p>}
      {detail && (
        <div className="space-y-5 text-sm">
          <Block title="Estado">
            <div className="flex flex-wrap items-center gap-2">
              {statusBadge(detail.status)}
              {detail.needs_intervention && <span className="text-xs font-medium text-red-700">Requiere intervención</span>}
            </div>
            {detail.last_error_code && (
              <p className="mt-1 text-xs text-red-700">Último error: <span className="font-mono">{detail.last_error_code}</span></p>
            )}
            {detail.closed_reason && <p className="mt-1 text-xs text-slate-600">Motivo de cierre: {CLOSE_REASONS[detail.closed_reason] ?? detail.closed_reason}</p>}
            <dl className="mt-2 grid grid-cols-2 gap-x-4 gap-y-1 text-xs text-slate-600">
              <dt>Solicitante</dt><dd>{REQUESTER[detail.requester_type] ?? detail.requester_type}</dd>
              <dt>Recibida por</dt><dd>{RECEIVED_VIA[detail.received_via] ?? detail.received_via}</dd>
              <dt>Comercio</dt><dd>{detail.business ? `${detail.business.name} · ID ${detail.business.id}` : 'Sin atribuir'}</dd>
              <dt>Registrada</dt><dd>{when(detail.created_at)}</dd>
              {detail.completed_at && (<><dt>Completada</dt><dd>{when(detail.completed_at)}</dd></>)}
            </dl>
          </Block>

          <Block title="Identidad y autoridad">
            {detail.identity.status === 'unverified' && <p className="text-slate-600">Sin revisar. Sin verificación no se simula ni se borra.</p>}
            {detail.identity.status !== 'unverified' && (
              <dl className="grid grid-cols-2 gap-x-4 gap-y-1 text-xs text-slate-600">
                <dt>Resultado</dt><dd>{detail.identity.status === 'verified' ? 'Verificada' : 'Insuficiente (queda pendiente)'}</dd>
                <dt>Método</dt><dd>{detail.identity.method ? (IDENTITY_METHODS[detail.kind]?.[detail.identity.method]?.label ?? detail.identity.method) : '—'}</dd>
                <dt>Autoridad</dt><dd>{detail.identity.authority ? (AUTHORITY[detail.identity.authority] ?? detail.identity.authority) : '—'}</dd>
                <dt>Evidencia</dt><dd className="font-mono">{detail.identity_evidence_reference ?? '—'}</dd>
                {detail.owner_membership_verified && (<><dt>Membresía</dt><dd>Dueño activo verificado en la base</dd></>)}
                <dt>Revisó</dt><dd>{detail.identity.reviewed_by ?? '—'} · {when(detail.identity.reviewed_at)}</dd>
              </dl>
            )}
          </Block>

          {detail.kind === 'meta_data_deletion' && (
            <Block title="Solicitudes de contacto asociadas">
              <p className="text-xs text-slate-600">
                Un aviso de Meta identifica a un usuario de Facebook, no a un contacto ni a un comercio. Solo se borra a través
                de solicitudes de contacto asociadas, cada una con su propia verificación. Que una asociada termine no resuelve
                el aviso: se resuelve aparte, con el alcance revisado, y eso no declara el cumplimiento ante Meta.
              </p>
              {detail.children_summary && detail.children_summary.total > 0 && (
                <p className="mt-1 text-xs text-slate-600">
                  {detail.children_summary.total} asociada(s) · {detail.children_summary.open} abierta(s) · {detail.children_summary.partial_errors} con error parcial
                </p>
              )}
              {detail.children.length === 0 && <p className="mt-1 text-slate-500">Ninguna.</p>}
              <ul className="mt-1 space-y-1">
                {detail.children.map((c) => (
                  <li key={c.id} className="flex items-center gap-2 text-xs">
                    {statusBadge(c.status)}
                    <span>{c.business ? `${c.business.name} · ID ${c.business.id}` : 'Sin comercio'}</span>
                  </li>
                ))}
              </ul>
            </Block>
          )}

          {detail.dry_run && <DryRunBlock detail={detail} />}

          {(detail.approved_at || detail.execution) && (
            <Block title="Aprobación y ejecución">
              <dl className="grid grid-cols-2 gap-x-4 gap-y-1 text-xs text-slate-600">
                <dt>Aprobó</dt><dd>{detail.approved_by ?? '—'} · {when(detail.approved_at)}</dd>
                <dt>Intentos</dt><dd>{detail.execution_attempts}</dd>
                <dt>Último inicio</dt><dd>{detail.executed_by ?? '—'} · {when(detail.execution_started_at)}</dd>
              </dl>
              {detail.execution && (
                <ul className="mt-2 space-y-1 text-xs">
                  <StepLine label="Sistema del bot" step={detail.execution.agent} />
                  <StepLine label="Mi Rubro" step={detail.execution.mirubro} />
                </ul>
              )}
            </Block>
          )}

          {detail.verification && (
            <Block title={detail.kind === 'meta_data_deletion' ? 'Resolución del aviso' : 'Verificación posterior'}>
              {detail.kind === 'meta_data_deletion' ? (
                <ul className="space-y-1 text-xs text-slate-600">
                  <li>Asociadas: {Object.entries(detail.verification.children?.by_status ?? {}).map(([k, n]) => `${PRIVACY_STATUS[k]?.[0] ?? k}: ${n}`).join(' · ') || 'ninguna'}</li>
                  <li>Datos de plataforma (autorizaciones de la app): {detail.verification.platform_data === 'platform_records_reviewed' ? 'revisados' : 'sin registros'}</li>
                  <li>Referencia: <span className="font-mono">{detail.verification.reference ?? '—'}</span></li>
                  <li className="font-medium text-amber-800">
                    No se declara el cumplimiento ante Meta ni se cambia el estado que ve la persona: falta validar el procedimiento.
                  </li>
                </ul>
              ) : (
                <ul className="space-y-1 text-xs">
                  <li>Mi Rubro: {detail.verification.mirubro?.clean ? 'sin datos restantes' : `quedan datos (${countsText(detail.verification.mirubro?.remaining)})`}</li>
                  <li>Sistema del bot: {detail.verification.agent?.clean ? 'sin datos restantes' : detail.verification.agent?.status === 'scanned' ? `quedan datos (${countsText(detail.verification.agent?.categories)})` : 'no verificado'}</li>
                  <li className="text-slate-500">Verificado: {when(detail.verification.checked_at)}</li>
                </ul>
              )}
              {detail.status === 'completed' && detail.verification.result && <ResultBlock result={detail.verification.result} />}
              {detail.status !== 'completed' && detail.kind !== 'meta_data_deletion' && (
                <p className="mt-1 text-xs font-medium text-red-700">No se declara completada hasta que ambos sistemas verifiquen cero.</p>
              )}
            </Block>
          )}

          {canOperate && ops && (
            <Block title="Operaciones">
              <div className="flex flex-wrap gap-2">
                {ops.identity && <Button size="sm" className={PRIMARY} onClick={() => setAction('identity')}>Revisar identidad</Button>}
                {ops.dry_run && <Button size="sm" className={PRIMARY} onClick={() => setAction('dry_run')}>{detail.dry_run ? 'Repetir simulación' : 'Simular'}</Button>}
                {ops.approve && <Button size="sm" className={PRIMARY} onClick={() => setAction('approve')}>Aprobar alcance</Button>}
                {ops.execute && (
                  <Button size="sm" variant="destructive" className={DANGER} disabled={!detail.execution_enabled} onClick={() => setAction('execute')}>
                    {detail.status === 'partially_completed' ? 'Reintentar ejecución' : 'Ejecutar eliminación'}
                  </Button>
                )}
                {ops.add_contact_request && <Button size="sm" variant="outline" onClick={() => onAddChild(detail)}>Asociar solicitud de contacto</Button>}
                {ops.resolve_meta && <Button size="sm" className={PRIMARY} onClick={() => setAction('resolve_meta')}>Resolver alcance</Button>}
                {ops.close && <Button size="sm" variant="outline" onClick={() => setAction('close')}>{detail.kind === 'meta_data_deletion' ? 'Rechazar' : 'Cerrar o rechazar'}</Button>}
              </div>
              {ops.execute && !detail.execution_enabled && (
                <p className="mt-2 text-xs text-slate-500">
                  Ejecución deshabilitada en este entorno (bandera del servidor apagada). La aprobación queda registrada.
                </p>
              )}
              {!Object.values(ops).some(Boolean) && <p className="text-xs text-slate-500">Sin operaciones disponibles en este estado.</p>}
            </Block>
          )}
          {!canOperate && (
            <p className="text-xs text-slate-500">Solo lectura: las operaciones son exclusivas de superadmin.</p>
          )}
        </div>
      )}
      {detail && action && (
        <ActionModal
          action={action}
          detail={detail}
          onClose={() => setAction(null)}
          onDone={(next, text) => {
            setAction(null);
            setDetail(next);
            onChanged(text);
          }}
        />
      )}
    </DetailDrawer>
  );
}

const RESULT_ITEM: Record<string, string> = {
  mirubro_receptionist_data: 'Datos de la Recepcionista IA en Mi Rubro',
  agent_data: 'Datos del sistema del bot',
  meta_whatsapp: 'Meta / WhatsApp',
  ycloud: 'YCloud',
  ai_provider: 'Proveedor de IA',
  database_backups: 'Copias de seguridad (se eliminan al vencer)',
  operational_logs: 'Registros operativos',
  audit_log_evidence: 'Auditoría (evidencia, sin datos personales)',
};

/** Qué significa «verificada»: solo el alcance técnico de la Recepcionista IA. */
function ResultBlock({ result }: { result: PrivacyResult }) {
  const list = (items: string[]) => items.map((i) => RESULT_ITEM[i] ?? i).join(' · ');
  return (
    <div className="mt-2 space-y-1 rounded-md border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-700">
      <p><span className="font-medium text-emerald-700">Eliminación verificada:</span> {list(result.verified_deleted)}.</p>
      <p>
        <span className="font-medium">Conservado en otros módulos:</span>{' '}
        {result.preserved_in_other_modules.length
          ? result.preserved_in_other_modules.map((d) => DEPENDENCY[d.category] ?? d.category).join(' ')
          : 'nada vinculado.'}
      </p>
      <p><span className="font-medium">Fuera del control directo de Mi Rubro:</span> {list(result.outside_direct_control)}.</p>
      <p><span className="font-medium">Pendiente de expiración:</span> {list(result.backups_pending_expiry)}.</p>
      <p><span className="font-medium">Sujeto a revisión adicional:</span> {list(result.additional_review)}.</p>
      <p className="font-medium text-amber-800">No equivale a «todos los datos personales eliminados».</p>
    </div>
  );
}

function countsText(counts: Record<string, number> | undefined) {
  const parts = Object.entries(counts ?? {}).filter(([, n]) => n > 0).map(([k, n]) => `${CATEGORY[k] ?? k}: ${n}`);
  return parts.length ? parts.join(', ') : 'sin detalle';
}

function StepLine({ label, step }: { label: string; step: PrivacyStep | undefined }) {
  if (!step) return <li>{label}: <span className="text-slate-500">sin ejecutar</span></li>;
  return (
    <li>
      {label}:{' '}
      {step.status === 'done'
        ? <span className="text-emerald-700">eliminado{step.counts ? ` (${countsText(step.counts)})` : ''}</span>
        : <span className="text-red-700">falló <span className="font-mono">{step.code}</span>{step.retryable ? ' · reintentable' : ''}</span>}
      {step.at && <span className="text-slate-500"> · {when(step.at)}</span>}
    </li>
  );
}

function Block({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section>
      <h3 className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-500">{title}</h3>
      {children}
    </section>
  );
}

function DryRunBlock({ detail }: { detail: PrivacyDetail }) {
  const run = detail.dry_run!;
  const local = Object.entries(run.mirubro.categories);
  const agent = Object.entries(run.agent.categories ?? {});
  return (
    <Block title="Simulación (no modifica datos)">
      <p className="text-xs text-slate-600">
        {when(detail.dry_run_at)} · {detail.dry_run_by ?? '—'} · corte {when(run.cutoff_at)} · {run.total_records} registro(s)
        {!run.agent_total_known && ' (sin contar el sistema del bot)'}
      </p>
      <div className="mt-2 grid gap-3 sm:grid-cols-2">
        <CountTable title="Mi Rubro" rows={local} />
        {run.agent.status === 'scanned'
          ? <CountTable title="Sistema del bot" rows={agent} />
          : <p className="text-xs text-amber-700">Sistema del bot: {run.agent.status === 'not_checked' ? 'no consultado' : 'error'}{run.agent.code ? ` (${run.agent.code})` : ''}.</p>}
      </div>
      {run.agent.newer_than_cutoff ? (
        <p className="mt-1 text-xs text-slate-600">{run.agent.newer_than_cutoff} registro(s) del bot posteriores al corte: no se tocan.</p>
      ) : null}
      {run.impediments.length > 0 && (
        <div className="mt-2">
          <p className="text-xs font-medium text-red-700">Impedimentos (bloquean la aprobación)</p>
          <ul className="list-disc pl-5 text-xs text-red-700">
            {run.impediments.map((i) => <li key={i.code}>{ISSUE[i.code] ?? i.code}{i.count ? ` (${i.count})` : ''}</li>)}
          </ul>
        </div>
      )}
      {run.dependencies.length > 0 && (
        <div className="mt-2">
          <p className="text-xs font-medium text-slate-600">Dependencias</p>
          <ul className="list-disc pl-5 text-xs text-slate-600">
            {run.dependencies.map((d) => <li key={d.category}>{DEPENDENCY[d.category] ?? d.category}{d.count !== undefined ? ` (${d.count})` : ''}</li>)}
          </ul>
        </div>
      )}
      <div className="mt-2">
        <p className="text-xs font-medium text-slate-600">Fuera de alcance (no se promete borrado)</p>
        <ul className="list-disc pl-5 text-xs text-slate-500">
          {run.not_covered.map((n) => <li key={n}>{NOT_COVERED[n] ?? n}</li>)}
        </ul>
      </div>
      {detail.dry_run_fingerprint && (
        <p className="mt-2 text-xs text-slate-400">Huella <span className="font-mono">{detail.dry_run_fingerprint.slice(0, 12)}…</span></p>
      )}
    </Block>
  );
}

function CountTable({ title, rows }: { title: string; rows: [string, number][] }) {
  return (
    <div>
      <p className="text-xs font-medium text-slate-700">{title}</p>
      <table className="mt-1 w-full text-xs">
        <tbody>
          {rows.map(([key, n]) => (
            <tr key={key} className="border-b border-slate-100">
              <td className="py-0.5 text-slate-600">{CATEGORY[key] ?? key}</td>
              <td className="py-0.5 text-right font-mono">{n}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

// ── Operaciones ──────────────────────────────────────────────────────────────

const ACTION_COPY: Record<Action, { title: string; effects: string[]; submit: string }> = {
  identity: {
    title: 'Revisión de identidad y autoridad',
    effects: [
      'Registra quién pide, con qué autoridad y la referencia de la evidencia revisada fuera del sistema.',
      'No se infiere identidad por nombre, teléfono declarado ni coincidencias parciales: ante la duda, «insuficiente».',
      'El comercio y el contacto no se cambian después de verificar. El teléfono no se vuelve a mostrar.',
    ],
    submit: 'Registrar revisión',
  },
  dry_run: {
    title: 'Simular la eliminación',
    effects: [
      'Cuenta registros por categoría en Mi Rubro y en el sistema del bot, con dependencias e impedimentos.',
      'No modifica datos ni muestra contenido. Fija el corte: nada posterior queda alcanzado.',
      'Invalida cualquier aprobación anterior.',
    ],
    submit: 'Simular',
  },
  approve: {
    title: 'Aprobar el alcance simulado',
    effects: [
      'Liga la aprobación a la huella de esta simulación: si los datos cambian, la ejecución se frena y pide nueva revisión.',
      'La aprobación vence con la simulación (24 h).',
    ],
    submit: 'Aprobar',
  },
  execute: {
    title: 'Ejecutar la eliminación',
    effects: [
      'Borra de forma definitiva los registros aprobados en el sistema del bot y en Mi Rubro, en ese orden.',
      'Deja una marca para que eventos tardíos no recreen lo borrado.',
      'Solo queda «completada» si la verificación posterior da cero en ambos sistemas; si no, queda parcial y reintentable.',
      'No borra datos en Meta, en el proveedor de IA ni en copias de seguridad.',
    ],
    submit: 'Ejecutar eliminación definitiva',
  },
  resolve_meta: {
    title: 'Resolver el alcance del aviso de Meta',
    effects: [
      'Requiere todas las solicitudes asociadas cerradas y sin errores parciales.',
      'Registra que se revisó el alcance completo sin presuponer que el usuario de Facebook es un contacto de WhatsApp.',
      'Registra la revisión de datos de plataforma (autorizaciones de la app).',
      'NO declara el cumplimiento ante Meta ni cambia el estado público del aviso.',
    ],
    submit: 'Resolver alcance',
  },
  close: {
    title: 'Cerrar o rechazar',
    effects: [
      '«Rechazada»: no se borra nada (identidad o autoridad no verificables, desistimiento, duplicada).',
      '«Sin datos»: solo con una simulación completa de ambos sistemas en cero.',
    ],
    submit: 'Cerrar solicitud',
  },
};

const E164 = /^\+[1-9]\d{7,14}$/;

function ActionModal({ action, detail, onClose, onDone }: {
  action: Action;
  detail: PrivacyDetail;
  onClose: () => void;
  onDone: (next: PrivacyDetail, text: string) => void;
}) {
  const copy = ACTION_COPY[action];
  const methods = IDENTITY_METHODS[detail.kind] ?? {};
  const firstMethod = Object.keys(methods)[0] ?? '';
  const [decision, setDecision] = useState<'verified' | 'insufficient'>('verified');
  const [method, setMethod] = useState(firstMethod);
  const [authority, setAuthority] = useState(methods[firstMethod]?.authorities[0] ?? '');
  const [reference, setReference] = useState('');
  const [businessId, setBusinessId] = useState(detail.business ? String(detail.business.id) : '');
  const [phone, setPhone] = useState('');
  const [ownerId, setOwnerId] = useState('');
  const [outcome, setOutcome] = useState<'rejected' | 'closed_no_data'>('rejected');
  const [platformData, setPlatformData] = useState<'no_platform_records' | 'platform_records_reviewed'>('no_platform_records');
  const [scopeReviewed, setScopeReviewed] = useState(false);
  const isMeta = detail.kind === 'meta_data_deletion';
  const [reason, setReason] = useState('identity_not_verified');
  const [typed, setTyped] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  const needsScope = decision === 'verified' && detail.kind !== 'meta_data_deletion';
  const needsPhone = needsScope && detail.kind === 'contact_data_deletion' && !detail.subject_masked;
  const needsOwner = decision === 'verified' && method === 'business_owner_verified';

  const submit = async () => {
    if (pending) return;
    if (!confirmed) return setError('Confirmá que entendés el efecto de la operación.');
    if (action === 'execute' && typed.trim() !== 'ELIMINAR') return setError('Escribí ELIMINAR para confirmar.');
    if (action === 'resolve_meta') {
      if (!scopeReviewed) return setError('Confirmá que se revisó el alcance completo.');
      if (!reference.trim()) return setError('Indicá la referencia de la revisión (sin datos personales).');
    }
    if (action === 'identity') {
      if (!reference.trim()) return setError('Indicá la referencia de la evidencia (sin datos personales).');
      if (needsScope && !/^\d+$/.test(businessId)) return setError('Indicá el ID numérico del comercio.');
      if (needsPhone && !E164.test(phone.trim())) return setError('Teléfono en formato E.164 (+54911…).');
      if (needsOwner && !/^\d+$/.test(ownerId)) return setError('Indicá el ID del usuario dueño.');
    }
    setPending(true);
    setError(null);
    try {
      let result: { request: PrivacyDetail };
      let text: string;
      if (action === 'identity') {
        result = await reviewPrivacyIdentity(detail.id, {
          decision, method, authority, reference: reference.trim(),
          ...(needsScope ? { business_id: Number(businessId) } : {}),
          ...(needsPhone ? { phone_e164: phone.trim() } : {}),
          ...(needsOwner ? { owner_user_id: Number(ownerId) } : {}),
        });
        text = decision === 'verified' ? 'Identidad verificada. Siguiente paso: simular.' : 'Revisión registrada: queda pendiente.';
      } else if (action === 'dry_run') {
        result = await runPrivacyDryRun(detail.id);
        text = 'Simulación lista. Revisá categorías, dependencias e impedimentos.';
      } else if (action === 'approve') {
        result = await approvePrivacyRequest(detail.id, detail.dry_run_fingerprint ?? '');
        text = 'Alcance aprobado.';
      } else if (action === 'execute') {
        result = await executePrivacyRequest(detail.id, detail.approved_fingerprint ?? '');
        const s = result.request.status;
        text = s === 'completed' ? 'Eliminación verificada en Mi Rubro y en el sistema del bot (alcance Recepcionista IA).'
          : s === 'partially_completed' ? 'Eliminación PARCIAL: revisá el error y reintentá.'
            : 'La ejecución se frenó: los datos cambiaron o un sistema no respondió. Revisá el detalle.';
      } else if (action === 'resolve_meta') {
        result = await resolveMetaPrivacyRequest(detail.id, {
          scope_review: 'children_complete', platform_data: platformData, reference: reference.trim(),
        });
        text = 'Alcance del aviso resuelto. No se declaró el cumplimiento ante Meta.';
      } else {
        result = await closePrivacyRequest(detail.id, outcome, reason);
        text = outcome === 'rejected' ? 'Solicitud rechazada.' : 'Solicitud cerrada sin datos.';
      }
      onDone(result.request, text);
    } catch (err) {
      setError(privacyError(err));
    } finally {
      setPending(false);
    }
  };

  return (
    <Modal open title={copy.title} eyebrow="Operación auditada" onClose={() => !pending && onClose()}
      footer={(
        <div className="flex justify-end gap-2">
          <Button variant="outline" onClick={onClose} disabled={pending}>Cancelar</Button>
          <Button onClick={submit} disabled={pending} variant={action === 'execute' ? 'destructive' : 'default'}
            className={action === 'execute' ? DANGER : PRIMARY}>
            {pending ? 'Procesando…' : copy.submit}
          </Button>
        </div>
      )}>
      <div className="space-y-4">
        <p className="rounded-lg bg-slate-50 px-3 py-2 text-sm text-slate-700">
          {PRIVACY_KIND[detail.kind]} · {scopeText(detail)}{detail.business ? ` · ${detail.business.name}` : ''}
        </p>
        <ul className="list-disc space-y-1 pl-5 text-sm text-slate-600">
          {copy.effects.map((e) => <li key={e}>{e}</li>)}
        </ul>

        {action === 'identity' && (
          <div className="space-y-3">
            <Field id="pr-decision" label="Resultado">
              <select id="pr-decision" className={INPUT_CLASS} value={decision} onChange={(e) => setDecision(e.target.value as 'verified' | 'insufficient')}>
                <option value="verified">Verificada</option>
                <option value="insufficient">Insuficiente (queda pendiente)</option>
              </select>
            </Field>
            <Field id="pr-method" label="Método de verificación">
              <select id="pr-method" className={INPUT_CLASS} value={method}
                onChange={(e) => { setMethod(e.target.value); setAuthority(methods[e.target.value]?.authorities[0] ?? ''); }}>
                {Object.entries(methods).map(([value, m]) => <option key={value} value={value}>{m.label}</option>)}
              </select>
            </Field>
            <Field id="pr-authority" label="Base de autoridad">
              <select id="pr-authority" className={INPUT_CLASS} value={authority} onChange={(e) => setAuthority(e.target.value)}>
                {(methods[method]?.authorities ?? []).map((a) => <option key={a} value={a}>{AUTHORITY[a] ?? a}</option>)}
              </select>
            </Field>
            <Field id="pr-reference" label="Referencia de la evidencia (ticket o expediente; sin datos personales)">
              <input id="pr-reference" className={INPUT_CLASS} maxLength={64} value={reference} onChange={(e) => setReference(e.target.value)} />
            </Field>
            {needsScope && (
              <Field id="pr-business" label="ID del comercio">
                <input id="pr-business" className={INPUT_CLASS} inputMode="numeric" value={businessId}
                  disabled={Boolean(detail.business)} onChange={(e) => setBusinessId(e.target.value)} />
              </Field>
            )}
            {needsPhone && (
              <Field id="pr-phone" label="Número del contacto (E.164) — se guarda cifrado y no se vuelve a mostrar">
                <input id="pr-phone" className={INPUT_CLASS} autoComplete="off" value={phone} onChange={(e) => setPhone(e.target.value)} />
              </Field>
            )}
            {needsOwner && (
              <Field id="pr-owner" label="ID del usuario dueño (se comprueba la membresía activa)">
                <input id="pr-owner" className={INPUT_CLASS} inputMode="numeric" value={ownerId} onChange={(e) => setOwnerId(e.target.value)} />
              </Field>
            )}
          </div>
        )}

        {action === 'approve' && detail.dry_run && (
          <p className="text-sm text-slate-700">
            Se aprueban {detail.dry_run.total_records} registro(s) con corte {when(detail.dry_run.cutoff_at)}.
          </p>
        )}

        {action === 'execute' && (
          <Field id="pr-typed" label="Escribí ELIMINAR para confirmar">
            <input id="pr-typed" className={INPUT_CLASS} autoComplete="off" value={typed} onChange={(e) => setTyped(e.target.value)} />
          </Field>
        )}

        {action === 'close' && (
          <div className="space-y-3">
            <Field id="pr-outcome" label="Resultado">
              <select id="pr-outcome" className={INPUT_CLASS} value={outcome}
                onChange={(e) => {
                  const next = e.target.value as 'rejected' | 'closed_no_data';
                  setOutcome(next);
                  setReason(next === 'closed_no_data' ? 'no_data_found' : 'identity_not_verified');
                }}>
                <option value="rejected">Rechazada</option>
                {!isMeta && <option value="closed_no_data">Cerrada sin datos</option>}
              </select>
            </Field>
            <Field id="pr-reason" label="Motivo">
              <select id="pr-reason" className={INPUT_CLASS} value={reason} onChange={(e) => setReason(e.target.value)}>
                {Object.entries(CLOSE_REASONS)
                  .filter(([value]) => (outcome === 'closed_no_data') === (value === 'no_data_found'))
                  .map(([value, label]) => <option key={value} value={value}>{label}</option>)}
              </select>
            </Field>
          </div>
        )}

        {action === 'resolve_meta' && (
          <div className="space-y-3">
            <label className="flex items-start gap-2 text-sm text-slate-700">
              <input type="checkbox" className="mt-0.5" checked={scopeReviewed} onChange={(e) => setScopeReviewed(e.target.checked)} />
              Se revisó el alcance completo: no quedan contactos por asociar.
            </label>
            <Field id="pr-platform" label="Datos de plataforma (autorizaciones de la app)">
              <select id="pr-platform" className={INPUT_CLASS} value={platformData}
                onChange={(e) => setPlatformData(e.target.value as 'no_platform_records' | 'platform_records_reviewed')}>
                <option value="no_platform_records">Sin registros de plataforma asociados</option>
                <option value="platform_records_reviewed">Registros de plataforma revisados</option>
              </select>
            </Field>
            <Field id="pr-resolve-ref" label="Referencia de la revisión (sin datos personales)">
              <input id="pr-resolve-ref" className={INPUT_CLASS} maxLength={64} value={reference} onChange={(e) => setReference(e.target.value)} />
            </Field>
          </div>
        )}

        <label className="flex items-start gap-2 text-sm text-slate-700">
          <input type="checkbox" className="mt-0.5" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />
          Entiendo el efecto de esta operación.
        </label>
        {error && <p className="rounded-md bg-rose-50 px-3 py-2 text-sm text-rose-700">{error}</p>}
      </div>
    </Modal>
  );
}

function Field({ id, label, children }: { id: string; label: string; children: React.ReactNode }) {
  return (
    <div>
      <label htmlFor={id} className={LABEL_CLASS}>{label}</label>
      {children}
    </div>
  );
}

// ── Alta ─────────────────────────────────────────────────────────────────────

function CreateModal({ parent, onClose, onCreated }: {
  parent?: PrivacyDetail;
  onClose: () => void;
  onCreated: (detail: PrivacyDetail) => void;
}) {
  const [kind, setKind] = useState<PrivacyKind>('contact_data_deletion');
  const [receivedVia, setReceivedVia] = useState(parent ? 'meta_callback' : 'email');
  const [requester, setRequester] = useState(parent ? 'meta_user' : 'unknown');
  const [code, setCode] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  const submit = async () => {
    if (pending) return;
    if (!confirmed) return setError('Confirmá el registro.');
    if (kind === 'meta_data_deletion' && !code.trim()) return setError('Indicá el código de seguimiento del aviso de Meta.');
    setPending(true);
    setError(null);
    try {
      const result = await createPrivacyRequest({
        kind, received_via: receivedVia, requester_type: requester,
        ...(kind === 'meta_data_deletion' ? { meta_request_code: code.trim() } : {}),
        ...(parent ? { parent_id: parent.id } : {}),
      });
      onCreated(result.request);
    } catch (err) {
      setError(privacyError(err));
    } finally {
      setPending(false);
    }
  };

  return (
    <Modal open title={parent ? 'Asociar solicitud de contacto' : 'Registrar solicitud de privacidad'} eyebrow="Operación auditada"
      onClose={() => !pending && onClose()}
      footer={(
        <div className="flex justify-end gap-2">
          <Button variant="outline" onClick={onClose} disabled={pending}>Cancelar</Button>
          <Button onClick={submit} disabled={pending} className={PRIMARY}>{pending ? 'Procesando…' : 'Registrar'}</Button>
        </div>
      )}>
      <div className="space-y-3">
        {parent && (
          <p className="rounded-lg bg-slate-50 px-3 py-2 text-sm text-slate-700">
            Asociada al aviso {parent.meta_request_code ?? ''}. La identidad del contacto se verifica por separado: el usuario de
            Facebook no se asume contacto ni dueño.
          </p>
        )}
        {!parent && (
          <Field id="pc-kind" label="Tipo">
            <select id="pc-kind" className={INPUT_CLASS} value={kind} onChange={(e) => setKind(e.target.value as PrivacyKind)}>
              {Object.entries(PRIVACY_KIND).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
          </Field>
        )}
        {kind === 'meta_data_deletion' && (
          <Field id="pc-code" label="Código de seguimiento del aviso de Meta">
            <input id="pc-code" className={INPUT_CLASS} maxLength={64} value={code} onChange={(e) => setCode(e.target.value)} />
          </Field>
        )}
        <Field id="pc-via" label="Recibida por">
          <select id="pc-via" className={INPUT_CLASS} value={receivedVia} onChange={(e) => setReceivedVia(e.target.value)}>
            {Object.entries(RECEIVED_VIA).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </Field>
        <Field id="pc-requester" label="Solicitante">
          <select id="pc-requester" className={INPUT_CLASS} value={requester} onChange={(e) => setRequester(e.target.value)}>
            {Object.entries(REQUESTER).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </Field>
        <p className="text-xs text-slate-500">
          El registro no verifica identidad ni borra nada. No cargues teléfonos, nombres ni contenido en campos libres.
        </p>
        <label className="flex items-start gap-2 text-sm text-slate-700">
          <input type="checkbox" className="mt-0.5" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />
          Confirmo el registro de la solicitud.
        </label>
        {error && <p className="rounded-md bg-rose-50 px-3 py-2 text-sm text-rose-700">{error}</p>}
      </div>
    </Modal>
  );
}
