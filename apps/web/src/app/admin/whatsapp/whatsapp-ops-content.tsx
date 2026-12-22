"use client";

import { useEffect, useRef, useState, useTransition } from 'react';
import Link from 'next/link';
import type { Route } from 'next';
import { useRouter } from 'next/navigation';
import {
  AlertTriangle,
  ArrowRight,
  Building2,
  CheckCircle2,
  Link2,
  MessageCircle,
  PlugZap,
  ShieldAlert,
  ShieldCheck,
  Unplug,
  UserCheck,
  Trash2,
} from 'lucide-react';

import { DataTable, type DataTableColumn } from '@/components/admin/data-table';
import { FilterBar } from '@/components/admin/filter-bar';
import { Pagination } from '@/components/admin/pagination';
import { SectionCard } from '@/components/admin/section-card';
import { StatCard } from '@/components/admin/stat-card';
import { StatusBadge } from '@/components/admin/status-badge';
import { ReasonField, validateReason, whatsAppFailure, INPUT_CLASS, LABEL_CLASS } from '@/components/admin/whatsapp-admin-shared';
import { Button } from '@/components/ui/button';
import { Modal } from '@/components/ui/modal';
import { formatDateTime } from '@/lib/admin/display';
import { cn } from '@/lib/utils';
import {
  WHATSAPP_OPS_TABS,
  closeWhatsAppDisconnection,
  recordWhatsAppIncidentResolution,
  retryWhatsAppDisconnection,
  runWhatsAppIsolationCheck,
  type BusinessRef,
  type OpsAuditPage,
  type OpsAuditRow,
  type OpsChannelRow,
  type OpsCredentialIncidentRow,
  type OpsDeletionPage,
  type OpsDeletionRow,
  type OpsDisconnectionRow,
  type OpsFinding,
  type OpsIncidentEntity,
  type OpsIsolation,
  type OpsResolutionOutcome,
  type OpsSignupRow,
  type Paged,
  type PrivacyPage,
  type WhatsAppOpsOverview,
  type WhatsAppOpsTab,
} from '@/lib/admin/whatsapp';
import { PrivacyRequestsPanel } from './privacy-requests-panel';

type Props = {
  tab: WhatsAppOpsTab;
  params: Record<string, string>;
  overview: WhatsAppOpsOverview | null;
  data: unknown;
  /** Pestaña «Eliminación de datos»: solicitudes del procedimiento PR 4.2. */
  privacy?: unknown;
  /** Superadmin: reintentar, cerrar y registrar resoluciones. */
  canOperate: boolean;
  /** Superadmin u operations: ejecutar el chequeo de aislamiento. */
  canRunCheck: boolean;
};

// ── Etiquetas (códigos del backend → texto) ─────────────────────────────────

const GREEN = 'bg-emerald-100 text-emerald-700';
const AMBER = 'bg-amber-100 text-amber-700';
const RED = 'bg-red-100 text-red-700';
const SLATE = 'bg-slate-100 text-slate-600';
const BLUE = 'bg-blue-100 text-blue-700';

const LOCAL_STATUS: Record<string, [string, string]> = {
  credential_ready: ['Credencial lista', GREEN],
  channel_not_active: ['Canal inactivo', SLATE],
  whatsapp_authorization_missing: ['Sin autorización', RED],
  whatsapp_authorization_owner_mismatch: ['Autorización de otro comercio', RED],
  whatsapp_authorization_revoked: ['Autorización revocada', RED],
  whatsapp_authorization_invalid: ['Rechazada por Meta', RED],
  whatsapp_authorization_expired: ['Autorización vencida', RED],
  whatsapp_waba_missing: ['Sin WABA', RED],
  agent_instance_disabled: ['Instancia deshabilitada', AMBER],
};

const META_STATUS: Record<string, [string, string]> = {
  valid: ['Verificado', GREEN],
  missing: ['Sin verificación', SLATE],
  invalidated: ['Verificación invalidada', AMBER],
  rejected: ['Negativa de Meta', RED],
};

const ATTENTION_REASONS: Record<string, string> = {
  meta_verification_rejected: 'negativa de Meta',
  agent_requests_refused: 'credencial denegada al agente',
  authorization_expiring_soon: 'autorización por vencer',
  ...Object.fromEntries(Object.entries(LOCAL_STATUS).map(([k, [label]]) => [k, label.toLowerCase()])),
};

const SIGNUP_STATUS: Record<string, [string, string]> = {
  started: ['Iniciada', BLUE],
  exchanging: ['Canjeando código', BLUE],
  exchanged: ['Token obtenido', BLUE],
  registering: ['Registrando número', BLUE],
  registered: ['Número listo', BLUE],
  linked: ['Vinculada', GREEN],
  completed: ['Completada', GREEN],
  failed: ['Fallida', RED],
  canceled: ['Cancelada', SLATE],
  expired: ['Vencida', SLATE],
};

const DISCONNECTION_STATUS: Record<string, [string, string]> = {
  in_progress: ['Limpieza en curso', BLUE],
  action_required: ['Limpieza pendiente', AMBER],
  completed: ['Completada', GREEN],
};

const AUTHORIZATION_STATUS: Record<string, string> = { active: 'activa', revoked: 'revocada', invalid: 'inválida' };
const OPEN_DISCONNECTION: Record<string, string> = {
  escalated: 'escalada', action_required: 'pendiente', in_progress: 'en curso',
};

const WEBHOOK_STEP: Record<string, string> = {
  pending: 'Pendiente',
  unsubscribed: 'App desuscripta',
  kept_in_use: 'Se mantiene (otro canal activo)',
  not_applicable: 'No corresponde',
  access_lost: 'Meta ya no acepta la credencial',
  unconfirmed: 'No confirmada',
};

const CREDENTIAL_STEP: Record<string, string> = {
  pending: 'Pendiente de descarte',
  deleted: 'Descartada',
  not_owned: 'No es propia',
};

const REJECTION_STATUS: Record<string, [string, string]> = {
  pending: ['Confirmando con Meta', BLUE],
  confirmed: ['Invalidación confirmada', RED],
  not_confirmed: ['Meta acepta la credencial', GREEN],
  inconclusive: ['Sin confirmar: revisión del equipo', AMBER],
  recorded: ['Registrado para el equipo', AMBER],
  stale: ['Autorización ya no vigente', SLATE],
};

const DELETION_STATUS: Record<string, [string, string]> = {
  received: ['Recibida', BLUE],
  review_pending: ['Revisión pendiente', AMBER],
  no_data_confirmed: ['Sin datos (confirmado)', GREEN],
  deleted: ['Eliminación completada', GREEN],
  error: ['Error', RED],
};

const OUTCOMES: { value: OpsResolutionOutcome; label: string }[] = [
  { value: 'resolved_manually', label: 'Resuelto manualmente' },
  { value: 'no_action_required', label: 'No requiere acción' },
  { value: 'escalated_externally', label: 'Escalado fuera del panel' },
];
const OUTCOME_LABEL = Object.fromEntries(OUTCOMES.map((o) => [o.value, o.label]));

function badge(map: Record<string, [string, string]>, code: string | null | undefined) {
  const [label, color] = (code && map[code]) || [code ?? '—', SLATE];
  return <StatusBadge label={label} colorClass={color} />;
}

/** Antigüedad corta («hace 3 h»), relativa a la evaluación del backend. */
function age(iso: string, reference: string) {
  const minutes = Math.max(0, Math.round((Date.parse(reference) - Date.parse(iso)) / 60000));
  if (minutes < 60) return `hace ${minutes} min`;
  const hours = Math.round(minutes / 60);
  return hours < 48 ? `hace ${hours} h` : `hace ${Math.round(hours / 24)} d`;
}

function when(iso: string | null | undefined) {
  return iso ? formatDateTime(iso) : '—';
}

function BusinessCell({ business }: { business: BusinessRef }) {
  if (!business) return <span className="text-xs text-slate-400">Plataforma</span>;
  return (
    <Link
      href={`/admin/clientes/${business.id}` as Route}
      className="font-medium text-slate-900 hover:text-brand-700"
      onClick={(e) => e.stopPropagation()}
    >
      {business.name}
      <span className="block text-xs font-normal text-slate-500">ID {business.id}</span>
    </Link>
  );
}

function findingTab(key: string): WhatsAppOpsTab {
  if (key.includes('isolation')) return 'aislamiento';
  if (key.startsWith('whatsapp.credential') || key.includes('credential_rejections')) return 'credenciales';
  if (key.includes('disconnection') || key.includes('pending_credentials')) return 'desconexiones';
  if (key.includes('signup')) return 'altas';
  if (key.includes('deletion') || key.startsWith('whatsapp.privacy')) return 'eliminacion';
  if (key.startsWith('channel.') || key.includes('webhook')) return 'conexiones';
  return 'resumen';
}

// ── Operaciones (modal único, confirmación explícita) ───────────────────────

type Operation =
  | { kind: 'retry'; row: OpsDisconnectionRow }
  | { kind: 'close'; row: OpsDisconnectionRow }
  | { kind: 'resolve'; entity: OpsIncidentEntity; entityId: string; business: BusinessRef; summary: string }
  | { kind: 'check' };

const OPERATION_COPY: Record<Operation['kind'], { title: string; effects: string[]; submit: string }> = {
  retry: {
    title: 'Reintentar la limpieza remota',
    effects: [
      'Programa un nuevo intento de desuscribir la app de la WABA con la credencial propia de esta desconexión.',
      'Si la credencial ya fue descartada o no es del comercio, el reintento se rechaza: no se usa otra.',
      'No extiende el tope de 7 días de conservación de la credencial.',
      'Queda auditado con tu usuario y el motivo.',
    ],
    submit: 'Programar reintento',
  },
  close: {
    title: 'Cerrar como no confirmada',
    effects: [
      'Descarta la credencial propia de la desconexión y la deja como «no confirmada».',
      'No afirma que Meta haya dejado de enviar avisos ni revoca permisos en Meta: eso lo hace el comercio desde Meta.',
      'No borra la cuenta de WhatsApp Business, el número, conversaciones ni leads.',
      'Queda auditado con tu usuario y el motivo.',
    ],
    submit: 'Cerrar como no confirmada',
  },
  resolve: {
    title: 'Registrar resolución manual',
    effects: [
      'Solo deja constancia en la auditoría: no cambia el estado técnico del incidente.',
      'No invalida ni restaura credenciales y no toca canales.',
    ],
    submit: 'Registrar resolución',
  },
  check: {
    title: 'Ejecutar chequeo de aislamiento',
    effects: [
      'Corre ahora la misma regla que los triggers de la base sobre todos los comercios.',
      'Solo lee datos: no modifica canales ni altas. Deja el resultado en la auditoría con tu usuario.',
    ],
    submit: 'Ejecutar chequeo',
  },
};

function OperationModal({ operation, onClose, onDone }: {
  operation: Operation;
  onClose: () => void;
  onDone: (text: string) => void;
}) {
  const copy = OPERATION_COPY[operation.kind];
  const needsReason = operation.kind !== 'check';
  const [reason, setReason] = useState('');
  const [reasonError, setReasonError] = useState<string | undefined>();
  const [outcome, setOutcome] = useState<OpsResolutionOutcome>('resolved_manually');
  const [confirmed, setConfirmed] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  const submit = async () => {
    if (pending) return;
    if (needsReason) {
      const problem = validateReason(reason);
      setReasonError(problem);
      if (problem) return;
    }
    if (!confirmed) {
      setError('Confirmá que entendés el efecto de la operación.');
      return;
    }
    setPending(true);
    setError(null);
    try {
      if (operation.kind === 'retry') {
        await retryWhatsAppDisconnection(operation.row.id, reason.trim());
        onDone('Reintento programado. El resultado aparece cuando el trabajador lo procese.');
      } else if (operation.kind === 'close') {
        await closeWhatsAppDisconnection(operation.row.id, reason.trim());
        onDone('Desconexión cerrada como no confirmada.');
      } else if (operation.kind === 'resolve') {
        await recordWhatsAppIncidentResolution({
          entity_type: operation.entity, entity_id: operation.entityId, outcome, note: reason.trim(),
        });
        onDone('Resolución registrada en la auditoría.');
      } else {
        const result = await runWhatsAppIsolationCheck();
        onDone(result.violations.length
          ? `Chequeo ejecutado: ${result.violations.length} violación(es) de aislamiento.`
          : 'Chequeo ejecutado: sin violaciones de aislamiento.');
      }
    } catch (err) {
      setError(operationError(err));
    } finally {
      setPending(false);
    }
  };

  return (
    <Modal
      open
      title={copy.title}
      eyebrow="Operación auditada"
      onClose={() => !pending && onClose()}
      footer={(
        <div className="flex justify-end gap-2">
          <Button variant="outline" onClick={onClose} disabled={pending}>Cancelar</Button>
          <Button onClick={submit} disabled={pending}
            variant={operation.kind === 'close' ? 'destructive' : 'default'}>
            {pending ? 'Procesando…' : copy.submit}
          </Button>
        </div>
      )}
    >
      <div className="space-y-4">
        {operation.kind === 'resolve' && (
          <p className="rounded-lg bg-slate-50 px-3 py-2 text-sm text-slate-700">
            {operation.summary}
            {operation.business ? ` · ${operation.business.name}` : ''}
          </p>
        )}
        {(operation.kind === 'retry' || operation.kind === 'close') && (
          <p className="rounded-lg bg-slate-50 px-3 py-2 text-sm text-slate-700">
            {operation.row.business?.name ?? 'Comercio'} · {DISCONNECTION_STATUS[operation.row.status]?.[0] ?? operation.row.status}
            {operation.row.last_error_code ? ` · último código ${operation.row.last_error_code}` : ''}
          </p>
        )}
        <ul className="list-disc space-y-1 pl-5 text-sm text-slate-600">
          {copy.effects.map((effect) => <li key={effect}>{effect}</li>)}
        </ul>
        {operation.kind === 'resolve' && (
          <div>
            <label htmlFor="ops-outcome" className={LABEL_CLASS}>Resultado</label>
            <select id="ops-outcome" className={INPUT_CLASS} value={outcome}
              onChange={(e) => setOutcome(e.target.value as OpsResolutionOutcome)}>
              {OUTCOMES.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
          </div>
        )}
        {needsReason && (
          <ReasonField prefix="ops" value={reason} error={reasonError} onChange={setReason} />
        )}
        <label className="flex items-start gap-2 text-sm text-slate-700">
          <input type="checkbox" className="mt-0.5" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />
          Entiendo el efecto de esta operación.
        </label>
        {needsReason && (
          <p className="text-xs text-slate-500">
            El motivo queda en la auditoría: no incluyas teléfonos, nombres de pacientes, tokens ni contenido de mensajes.
          </p>
        )}
        {error && <p className="rounded-md bg-rose-50 px-3 py-2 text-sm text-rose-700">{error}</p>}
      </div>
    </Modal>
  );
}

const OPERATION_ERRORS: Record<string, string> = {
  retry_cooldown: 'Ya se pidió un reintento manual hace menos de 10 minutos.',
  retry_not_applicable: 'La limpieza remota está en curso: esperá su resultado.',
  already_completed: 'La desconexión ya está completada.',
  whatsapp_credential_unreadable: 'La credencial propia ya no existe o es ilegible: corresponde cerrarla como no confirmada.',
  whatsapp_credential_not_owned: 'La credencial no es propia del comercio: corresponde cerrarla como no confirmada.',
  incident_not_reviewable: 'Ese incidente ya no está pendiente de revisión del equipo.',
  confirmation_required: 'Falta la confirmación explícita.',
  not_found: 'El registro ya no existe.',
};

function operationError(err: unknown): string {
  const payload = (err as { payload?: { code?: string } } | null)?.payload;
  const code = payload?.code;
  if (code && OPERATION_ERRORS[code]) return OPERATION_ERRORS[code];
  return whatsAppFailure(err, { forbidden: 'Tu rol no puede ejecutar esta operación.' }).text;
}

// ── Componente principal ─────────────────────────────────────────────────────

export function WhatsAppOpsContent({ tab, params, overview, data, privacy, canOperate, canRunCheck }: Props) {
  const router = useRouter();
  const [operation, setOperation] = useState<Operation | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [, startTransition] = useTransition();
  const [search, setSearch] = useState(params.search ?? '');
  const tabsRef = useRef<HTMLElement>(null);

  // En móvil la barra de pestañas se desplaza: la activa queda a la vista.
  useEffect(() => {
    const nav = tabsRef.current;
    const active = nav?.querySelector<HTMLElement>('[aria-current="page"]');
    const scroller = nav?.parentElement;
    if (active && scroller) {
      scroller.scrollLeft = Math.max(0, active.offsetLeft - (scroller.clientWidth - active.offsetWidth) / 2);
    }
  }, [tab]);

  const go = (overrides: Record<string, string>) => {
    const next = new URLSearchParams({ ...params, ...overrides, tab: overrides.tab ?? tab });
    for (const [key, value] of [...next.entries()]) if (!value) next.delete(key);
    router.push(`/admin/whatsapp?${next.toString()}` as Route);
  };

  const done = (text: string) => {
    setOperation(null);
    setNotice(text);
    startTransition(() => router.refresh());
  };

  const actions = { open: setOperation, canOperate, canRunCheck };

  return (
    <div className="space-y-6">
      {/* Pestañas */}
      <div className="relative -mx-1 overflow-x-auto">
        <nav ref={tabsRef} className="flex min-w-max gap-1 rounded-xl border border-slate-200 bg-white p-1" aria-label="Secciones de WhatsApp">
          {WHATSAPP_OPS_TABS.map((t) => (
            <Link
              key={t.value}
              href={`/admin/whatsapp?tab=${t.value}` as Route}
              aria-current={t.value === tab ? 'page' : undefined}
              className={cn(
                'rounded-lg px-3 py-2 text-sm font-medium transition-colors',
                t.value === tab ? 'bg-brand-600 text-white' : 'text-slate-600 hover:bg-slate-100',
              )}
            >
              {t.label}
            </Link>
          ))}
        </nav>
      </div>

      {notice && (
        <div className="flex items-start justify-between gap-3 rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">
          <span>{notice}</span>
          <button className="text-xs font-medium underline" onClick={() => setNotice(null)}>Cerrar</button>
        </div>
      )}

      {tab === 'resumen' && <Summary overview={overview} actions={actions} />}
      {tab === 'conexiones' && (
        <Channels data={data as Paged<OpsChannelRow> | null} params={params} go={go} search={search} setSearch={setSearch} />
      )}
      {tab === 'altas' && (
        <Signups data={data as Paged<OpsSignupRow> | null} params={params} go={go} search={search}
          setSearch={setSearch} actions={actions} />
      )}
      {tab === 'desconexiones' && (
        <Disconnections data={data as Paged<OpsDisconnectionRow> | null} params={params} go={go} search={search}
          setSearch={setSearch} actions={actions} />
      )}
      {tab === 'credenciales' && (
        <CredentialIncidents data={data as Paged<OpsCredentialIncidentRow> | null} params={params} go={go}
          search={search} setSearch={setSearch} actions={actions} />
      )}
      {tab === 'aislamiento' && <Isolation data={data as OpsIsolation | null} actions={actions} />}
      {tab === 'eliminacion' && (
        <div className="space-y-8">
          <PrivacyRequestsPanel data={(privacy ?? null) as PrivacyPage | null} params={params} go={go}
            canOperate={canOperate} onDone={done} />
          <DeletionRequests data={data as OpsDeletionPage | null} params={params} go={go} />
        </div>
      )}
      {tab === 'auditoria' && (
        <Audit data={data as OpsAuditPage | null} params={params} go={go} search={search} setSearch={setSearch} />
      )}

      {operation && <OperationModal operation={operation} onClose={() => setOperation(null)} onDone={done} />}
    </div>
  );
}

type Actions = { open: (op: Operation) => void; canOperate: boolean; canRunCheck: boolean };
type ListProps<T> = {
  data: T | null;
  params: Record<string, string>;
  go: (overrides: Record<string, string>) => void;
  search: string;
  setSearch: (value: string) => void;
};

function SearchButton({ onClick }: { onClick: () => void }) {
  return (
    <button onClick={onClick} className="rounded-lg bg-brand-600 px-4 py-2 text-sm font-medium text-white hover:bg-brand-700">
      Buscar
    </button>
  );
}

function Footer({ data, noun, go }: { data: Paged<unknown>; noun: string; go: ListProps<unknown>['go'] }) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div>
        <p className="text-sm text-slate-500">{data.total} {noun}</p>
        {data.truncated && data.evaluation && (
          <p className="text-xs font-medium text-amber-700">
            Evaluación parcial: {data.evaluation.evaluated} de {data.evaluation.total} registros (límite{' '}
            {data.evaluation.limit}). Totales y filtros no son completos.
          </p>
        )}
      </div>
      <Pagination page={data.page} totalPages={data.total_pages} onPageChange={(p) => go({ page: String(p) })} />
    </div>
  );
}

function LocalVsMetaNote() {
  return (
    <p className="text-xs text-slate-500">
      <strong className="font-medium text-slate-600">Registrado en Mi Rubro</strong>: estado local con el que se entrega
      la credencial al agente. <strong className="font-medium text-slate-600">Verificado en Meta</strong>: última
      observación guardada al vincular o reverificar, con su fecha; no es una consulta en vivo.
    </p>
  );
}

// ── Resumen ──────────────────────────────────────────────────────────────────

function FindingRow({ finding }: { finding: OpsFinding }) {
  const critical = finding.severity === 'critical';
  return (
    <Link
      href={`/admin/whatsapp?tab=${findingTab(finding.key)}` as Route}
      className={cn(
        'flex items-start gap-3 rounded-lg px-4 py-3 text-sm transition-colors',
        critical
          ? 'border border-red-200 bg-red-50 text-red-800 hover:bg-red-100'
          : 'border border-amber-200 bg-amber-50 text-amber-800 hover:bg-amber-100',
      )}
    >
      {critical ? <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" /> : <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />}
      <div className="min-w-0 flex-1">
        <p className="font-medium">{critical ? 'Incidente crítico' : 'Advertencia operativa'}</p>
        <p className="mt-0.5 text-xs opacity-80">{finding.message}</p>
        <p className="mt-0.5 font-mono text-[11px] opacity-60">{finding.key}</p>
      </div>
      <ArrowRight className="mt-0.5 h-4 w-4 shrink-0 opacity-50" />
    </Link>
  );
}

function Summary({ overview, actions }: { overview: WhatsAppOpsOverview | null; actions: Actions }) {
  if (!overview) {
    return <p className="rounded-xl border border-red-200 bg-red-50 p-4 text-sm text-red-700">No se pudo cargar el resumen.</p>;
  }
  const k = overview.kpis;
  const critical = overview.findings.filter((f) => f.severity === 'critical').length;
  // Solo el latido de la tarea PROGRAMADA: una corrida manual no la reemplaza.
  const beats = overview.isolation_heartbeats;
  const check = beats?.scheduled ?? null;
  return (
    <div className="space-y-6">
      {overview.evaluation && !overview.evaluation.complete && (
        <p className="rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800">
          Resumen parcial: se evaluaron {overview.evaluation.evaluated} de {overview.evaluation.total} canales activos.
          {` ${k.active_unclassified}`} sin clasificar por origen.
        </p>
      )}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <StatCard title="Canales activos" value={k.active_channels} icon={MessageCircle}
          description={`${k.active_embedded_signup} Embedded Signup · ${k.active_assisted} asistidos`} />
        <StatCard title="Comercios con canal" value={k.businesses_with_channel} icon={Building2} />
        <StatCard title="Altas en curso" value={k.signups_open} icon={PlugZap}
          description={`${k.signups_failed_24h} fallida(s) en 24 h`}
          className={k.signups_failed_24h > 0 ? 'border-amber-200 bg-amber-50' : undefined} />
        <StatCard title="Desconexiones abiertas" value={k.disconnections_open} icon={Unplug}
          description={`${k.disconnections_escalated} escalada(s)`}
          className={k.disconnections_escalated > 0 ? 'border-amber-200 bg-amber-50' : undefined} />
        <StatCard title="Incidentes de credencial" value={k.credential_incidents_open} icon={UserCheck}
          className={k.credential_incidents_open > 0 ? 'border-amber-200 bg-amber-50' : undefined} />
        <StatCard title="Violaciones de aislamiento" value={k.isolation_violations}
          icon={k.isolation_violations ? ShieldAlert : ShieldCheck}
          className={k.isolation_violations > 0 ? 'border-red-200 bg-red-50' : undefined} />
        <StatCard title="Solicitudes de eliminación" value={k.deletion_requests_open} icon={Trash2}
          description="Solo seguimiento" />
        <StatCard title="Último chequeo programado" value={check?.ran_at ? age(check.ran_at, overview.evaluated_at) : 'Nunca'}
          icon={CheckCircle2}
          className={!check?.ran_at ? 'border-amber-200 bg-amber-50' : undefined}
          description={check?.ran_at
            ? `${formatDateTime(check.ran_at)} · ${check.violations ?? 0} violación(es)${beats?.manual?.ran_at ? ` · último manual ${formatDateTime(beats.manual.ran_at)}` : ''}`
            : beats?.monitoring_started_at
              ? `Sin latido de la tarea diaria; monitoreo iniciado ${formatDateTime(beats.monitoring_started_at)}`
              : 'Sin latido de la tarea diaria ni referencia de inicio verificable'} />
      </div>

      <SectionCard
        title="Señales operativas"
        description={critical ? `${critical} incidente(s) crítico(s) · ${overview.findings.length} en total` : `${overview.findings.length} señal(es) activa(s)`}
        actions={actions.canRunCheck ? (
          <Button size="sm" variant="outline" onClick={() => actions.open({ kind: 'check' })}>Ejecutar chequeo</Button>
        ) : undefined}
      >
        {!overview.alerts_enabled && (
          <p className="mb-4 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-600">
            Notificaciones apagadas (<code>WHATSAPP_OPS_ALERTS_ENABLED=false</code>): estas señales se ven acá, pero
            todavía no generan avisos en el Centro de notificaciones ni en el monitor por email.
          </p>
        )}
        {overview.findings.length === 0 ? (
          <p className="text-sm text-slate-500">Sin señales activas.</p>
        ) : (
          <ul className="space-y-2">
            {overview.findings.map((f) => <li key={f.key}><FindingRow finding={f} /></li>)}
          </ul>
        )}
      </SectionCard>
      <p className="text-xs text-slate-500">{overview.external_verification.detail}</p>
    </div>
  );
}

// ── Conexiones ───────────────────────────────────────────────────────────────

function Channels({ data, params, go, search, setSearch }: ListProps<Paged<OpsChannelRow>>) {
  const columns: DataTableColumn<OpsChannelRow>[] = [
    { key: 'business', header: 'Comercio', render: (r) => <BusinessCell business={r.business} /> },
    {
      key: 'number', header: 'Número',
      render: (r) => (
        <div>
          <p className="font-medium text-slate-900">{r.display_phone_masked ?? 'Sin número visible'}</p>
          <p className="font-mono text-xs text-slate-500">ID {r.phone_number_id}</p>
          {!r.is_active && <StatusBadge label="Inactivo" colorClass={SLATE} className="mt-1" />}
        </div>
      ),
    },
    {
      key: 'link', header: 'WABA y vinculación',
      render: (r) => (
        <div>
          <p className="font-mono text-xs text-slate-600">{r.waba_id ?? 'Sin WABA'}</p>
          <p className="mt-1 flex items-center gap-1 text-sm">
            <Link2 className="h-3.5 w-3.5 text-slate-400" />
            {r.link.origin === 'embedded_signup' ? 'Embedded Signup' : 'Conexión asistida'}
          </p>
          {r.link.origin === 'embedded_signup' && (
            <p className="text-xs text-slate-500">
              {r.link.onboarding_mode === 'coexistence' ? 'Coexistence' : r.link.onboarding_mode === 'cloud_api' ? 'Cloud API' : 'Modalidad sin determinar'}
            </p>
          )}
        </div>
      ),
    },
    {
      key: 'local', header: 'Registrado en Mi Rubro',
      render: (r) => (
        <div className="space-y-1">
          {badge(LOCAL_STATUS, r.local.status)}
          {r.local.authorization && (
            <p className="text-xs text-slate-500">
              Autorización {r.local.authorization.kind === 'platform' ? 'de plataforma' : 'del comercio'}
              {r.local.authorization.status ? ` · ${AUTHORIZATION_STATUS[r.local.authorization.status] ?? r.local.authorization.status}` : ''}
            </p>
          )}
        </div>
      ),
    },
    {
      key: 'meta', header: 'Verificado en Meta',
      render: (r) => (
        <div className="space-y-1">
          {badge(META_STATUS, r.meta.status)}
          <p className="text-xs text-slate-500">{r.meta.observed_at ? when(r.meta.observed_at) : 'Sin fecha'}</p>
        </div>
      ),
    },
    {
      key: 'webhook', header: 'Webhook',
      render: (r) => r.webhook.subscription_observed === null
        ? <span className="text-xs text-slate-400">Sin observación</span>
        : badge({ true: ['App suscripta', GREEN], false: ['No suscripta', RED] }, String(r.webhook.subscription_observed)),
    },
    {
      key: 'attention_auto', header: 'Atención automática',
      render: (r) => r.automatic_attention.enabled === null
        ? <span className="text-xs text-slate-400">Sin configuración</span>
        : badge({ true: ['Habilitada', GREEN], false: ['Pausada', SLATE] }, String(r.automatic_attention.enabled)),
    },
    {
      key: 'attention', header: 'Intervención',
      render: (r) => (
        <div className="space-y-1">
          {r.attention.required
            ? <StatusBadge label="Requiere intervención" colorClass={RED} />
            : <StatusBadge label="OK" colorClass={GREEN} />}
          {r.attention.reasons.length > 0 && (
            <p className="text-xs text-slate-500">{r.attention.reasons.map((x) => ATTENTION_REASONS[x] ?? x).join(', ')}</p>
          )}
          {r.open_incidents.disconnection && <p className="text-xs text-amber-700">Desconexión {OPEN_DISCONNECTION[r.open_incidents.disconnection] ?? r.open_incidents.disconnection}</p>}
          {r.open_incidents.credential_rejections > 0 && (
            <p className="text-xs text-amber-700">{r.open_incidents.credential_rejections} rechazo(s) de credencial</p>
          )}
        </div>
      ),
    },
  ];
  return (
    <div className="space-y-4">
      <FilterBar
        searchValue={search}
        onSearchChange={setSearch}
        searchPlaceholder="Comercio (nombre o ID)…"
        filters={[
          { key: 'status', label: 'Estado del canal', value: params.status ?? '', onChange: (v) => go({ status: v, page: '' }),
            options: [{ label: 'Activos', value: 'active' }, { label: 'Inactivos', value: 'inactive' }] },
          { key: 'origin', label: 'Vinculación', value: params.origin ?? '', onChange: (v) => go({ origin: v, page: '' }),
            options: [{ label: 'Embedded Signup', value: 'embedded_signup' }, { label: 'Asistida', value: 'assisted' }] },
          { key: 'attention', label: 'Intervención', value: params.attention ?? '', onChange: (v) => go({ attention: v, page: '' }),
            options: [{ label: 'Requiere intervención', value: 'required' }, { label: 'Sin problemas', value: 'ok' }] },
        ]}
        actions={<SearchButton onClick={() => go({ search, page: '' })} />}
      />
      <LocalVsMetaNote />
      <DataTable
        columns={columns}
        data={(data?.results ?? []) as (OpsChannelRow & Record<string, unknown>)[]}
        keyExtractor={(r) => r.id}
        error={data === null ? 'No se pudieron cargar las conexiones.' : null}
        emptyTitle="Sin conexiones"
        emptyDescription="No hay canales de WhatsApp con los filtros seleccionados."
      />
      {data && <Footer data={data} noun="canal(es)" go={go} />}
    </div>
  );
}

// ── Altas ────────────────────────────────────────────────────────────────────

function Signups({ data, params, go, search, setSearch, actions }: ListProps<Paged<OpsSignupRow>> & { actions: Actions }) {
  const columns: DataTableColumn<OpsSignupRow>[] = [
    { key: 'business', header: 'Comercio', render: (r) => <BusinessCell business={r.business} /> },
    {
      key: 'status', header: 'Estado',
      render: (r) => (
        <div className="space-y-1">
          {badge(SIGNUP_STATUS, r.status)}
          {r.stalled && <StatusBadge label="Sin progreso" colorClass={AMBER} className="ml-1" />}
        </div>
      ),
    },
    { key: 'mode', header: 'Modalidad', render: (r) => <span className="text-sm">{r.onboarding_mode === 'coexistence' ? 'Coexistence' : r.onboarding_mode === 'cloud_api' ? 'Cloud API' : '—'}</span> },
    {
      key: 'failure', header: 'Falla',
      render: (r) => r.failure_code ? (
        <div className="text-xs">
          <p className="font-mono text-slate-700">{r.failure_code}</p>
          <p className="text-slate-500">paso {r.failed_step ?? '—'}{r.meta_error_code ? ` · Meta ${r.meta_error_code}` : ''}</p>
        </div>
      ) : <span className="text-xs text-slate-400">—</span>,
    },
    { key: 'updated', header: 'Última actividad', render: (r) => <span className="text-sm">{when(r.updated_at)}</span> },
    { key: 'expires', header: 'Vence', render: (r) => <span className="text-sm">{when(r.expires_at)}</span> },
    {
      key: 'actions', header: '',
      render: (r) => actions.canOperate && r.status === 'failed' ? (
        <Button size="sm" variant="outline" onClick={() => actions.open({
          kind: 'resolve', entity: 'whatsapp_embedded_signup', entityId: r.id, business: r.business,
          summary: `Alta fallida (${r.failure_code ?? 'sin código'})`,
        })}>Registrar resolución</Button>
      ) : null,
    },
  ];
  return (
    <div className="space-y-4">
      <FilterBar
        searchValue={search} onSearchChange={setSearch} searchPlaceholder="Comercio (nombre o ID)…"
        filters={[{
          key: 'state', label: 'En curso', value: params.state ?? '', onChange: (v) => go({ state: v, page: '' }),
          options: [
            { label: 'Sin progreso', value: 'stalled' }, { label: 'Fallidas', value: 'failed' },
            { label: 'Terminadas', value: 'terminal' }, { label: 'Todas', value: 'all' },
          ],
        }]}
        actions={<SearchButton onClick={() => go({ search, page: '' })} />}
      />
      <p className="text-xs text-slate-500">
        Reintentar un alta es una acción del comercio (requiere un código nuevo de Meta): desde acá solo se consulta y se
        registra la resolución de las fallidas.
      </p>
      <DataTable
        columns={columns}
        data={(data?.results ?? []) as (OpsSignupRow & Record<string, unknown>)[]}
        keyExtractor={(r) => r.id}
        error={data === null ? 'No se pudieron cargar las altas.' : null}
        emptyTitle="Sin altas"
        emptyDescription="No hay altas de Embedded Signup con los filtros seleccionados."
      />
      {data && <Footer data={data} noun="alta(s)" go={go} />}
    </div>
  );
}

// ── Desconexiones ────────────────────────────────────────────────────────────

function Disconnections({ data, params, go, search, setSearch, actions }: ListProps<Paged<OpsDisconnectionRow>> & { actions: Actions }) {
  const columns: DataTableColumn<OpsDisconnectionRow>[] = [
    { key: 'business', header: 'Comercio', render: (r) => <BusinessCell business={r.business} /> },
    {
      key: 'status', header: 'Estado',
      render: (r) => (
        <div className="space-y-1">
          {badge(DISCONNECTION_STATUS, r.status)}
          {r.escalated_at && <StatusBadge label="Escalada" colorClass={RED} className="ml-1" />}
          {r.no_credential && <p className="text-xs text-red-700">Sin credencial propia</p>}
        </div>
      ),
    },
    {
      key: 'steps', header: 'Efectos',
      render: (r) => (
        <dl className="space-y-0.5 text-xs text-slate-600">
          <div>Webhooks: {WEBHOOK_STEP[r.steps.webhooks] ?? r.steps.webhooks}</div>
          <div>Credencial: {CREDENTIAL_STEP[r.steps.credential] ?? r.steps.credential}</div>
          <div>Permisos en Meta: no revocados</div>
        </dl>
      ),
    },
    {
      key: 'attempts', header: 'Intentos',
      render: (r) => (
        <div className="text-xs">
          <p>{r.attempts} intento(s)</p>
          {r.last_error_code && <p className="font-mono text-slate-500">{r.last_error_code}</p>}
          {r.next_retry_at && <p className="text-slate-500">Próximo: {when(r.next_retry_at)}</p>}
        </div>
      ),
    },
    { key: 'due', header: 'Descarte de credencial', render: (r) => <span className="text-sm">{when(r.credential_discard_due)}</span> },
    {
      key: 'actions', header: '',
      render: (r) => actions.canOperate && (r.operations.retry || r.operations.close) ? (
        <div className="flex flex-wrap gap-2">
          {r.operations.retry && (
            <Button size="sm" variant="outline" onClick={() => actions.open({ kind: 'retry', row: r })}>Reintentar</Button>
          )}
          {r.operations.close && (
            <Button size="sm" variant="outline" onClick={() => actions.open({ kind: 'close', row: r })}>Cerrar como no confirmada</Button>
          )}
        </div>
      ) : null,
    },
  ];
  return (
    <div className="space-y-4">
      <FilterBar
        searchValue={search} onSearchChange={setSearch} searchPlaceholder="Comercio (nombre o ID)…"
        filters={[{
          key: 'state', label: 'Abiertas', value: params.state ?? '', onChange: (v) => go({ state: v, page: '' }),
          options: [
            { label: 'Escaladas', value: 'escalated' }, { label: 'Sin credencial propia', value: 'no_credential' },
            { label: 'Todas', value: 'all' },
          ],
        }]}
        actions={<SearchButton onClick={() => go({ search, page: '' })} />}
      />
      <p className="text-xs text-slate-500">
        Tope técnico provisorio: la credencial de una desconexión sin confirmar se descarta a los 7 días aunque nadie la
        cierre (pendiente de aprobación operativa).
      </p>
      <DataTable
        columns={columns}
        data={(data?.results ?? []) as (OpsDisconnectionRow & Record<string, unknown>)[]}
        keyExtractor={(r) => r.id}
        error={data === null ? 'No se pudieron cargar las desconexiones.' : null}
        emptyTitle="Sin desconexiones"
        emptyDescription="No hay desconexiones con los filtros seleccionados."
      />
      {data && <Footer data={data} noun="desconexión(es)" go={go} />}
    </div>
  );
}

// ── Incidentes de credencial ─────────────────────────────────────────────────

function CredentialIncidents({ data, params, go, search, setSearch, actions }: ListProps<Paged<OpsCredentialIncidentRow>> & { actions: Actions }) {
  const columns: DataTableColumn<OpsCredentialIncidentRow>[] = [
    { key: 'business', header: 'Comercio', render: (r) => <BusinessCell business={r.business} /> },
    {
      key: 'category', header: 'Rechazo',
      render: (r) => (
        <div className="text-sm">
          <p>{r.category === 'token' ? 'Token' : 'Permiso'}</p>
          <p className="font-mono text-xs text-slate-500">Meta {r.meta_code}{r.meta_subcode ? `/${r.meta_subcode}` : ''} · {r.reports_count} reporte(s)</p>
        </div>
      ),
    },
    { key: 'status', header: 'Estado', render: (r) => badge(REJECTION_STATUS, r.status) },
    { key: 'created', header: 'Recibido', render: (r) => <span className="text-sm">{when(r.created_at)}</span> },
    {
      key: 'resolution', header: 'Resolución',
      render: (r) => r.resolution ? (
        <div className="text-xs">
          <p className="font-medium text-slate-700">{OUTCOME_LABEL[r.resolution.outcome ?? ''] ?? r.resolution.outcome}</p>
          <p className="text-slate-500">{r.resolution.recorded_by ?? '—'} · {when(r.resolution.recorded_at)}</p>
        </div>
      ) : actions.canOperate && r.needs_team_review ? (
        <Button size="sm" variant="outline" onClick={() => actions.open({
          kind: 'resolve', entity: 'whatsapp_credential_rejection', entityId: r.id, business: r.business,
          summary: `Rechazo de ${r.category === 'token' ? 'token' : 'permiso'} (Meta ${r.meta_code})`,
        })}>Registrar resolución</Button>
      ) : <span className="text-xs text-slate-400">—</span>,
    },
  ];
  return (
    <div className="space-y-4">
      <FilterBar
        searchValue={search} onSearchChange={setSearch} searchPlaceholder="Comercio (nombre o ID)…"
        filters={[{
          key: 'state', label: 'Abiertos', value: params.state ?? '', onChange: (v) => go({ state: v, page: '' }),
          options: [{ label: 'Para revisión del equipo', value: 'review' }, { label: 'Todos', value: 'all' }],
        }]}
        actions={<SearchButton onClick={() => go({ search, page: '' })} />}
      />
      <p className="text-xs text-slate-500">
        Un rechazo no invalida nada por sí solo: Mi Rubro lo confirma con Meta antes de marcar la autorización como
        inválida. Las credenciales revocadas o vencidas en canales activos aparecen en Conexiones.
      </p>
      <DataTable
        columns={columns}
        data={(data?.results ?? []) as (OpsCredentialIncidentRow & Record<string, unknown>)[]}
        keyExtractor={(r) => r.id}
        error={data === null ? 'No se pudieron cargar los incidentes.' : null}
        emptyTitle="Sin incidentes de credencial"
        emptyDescription="No hay rechazos de credencial con los filtros seleccionados."
      />
      {data && <Footer data={data} noun="incidente(s)" go={go} />}
    </div>
  );
}

// ── Aislamiento ──────────────────────────────────────────────────────────────

const VIOLATION_REASON: Record<string, string> = {
  waba_shared: 'WABA o número compartido entre comercios',
  signup_in_progress: 'Alta en curso sobre una WABA o número de otro comercio',
};

function Isolation({ data, actions }: { data: OpsIsolation | null; actions: Actions }) {
  if (!data) {
    return <p className="rounded-xl border border-red-200 bg-red-50 p-4 text-sm text-red-700">No se pudo cargar el estado de aislamiento.</p>;
  }
  return (
    <div className="space-y-6">
      <SectionCard
        title="Violaciones actuales"
        description={`Regla vigente v${data.rule_version} · evaluada ${when(data.evaluated_at)}`}
        actions={actions.canRunCheck ? (
          <Button size="sm" variant="outline" onClick={() => actions.open({ kind: 'check' })}>Ejecutar chequeo</Button>
        ) : undefined}
      >
        {data.violations.length === 0 ? (
          <p className="flex items-center gap-2 text-sm text-emerald-700"><ShieldCheck className="h-4 w-4" /> Sin violaciones de aislamiento.</p>
        ) : (
          <ul className="space-y-2">
            {data.violations.map((v, i) => (
              <li key={i} className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-800">
                <p className="font-medium">{VIOLATION_REASON[v.reason] ?? v.reason}</p>
                <p className="mt-1 text-xs">
                  {v.business?.name ?? '—'} (ID {v.business?.id}) ↔ {v.other_business?.name ?? '—'} (ID {v.other_business?.id})
                </p>
                <p className="mt-1 font-mono text-[11px] opacity-70">
                  {v.channel_id ? `canal ${v.channel_id}` : ''}{v.other_channel_id ? ` · canal ${v.other_channel_id}` : ''}{v.signup_id ? ` · alta ${v.signup_id}` : ''}
                </p>
              </li>
            ))}
          </ul>
        )}
        <p className="mt-4 text-xs text-slate-500">
          Último chequeo programado: {data.heartbeats?.scheduled?.ran_at ? when(data.heartbeats.scheduled.ran_at) : 'nunca registrado'}
          {data.heartbeats?.manual?.ran_at ? ` · último manual: ${when(data.heartbeats.manual.ran_at)} (${data.heartbeats.manual.requested_by ?? '—'})` : ''}.
          Una corrida manual no reemplaza a la tarea diaria.
          La resolución es manual y sigue el runbook: nunca con SQL directo.
        </p>
      </SectionCard>
      <SectionCard title="Detecciones recientes" description="Evidencia del chequeo diario (solo ids y motivos).">
        {data.recent_detections.length === 0 ? (
          <p className="text-sm text-slate-500">Sin detecciones registradas.</p>
        ) : (
          <ul className="divide-y divide-slate-100">
            {data.recent_detections.map((d) => (
              <li key={d.audit_id} className="flex flex-wrap items-center justify-between gap-3 py-3 text-sm">
                <div>
                  <p className="font-medium text-slate-800">{d.violations ?? 0} violación(es) · {when(d.detected_at)}</p>
                  {d.resolution && (
                    <p className="text-xs text-slate-500">
                      {OUTCOME_LABEL[d.resolution.outcome ?? ''] ?? d.resolution.outcome} · {d.resolution.recorded_by ?? '—'}
                    </p>
                  )}
                </div>
                {!d.resolution && actions.canOperate && (
                  <Button size="sm" variant="outline" onClick={() => actions.open({
                    kind: 'resolve', entity: 'waba_isolation_violation', entityId: String(d.audit_id), business: null,
                    summary: `Detección de aislamiento del ${when(d.detected_at)}`,
                  })}>Registrar resolución</Button>
                )}
              </li>
            ))}
          </ul>
        )}
      </SectionCard>
    </div>
  );
}

// ── Solicitudes de eliminación ───────────────────────────────────────────────

function DeletionRequests({ data, params, go }: { data: OpsDeletionPage | null; params: Record<string, string>; go: ListProps<unknown>['go'] }) {
  const columns: DataTableColumn<OpsDeletionRow>[] = [
    { key: 'code', header: 'Código', render: (r) => <span className="font-mono text-sm">{r.confirmation_code}</span> },
    { key: 'status', header: 'Estado', render: (r) => badge(DELETION_STATUS, r.status) },
    { key: 'identification', header: 'Solicitante', render: (r) => <span className="text-sm">{r.identification === 'identified' ? 'Identificado' : r.identification === 'unidentifiable' ? 'No identificable automáticamente' : 'Sin evaluar'}</span> },
    {
      key: 'received', header: 'Recibida',
      render: (r) => (
        <div className="text-sm">
          <p>{when(r.received_at)}</p>
          {r.days_open !== null && <p className={cn('text-xs', r.overdue ? 'text-red-700' : 'text-slate-500')}>{r.days_open} día(s) abierta</p>}
        </div>
      ),
    },
    { key: 'reviewed', header: 'Revisión', render: (r) => <span className="text-sm">{r.reviewed_at ? `${when(r.reviewed_at)} · ${r.reviewed_by ?? '—'}` : '—'}</span> },
    {
      key: 'privacy', header: 'Procedimiento',
      render: (r) => <span className="text-sm">{r.privacy_request_id ? 'Solicitud registrada' : 'Sin solicitud'}</span>,
    },
  ];
  return (
    <div className="space-y-4">
      <div>
        <h2 className="text-base font-semibold text-slate-900">Avisos de Meta (callback de Facebook)</h2>
        <p className="text-sm text-slate-500">
          Registro de los avisos recibidos. Un aviso no identifica por sí solo a un contacto ni a un comercio: se gestiona
          registrando una solicitud de privacidad. Resolver su alcance no cambia el estado de este aviso ni declara el
          cumplimiento ante Meta: eso queda pendiente de validar el procedimiento.
        </p>
      </div>
      <FilterBar filters={[{
        key: 'state', label: 'Abiertas', value: params.state ?? '', onChange: (v) => go({ state: v, page: '' }),
        options: [{ label: 'Todas', value: 'all' }],
      }]} />
      <DataTable
        columns={columns}
        data={(data?.results ?? []) as (OpsDeletionRow & Record<string, unknown>)[]}
        keyExtractor={(r) => r.id}
        error={data === null ? 'No se pudieron cargar las solicitudes.' : null}
        emptyTitle="Sin solicitudes"
        emptyDescription="No hay solicitudes de eliminación con los filtros seleccionados."
      />
      {data && <Footer data={data} noun="solicitud(es)" go={go} />}
    </div>
  );
}

// ── Auditoría ────────────────────────────────────────────────────────────────

function Audit({ data, params, go, search, setSearch }: ListProps<OpsAuditPage>) {
  const columns: DataTableColumn<OpsAuditRow>[] = [
    { key: 'when', header: 'Fecha', render: (r) => <span className="whitespace-nowrap text-sm">{when(r.created_at)}</span> },
    { key: 'action', header: 'Acción', render: (r) => <span className="font-mono text-xs">{r.action}</span> },
    { key: 'actor', header: 'Actor', render: (r) => <span className="text-sm">{r.actor ?? (r.actor_type === 'SYSTEM' ? 'Sistema' : '—')}</span> },
    { key: 'business', header: 'Comercio', render: (r) => <BusinessCell business={r.business} /> },
    {
      key: 'details', header: 'Detalle',
      render: (r) => (
        <div className="max-w-md text-xs text-slate-600">
          <p className="font-mono text-slate-400">{r.entity_type}{r.entity_id ? ` · ${r.entity_id}` : ''}</p>
          {Object.entries(r.details).map(([key, value]) => (
            <p key={key}><span className="text-slate-400">{key}:</span> {String(value)}</p>
          ))}
        </div>
      ),
    },
  ];
  return (
    <div className="space-y-4">
      <FilterBar
        searchValue={search} onSearchChange={setSearch} searchPlaceholder="Comercio (nombre o ID)…"
        filters={[{
          key: 'action', label: 'Todas las acciones', value: params.action ?? '', onChange: (v) => go({ action: v, page: '' }),
          options: (data?.actions ?? []).map((a) => ({ label: a.replace(/^WHATSAPP_/, '').toLowerCase().replace(/_/g, ' '), value: a })),
        }]}
        actions={<SearchButton onClick={() => go({ search, page: '' })} />}
      />
      <p className="text-xs text-slate-500">Acciones WHATSAPP_*. Solo se muestran claves de detalle sin datos de contacto ni identificadores de Meta.</p>
      <DataTable
        columns={columns}
        data={(data?.results ?? []) as (OpsAuditRow & Record<string, unknown>)[]}
        keyExtractor={(r) => r.id}
        error={data === null ? 'No se pudo cargar la auditoría.' : null}
        emptyTitle="Sin registros"
        emptyDescription="No hay registros de auditoría con los filtros seleccionados."
      />
      {data && <Footer data={data} noun="registro(s)" go={go} />}
    </div>
  );
}
