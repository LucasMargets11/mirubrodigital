import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const apiPost = vi.fn();
const apiGet = vi.fn();
vi.mock('@/lib/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/client')>()),
  apiPost: (...args: unknown[]) => apiPost(...args),
  apiGet: (...args: unknown[]) => apiGet(...args),
}));

import { PrivacyRequestsPanel } from '../privacy-requests-panel';
import { ApiError } from '@/lib/api/client';
import type { PrivacyDetail, PrivacyPage, PrivacyRow } from '@/lib/admin/whatsapp';

// Datos ficticios: comercio, contacto y usuarios inventados.
const OPS_NONE = {
  identity: false, dry_run: false, approve: false, execute: false, close: false, add_contact_request: false, resolve_meta: false,
};

const ROW: PrivacyRow = {
  id: 'p1', kind: 'contact_data_deletion', status: 'partially_completed', requester_type: 'contact', received_via: 'email',
  business: { id: 7, name: 'Consultorio Ficticio' }, parent_id: null, meta_request_code: null, subject_masked: '•••• 4321',
  identity: { status: 'verified', method: 'contact_identity_document_reviewed', authority: 'data_subject', reviewed_at: '2026-12-20T10:00:00Z', reviewed_by: 'sa@example.test' },
  last_error_code: 'agent_timeout', needs_intervention: true, created_at: '2026-12-20T09:00:00Z', updated_at: '2026-12-20T11:00:00Z',
  completed_at: null, closed_reason: null, operations: { ...OPS_NONE, execute: true },
};

const DETAIL: PrivacyDetail = {
  ...ROW,
  identity_evidence_reference: 'TICKET-123', owner_membership_verified: false, children: [], children_summary: null,
  dry_run: {
    scope: {}, cutoff_at: '2026-12-20T10:30:00Z',
    mirubro: { categories: { leads: 1, agent_messages: 4 } },
    agent: { status: 'scanned', categories: { conversations: 1, messages: 4 }, newer_than_cutoff: 0 },
    dependencies: [{ category: 'audit_log', module: 'accounts', action: 'preserved' }],
    impediments: [], not_covered: ['meta_whatsapp', 'ai_provider', 'database_backups', 'operational_logs'],
    total_records: 10, agent_total_known: true,
  },
  dry_run_fingerprint: 'abcdef0123456789', dry_run_at: '2026-12-20T10:30:00Z', dry_run_by: 'sa@example.test',
  approved_fingerprint: 'abcdef0123456789', approved_at: '2026-12-20T10:35:00Z', approved_by: 'sa@example.test',
  execution: {
    agent: { status: 'failed', code: 'agent_timeout', retryable: true },
    mirubro: { status: 'done', counts: { leads: 1 }, at: '2026-12-20T10:40:00Z' },
  },
  execution_attempts: 1, execution_started_at: '2026-12-20T10:40:00Z', execution_lease_until: null,
  executed_by: 'sa@example.test',
  verification: {
    mirubro: { remaining: { leads: 0 }, clean: true },
    agent: { status: 'error', code: 'agent_timeout', clean: false },
    checked_at: '2026-12-20T10:41:00Z',
  },
  verified_at: null, execution_enabled: false, remote_enabled: true,
};

const page = (rows: PrivacyRow[], extra: Partial<PrivacyPage> = {}): PrivacyPage => ({
  contract_version: 1, evaluated_at: '2026-12-21T12:00:00Z', results: rows, total: rows.length, page: 1, page_size: 25,
  total_pages: 1, execution_enabled: false, remote_enabled: false, ...extra,
});

function renderPanel(props: Partial<Parameters<typeof PrivacyRequestsPanel>[0]> = {}) {
  const onDone = vi.fn();
  render(<PrivacyRequestsPanel data={page([ROW])} params={{}} go={vi.fn()} canOperate onDone={onDone} {...props} />);
  return { onDone };
}

describe('PrivacyRequestsPanel — PROD-14 PR 4.2', () => {
  beforeEach(() => {
    apiPost.mockReset();
    apiGet.mockReset();
  });

  it('lista estado, alcance enmascarado e intervención sin mostrar el teléfono', () => {
    renderPanel();
    expect(screen.getByText('Contacto •••• 4321')).toBeInTheDocument();
    expect(screen.getByText('Parcial: requiere intervención')).toBeInTheDocument();
    expect(screen.getAllByText('Requiere intervención').length).toBeGreaterThan(0);
    expect(document.body.textContent).not.toMatch(/\+?54911/);
  });

  it('operations consulta el detalle pero no ve operaciones', async () => {
    apiGet.mockResolvedValue({ request: DETAIL });
    renderPanel({ canOperate: false });
    expect(screen.queryByRole('button', { name: 'Registrar solicitud' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Ver detalle' }));
    expect(await screen.findByText(/solo lectura: las operaciones son exclusivas de superadmin/i)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /ejecución/i })).not.toBeInTheDocument();
  });

  it('una ejecución parcial no se presenta como completada y muestra la evidencia por sistema', async () => {
    apiGet.mockResolvedValue({ request: DETAIL });
    renderPanel();
    fireEvent.click(screen.getByRole('button', { name: 'Ver detalle' }));
    expect(await screen.findByText(/no se declara completada hasta que ambos sistemas verifiquen cero/i)).toBeInTheDocument();
    expect(screen.getByText(/sistema del bot: no verificado/i)).toBeInTheDocument();
    expect(screen.getByText(/proveedor de ia: lo enviado al modelo/i)).toBeInTheDocument();
    expect(screen.getByText('TICKET-123')).toBeInTheDocument();
  });

  it('con la bandera apagada el reintento queda deshabilitado y explicado', async () => {
    apiGet.mockResolvedValue({ request: DETAIL });
    renderPanel();
    fireEvent.click(screen.getByRole('button', { name: 'Ver detalle' }));
    const retry = await screen.findByRole('button', { name: 'Reintentar ejecución' });
    expect(retry).toBeDisabled();
    expect(screen.getByText(/bandera del servidor apagada/i)).toBeInTheDocument();
    expect(apiPost).not.toHaveBeenCalled();
  });

  it('la ejecución exige confirmación y escribir ELIMINAR antes de llamar al backend', async () => {
    apiGet.mockResolvedValue({ request: { ...DETAIL, execution_enabled: true } });
    apiPost.mockResolvedValue({ request: { ...DETAIL, execution_enabled: true, status: 'partially_completed' } });
    renderPanel();
    fireEvent.click(screen.getByRole('button', { name: 'Ver detalle' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Reintentar ejecución' }));
    const submit = screen.getByRole('button', { name: 'Ejecutar eliminación definitiva' });
    fireEvent.click(submit);
    expect(await screen.findByText(/confirmá que entendés/i)).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText(/entiendo el efecto/i));
    fireEvent.click(submit);
    expect(await screen.findByText(/escribí ELIMINAR para confirmar\./i)).toBeInTheDocument();
    expect(apiPost).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText(/escribí ELIMINAR para confirmar/i), { target: { value: 'ELIMINAR' } });
    fireEvent.click(submit);
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(
      '/api/v1/platform-admin/whatsapp/privacy-requests/p1/execute/',
      { fingerprint: 'abcdef0123456789', confirm: true },
    ));
  });

  it('la revisión de identidad envía el teléfono una sola vez y traduce el rechazo del backend', async () => {
    const fresh: PrivacyDetail = {
      ...DETAIL, status: 'received', subject_masked: null, business: null, last_error_code: null, needs_intervention: false,
      identity: { status: 'unverified', method: null, authority: null, reviewed_at: null, reviewed_by: null },
      dry_run: null, execution: null, verification: null, approved_at: null, operations: { ...OPS_NONE, identity: true, close: true },
    };
    apiGet.mockResolvedValue({ request: fresh });
    apiPost.mockRejectedValue(new ApiError('bad', 400, { code: 'invalid_reference' }));
    renderPanel({ data: page([{ ...ROW, status: 'received' }]) });
    fireEvent.click(screen.getByRole('button', { name: 'Ver detalle' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Revisar identidad' }));
    fireEvent.change(screen.getByLabelText(/referencia de la evidencia/i), { target: { value: 'nombre apellido' } });
    fireEvent.change(screen.getByLabelText('ID del comercio'), { target: { value: '7' } });
    fireEvent.change(screen.getByLabelText(/número del contacto/i), { target: { value: '+5491100000000' } });
    fireEvent.click(screen.getByLabelText(/entiendo el efecto/i));
    fireEvent.click(screen.getByRole('button', { name: 'Registrar revisión' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(
      '/api/v1/platform-admin/whatsapp/privacy-requests/p1/identity/',
      expect.objectContaining({ decision: 'verified', business_id: 7, phone_e164: '+5491100000000', confirm: true }),
    ));
    expect(await screen.findByText(/referencia inválida/i)).toBeInTheDocument();
  });

  it('una eliminación verificada separa lo borrado de lo conservado y lo que queda fuera', async () => {
    const done: PrivacyDetail = {
      ...DETAIL, status: 'completed', last_error_code: null, needs_intervention: false, completed_at: '2026-12-20T10:42:00Z',
      operations: OPS_NONE,
      verification: {
        mirubro: { remaining: { leads: 0 }, clean: true },
        agent: { status: 'scanned', categories: { messages: 0 }, clean: true },
        checked_at: '2026-12-20T10:41:00Z',
        result: {
          scope: 'receptionist_ai_only', verified_deleted: ['mirubro_receptionist_data', 'agent_data'],
          preserved_in_other_modules: [{ category: 'linked_customers', module: 'customers', count: 1, action: 'preserved' }],
          outside_direct_control: ['meta_whatsapp', 'ai_provider'], backups_pending_expiry: ['database_backups'],
          additional_review: ['operational_logs', 'audit_log_evidence'], all_personal_data_deleted: false,
        },
      },
    };
    apiGet.mockResolvedValue({ request: done });
    renderPanel({ data: page([{ ...ROW, status: 'completed' }]) });
    fireEvent.click(screen.getByRole('button', { name: 'Ver detalle' }));
    expect(await screen.findByText(/no equivale a «todos los datos personales eliminados»/i)).toBeInTheDocument();
    expect(screen.getAllByText('Eliminación verificada (Recepcionista IA)').length).toBeGreaterThan(0);
    expect(screen.getByText(/clientes vinculados: se conservan/i)).toBeInTheDocument();
    expect(screen.getByText(/fuera del control directo de mi rubro/i)).toBeInTheDocument();
    expect(screen.getByText(/copias de seguridad \(se eliminan al vencer\)/i)).toBeInTheDocument();
    expect(screen.queryByText(/no se declara completada/i)).not.toBeInTheDocument();
  });

  it('un aviso de Meta se resuelve aparte, con alcance revisado, y nunca declara cumplimiento', async () => {
    const meta: PrivacyDetail = {
      ...DETAIL, kind: 'meta_data_deletion', status: 'identity_verified', subject_masked: null, business: null,
      requester_type: 'meta_user', last_error_code: null, needs_intervention: false, dry_run: null, execution: null,
      verification: null, approved_at: null,
      children: [{ id: 'c1', status: 'completed', business: { id: 7, name: 'Consultorio Ficticio' }, last_error_code: null }],
      children_summary: { total: 1, by_status: { completed: 1 }, open: 0, partial_errors: 0 },
      operations: { ...OPS_NONE, resolve_meta: true, close: true },
    };
    apiGet.mockResolvedValue({ request: meta });
    apiPost.mockResolvedValue({ request: { ...meta, status: 'scope_resolved', operations: OPS_NONE } });
    renderPanel({ data: page([{ ...ROW, kind: 'meta_data_deletion', status: 'identity_verified' }]) });
    fireEvent.click(screen.getByRole('button', { name: 'Ver detalle' }));
    expect(await screen.findByText(/que una asociada termine no resuelve el aviso/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Rechazar' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Resolver alcance' }));
    expect(screen.getAllByText(/no declara el cumplimiento ante meta/i).length).toBeGreaterThan(0);
    fireEvent.click(screen.getByLabelText(/entiendo el efecto/i));
    const submit = screen.getAllByRole('button', { name: 'Resolver alcance' }).at(-1)!;
    fireEvent.click(submit);
    expect(await screen.findByText(/confirmá que se revisó el alcance completo/i)).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText(/se revisó el alcance completo/i));
    fireEvent.change(screen.getByLabelText(/referencia de la revisión/i), { target: { value: 'REVIEW-77' } });
    fireEvent.click(submit);
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(
      '/api/v1/platform-admin/whatsapp/privacy-requests/p1/resolve-meta/',
      { scope_review: 'children_complete', platform_data: 'no_platform_records', reference: 'REVIEW-77', confirm: true },
    ));
  });
});
