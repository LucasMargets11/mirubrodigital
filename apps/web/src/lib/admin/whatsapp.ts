/**
 * PROD-14 PR 4.1 — Platform Admin › WhatsApp: contrato del backend
 * (`apps/leads/whatsapp_operations_views.py`) y llamadas.
 *
 * Las lecturas corren del lado del servidor (`serverApiFetch`); las
 * operaciones, desde el navegador (`apiPost`). Ninguna respuesta trae tokens,
 * PIN, códigos de Meta ni contenido de conversaciones; el número llega
 * enmascarado.
 */
import { apiGet, apiPost } from '@/lib/api/client';

export type WhatsAppOpsTab =
  | 'resumen'
  | 'conexiones'
  | 'altas'
  | 'desconexiones'
  | 'credenciales'
  | 'aislamiento'
  | 'eliminacion'
  | 'auditoria';

export const WHATSAPP_OPS_TABS: { value: WhatsAppOpsTab; label: string }[] = [
  { value: 'resumen', label: 'Resumen' },
  { value: 'conexiones', label: 'Conexiones' },
  { value: 'altas', label: 'Altas' },
  { value: 'desconexiones', label: 'Desconexiones' },
  { value: 'credenciales', label: 'Credenciales' },
  { value: 'aislamiento', label: 'Aislamiento' },
  { value: 'eliminacion', label: 'Eliminación de datos' },
  { value: 'auditoria', label: 'Auditoría' },
];

export type BusinessRef = { id: number; name: string } | null;

/** Cierre PR 4.1: cuánto se evaluó realmente (cota MAX_EVALUATED_CHANNELS). */
export type OpsEvaluation = { complete: boolean; evaluated: number; total: number; limit: number };

export type Paged<T> = {
  contract_version: number;
  evaluated_at: string;
  truncated?: boolean;
  evaluation?: OpsEvaluation;
  results: T[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
};

export type OpsFinding = { severity: 'critical' | 'warning' | 'commercial'; key: string; message: string };

export type IsolationCheck = {
  ran_at: string | null;
  violations: number | null;
  trigger: 'scheduled' | 'manual' | null;
  requested_by: string | null;
} | null;

/** Latidos separados: una corrida manual nunca cuenta como la tarea programada. */
export type IsolationHeartbeats = {
  scheduled: IsolationCheck;
  manual: IsolationCheck;
  monitoring_started_at: string | null;
  reference: 'last_scheduled' | 'monitoring_start' | 'unverifiable';
};

export type WhatsAppOpsOverview = {
  contract_version: number;
  evaluated_at: string;
  kpis: {
    active_channels: number;
    active_embedded_signup: number;
    active_assisted: number;
    active_unclassified: number;
    businesses_with_channel: number;
    signups_open: number;
    signups_failed_24h: number;
    disconnections_open: number;
    disconnections_escalated: number;
    credential_incidents_open: number;
    isolation_violations: number;
    deletion_requests_open: number;
  };
  findings: OpsFinding[];
  last_isolation_check: IsolationCheck;
  isolation_heartbeats: IsolationHeartbeats;
  evaluation: OpsEvaluation;
  alerts_enabled: boolean;
  external_verification: { performed: boolean; meta_connectivity: string; detail: string };
};

export type OpsChannelRow = {
  id: string;
  business: BusinessRef;
  is_active: boolean;
  created_at: string | null;
  deactivated_at: string | null;
  waba_id: string | null;
  phone_number_id: string;
  display_phone_masked: string | null;
  link: { origin: 'embedded_signup' | 'assisted'; onboarding_mode: 'cloud_api' | 'coexistence' | null };
  local: {
    status: string;
    authorization: { kind: string | null; status: string | null; expired: boolean | null; expires_at: string | null } | null;
    agent_instance_enabled: boolean;
    credential_refusals: { last_refused_at: string | null; code: string | null } | null;
  };
  meta: {
    status: 'valid' | 'missing' | 'invalidated' | 'rejected';
    observed_at: string | null;
    code: string | null;
    operation: string | null;
    quality_rating: string | null;
    code_verification_status: string | null;
  };
  webhook: { subscription_observed: boolean | null; observed_at: string | null };
  automatic_attention: { enabled: boolean | null };
  attention: { required: boolean; reasons: string[] };
  open_incidents: { credential_rejections: number; disconnection: string | null };
};

export type OpsSignupRow = {
  id: string;
  business: BusinessRef;
  status: string;
  stalled: boolean;
  onboarding_mode: string | null;
  declared_event: string | null;
  verified_waba_id: string | null;
  registration: string | null;
  registration_attempts: number;
  failed_step: string | null;
  failure_code: string | null;
  meta_error_code: string | null;
  retryable: boolean;
  cancel_step: string | null;
  channel_id: string | null;
  created_at: string | null;
  updated_at: string | null;
  expires_at: string | null;
  completed_at: string | null;
};

export type OpsDisconnectionRow = {
  id: string;
  business: BusinessRef;
  channel_id: string;
  status: 'in_progress' | 'action_required' | 'completed';
  webhook: string;
  steps: { local: string; webhooks: string; meta_permissions: string; credential: string };
  attempts: number;
  last_error_code: string | null;
  escalated_at: string | null;
  next_retry_at: string | null;
  created_at: string | null;
  completed_at: string | null;
  credential_discard_due: string | null;
  no_credential: boolean;
  operations: { retry: boolean; close: boolean };
};

export type IncidentResolution = {
  outcome: string | null;
  note: string | null;
  note_restricted?: boolean;
  recorded_at: string | null;
  recorded_by: string | null;
} | null;

export type OpsCredentialIncidentRow = {
  id: string;
  business: BusinessRef;
  channel_id: string;
  category: 'token' | 'permission';
  meta_code: number;
  meta_subcode: number | null;
  status: string;
  reports_count: number;
  attempts: number;
  last_error_code: string | null;
  next_check_at: string | null;
  created_at: string | null;
  resolved_at: string | null;
  needs_team_review: boolean;
  resolution: IncidentResolution;
};

export type OpsIsolation = {
  contract_version: number;
  evaluated_at: string;
  rule_version: number;
  violations: {
    reason: string;
    channel_id: string | null;
    other_channel_id: string | null;
    signup_id: string | null;
    business: BusinessRef;
    other_business: BusinessRef;
  }[];
  last_check: IsolationCheck;
  heartbeats: IsolationHeartbeats;
  recent_detections: { audit_id: number; detected_at: string | null; violations: number | null; resolution: IncidentResolution }[];
};

export type OpsDeletionRow = {
  id: string;
  /** Enmascarado (••••XXXX) salvo para superadmin. */
  confirmation_code: string;
  confirmation_code_masked: boolean;
  status: string;
  identification: string;
  requests_count: number;
  /** PR 4.2: solicitud de privacidad que gestiona este aviso de Meta, si existe. */
  privacy_request_id?: string | null;
  received_at: string | null;
  days_open: number | null;
  overdue: boolean;
  reviewed_at: string | null;
  reviewed_by: string | null;
};

export type OpsAuditRow = {
  id: number;
  action: string;
  actor: string | null;
  actor_type: string;
  business: BusinessRef;
  entity_type: string;
  entity_id: string;
  created_at: string | null;
  details: Record<string, string | number | boolean | null>;
};

export type OpsAuditPage = Paged<OpsAuditRow> & { actions: string[] };
export type OpsDeletionPage = Paged<OpsDeletionRow> & { effective_deletion_available: boolean };

export type OpsResolutionOutcome = 'resolved_manually' | 'no_action_required' | 'escalated_externally';
export type OpsIncidentEntity = 'whatsapp_credential_rejection' | 'whatsapp_embedded_signup' | 'waba_isolation_violation';

const BASE = '/api/v1/platform-admin/whatsapp';

/** Reintento manual de la limpieza remota (superadmin). */
export function retryWhatsAppDisconnection(id: string, reason: string) {
  return apiPost<{ outcome: string }>(`${BASE}/disconnections/${encodeURIComponent(id)}/retry/`, { reason, confirm: true });
}

/** Cierre manual como no confirmada (superadmin): descarta la credencial propia, no revoca nada en Meta. */
export function closeWhatsAppDisconnection(id: string, reason: string) {
  return apiPost<{ outcome: string }>(`${BASE}/disconnections/${encodeURIComponent(id)}/close/`, { reason, confirm: true });
}

/** Registra la resolución manual de un incidente (solo auditoría; no cambia su estado). */
export function recordWhatsAppIncidentResolution(body: {
  entity_type: OpsIncidentEntity;
  entity_id: string;
  outcome: OpsResolutionOutcome;
  note: string;
}) {
  return apiPost<{ recorded: boolean }>(`${BASE}/incidents/resolution/`, { ...body, confirm: true });
}

/** Ejecuta ahora el chequeo detectivo de aislamiento (superadmin u operations). */
export function runWhatsAppIsolationCheck() {
  return apiPost<OpsIsolation>(`${BASE}/isolation/check/`, { confirm: true });
}

// ── PR 4.2: solicitudes de privacidad (procedimiento de eliminación) ────────

export type PrivacyKind = 'meta_data_deletion' | 'contact_data_deletion' | 'receptionist_data_deletion';
export type PrivacyStatus =
  | 'received' | 'review_pending' | 'identity_verified' | 'dry_run_ready' | 'approved' | 'executing'
  | 'partially_completed' | 'completed' | 'rejected' | 'closed_no_data' | 'scope_resolved';

export type PrivacyOperations = {
  identity: boolean;
  dry_run: boolean;
  approve: boolean;
  execute: boolean;
  close: boolean;
  add_contact_request: boolean;
  /** Solo avisos de Meta: resolver el alcance (nunca declara cumplimiento ante Meta). */
  resolve_meta: boolean;
};

export type PrivacyRow = {
  id: string;
  kind: PrivacyKind;
  status: PrivacyStatus;
  requester_type: string;
  received_via: string;
  business: BusinessRef;
  parent_id: string | null;
  /** Enmascarado (••••XXXX) salvo para superadmin. */
  meta_request_code: string | null;
  /** Solo «•••• 1234»: el teléfono nunca llega al navegador. */
  subject_masked: string | null;
  identity: {
    status: 'unverified' | 'verified' | 'insufficient';
    method: string | null;
    authority: string | null;
    reviewed_at: string | null;
    reviewed_by: string | null;
  };
  last_error_code: string | null;
  needs_intervention: boolean;
  created_at: string | null;
  updated_at: string | null;
  completed_at: string | null;
  closed_reason: string | null;
  operations: PrivacyOperations;
};

export type PrivacyIssue = { code: string; count?: number; detail?: string | null };
export type PrivacyDependency = { category: string; module?: string; count?: number; action: string };
export type PrivacyAgentScan = {
  status: 'scanned' | 'not_checked' | 'error';
  code?: string | null;
  categories?: Record<string, number>;
  newer_than_cutoff?: number;
};

export type PrivacyDryRun = {
  scope: Record<string, unknown>;
  cutoff_at: string;
  mirubro: { categories: Record<string, number> };
  agent: PrivacyAgentScan;
  dependencies: PrivacyDependency[];
  impediments: PrivacyIssue[];
  not_covered: string[];
  total_records: number;
  agent_total_known: boolean;
};

export type PrivacyStep = { status: 'done' | 'failed'; code?: string; retryable?: boolean; counts?: Record<string, number>; at?: string; result?: string };

export type PrivacyDetail = PrivacyRow & {
  identity_evidence_reference: string | null;
  owner_membership_verified: boolean;
  children: { id: string; status: PrivacyStatus; business: BusinessRef; last_error_code: string | null }[];
  children_summary: PrivacyChildrenSummary | null;
  dry_run: PrivacyDryRun | null;
  dry_run_fingerprint: string | null;
  dry_run_at: string | null;
  dry_run_by: string | null;
  approved_fingerprint: string | null;
  approved_at: string | null;
  approved_by: string | null;
  execution: { agent?: PrivacyStep; mirubro?: PrivacyStep; history?: Record<string, unknown>[] } | null;
  execution_attempts: number;
  execution_started_at: string | null;
  execution_lease_until: string | null;
  executed_by: string | null;
  verification: {
    mirubro?: { remaining: Record<string, number>; clean: boolean };
    agent?: PrivacyAgentScan & { clean: boolean };
    checked_at?: string;
    /** C y D completadas: qué se verificó y qué queda fuera. */
    result?: PrivacyResult;
    /** B resuelta. */
    children?: PrivacyChildrenSummary;
    platform_data?: string;
    reference?: string;
    meta_compliance?: string;
    meta_public_status_changed?: boolean;
  } | null;
  verified_at: string | null;
  execution_enabled: boolean;
  remote_enabled: boolean;
};

export type PrivacyChildrenSummary = { total: number; by_status: Record<string, number>; open: number; partial_errors: number };
export type PrivacyResult = {
  scope: 'receptionist_ai_only';
  verified_deleted: string[];
  preserved_in_other_modules: PrivacyDependency[];
  outside_direct_control: string[];
  backups_pending_expiry: string[];
  additional_review: string[];
  all_personal_data_deleted: false;
};

export type PrivacyPage = Paged<PrivacyRow> & { execution_enabled: boolean; remote_enabled: boolean };

const PRIVACY = `${BASE}/privacy-requests`;
const pid = (id: string) => `${PRIVACY}/${encodeURIComponent(id)}`;

/** Detalle (superadmin u operations). */
export function getPrivacyRequest(id: string) {
  return apiGet<{ request: PrivacyDetail }>(`${pid(id)}/`);
}

/** Registrar una solicitud (superadmin). */
export function createPrivacyRequest(body: {
  kind: PrivacyKind; received_via: string; requester_type: string; meta_request_code?: string; parent_id?: string;
}) {
  return apiPost<{ request: PrivacyDetail }>(`${PRIVACY}/`, { ...body, confirm: true });
}

/** Revisión de identidad y autoridad (superadmin). El teléfono viaja una sola vez y no se devuelve. */
export function reviewPrivacyIdentity(id: string, body: {
  decision: 'verified' | 'insufficient'; method: string; authority: string; reference: string;
  business_id?: number; phone_e164?: string; owner_user_id?: number;
}) {
  return apiPost<{ request: PrivacyDetail }>(`${pid(id)}/identity/`, { ...body, confirm: true });
}

/** Simulación: no modifica datos (superadmin). */
export function runPrivacyDryRun(id: string) {
  return apiPost<{ request: PrivacyDetail }>(`${pid(id)}/dry-run/`, { confirm: true });
}

/** Aprobación ligada a la huella de la simulación (superadmin). */
export function approvePrivacyRequest(id: string, fingerprint: string) {
  return apiPost<{ request: PrivacyDetail }>(`${pid(id)}/approve/`, { fingerprint, confirm: true });
}

/** Ejecución o reintento (superadmin; bandera apagada ⇒ 403 execution_disabled). */
export function executePrivacyRequest(id: string, fingerprint: string) {
  return apiPost<{ request: PrivacyDetail }>(`${pid(id)}/execute/`, { fingerprint, confirm: true });
}

/** Rechazo o cierre sin datos (superadmin). */
export function closePrivacyRequest(id: string, outcome: 'rejected' | 'closed_no_data', reason: string) {
  return apiPost<{ request: PrivacyDetail }>(`${pid(id)}/close/`, { outcome, reason, confirm: true });
}

/** Solo superadmin. Resuelve un aviso de Meta: alcance revisado e hijas cerradas; no declara cumplimiento. */
export function resolveMetaPrivacyRequest(id: string, body: {
  scope_review: 'children_complete'; platform_data: 'no_platform_records' | 'platform_records_reviewed'; reference: string;
}) {
  return apiPost<{ request: PrivacyDetail }>(`${pid(id)}/resolve-meta/`, { ...body, confirm: true });
}
