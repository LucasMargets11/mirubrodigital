import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const push = vi.fn();
const refresh = vi.fn();
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push, refresh, replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

vi.mock('next/link', () => ({
  __esModule: true,
  default: ({ href, children, ...props }: any) => (
    <a href={typeof href === 'string' ? href : href?.pathname} {...props}>{children}</a>
  ),
}));

const apiPost = vi.fn();
vi.mock('@/lib/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/client')>()),
  apiPost: (...args: unknown[]) => apiPost(...args),
}));

import { WhatsAppOpsContent } from '../whatsapp-ops-content';
import { ApiError } from '@/lib/api/client';
import type {
  OpsChannelRow,
  OpsDisconnectionRow,
  Paged,
  WhatsAppOpsOverview,
} from '@/lib/admin/whatsapp';

const page = <T,>(results: T[]): Paged<T> => ({
  contract_version: 1, evaluated_at: '2026-12-21T12:00:00Z', results,
  total: results.length, page: 1, page_size: 25, total_pages: 1,
});

const OVERVIEW: WhatsAppOpsOverview = {
  contract_version: 1,
  evaluated_at: '2026-12-21T12:00:00Z',
  kpis: {
    active_channels: 2, active_embedded_signup: 1, active_assisted: 1, active_unclassified: 0, businesses_with_channel: 2,
    signups_open: 0, signups_failed_24h: 0, disconnections_open: 1, disconnections_escalated: 1,
    credential_incidents_open: 0, isolation_violations: 1, deletion_requests_open: 0,
  },
  findings: [
    { severity: 'critical', key: 'whatsapp.isolation_violation', message: 'Violaciones de aislamiento entre comercios: 1.' },
    { severity: 'warning', key: 'whatsapp.disconnection_escalated', message: 'Desconexiones escaladas: 1 (comercios 7).' },
  ],
  last_isolation_check: { ran_at: '2026-12-21T03:00:00Z', violations: 1, trigger: 'scheduled', requested_by: null },
  isolation_heartbeats: {
    scheduled: { ran_at: '2026-12-21T03:00:00Z', violations: 1, trigger: 'scheduled', requested_by: null },
    manual: null, monitoring_started_at: null, reference: 'last_scheduled',
  },
  evaluation: { complete: true, evaluated: 2, total: 2, limit: 2000 },
  alerts_enabled: false,
  external_verification: { performed: false, meta_connectivity: 'not_checked', detail: 'Sin consultas a Meta.' },
};

const CHANNEL: OpsChannelRow = {
  id: 'c1', business: { id: 7, name: 'Consultorio Demo' }, is_active: true, created_at: null, deactivated_at: null,
  waba_id: '1029384756', phone_number_id: '5566778899', display_phone_masked: '•••• 4321',
  link: { origin: 'embedded_signup', onboarding_mode: 'cloud_api' },
  local: { status: 'credential_ready', authorization: { kind: 'business', status: 'active', expired: false, expires_at: null },
    agent_instance_enabled: true, credential_refusals: null },
  meta: { status: 'valid', observed_at: '2026-12-20T10:00:00Z', code: null, operation: null, quality_rating: null, code_verification_status: null },
  webhook: { subscription_observed: true, observed_at: '2026-12-20T10:00:00Z' },
  automatic_attention: { enabled: true },
  attention: { required: false, reasons: [] },
  open_incidents: { credential_rejections: 0, disconnection: null },
};

const DISCONNECTION: OpsDisconnectionRow = {
  id: '11111111-2222-3333-4444-555555555555', business: { id: 7, name: 'Consultorio Demo' }, channel_id: 'c1',
  status: 'action_required', webhook: 'unconfirmed',
  steps: { local: 'done', webhooks: 'unconfirmed', meta_permissions: 'not_revoked', credential: 'pending' },
  attempts: 4, last_error_code: 'whatsapp_meta_unavailable', escalated_at: '2026-12-20T00:00:00Z',
  next_retry_at: null, created_at: '2026-12-19T00:00:00Z', completed_at: null,
  credential_discard_due: '2026-12-26T00:00:00Z', no_credential: false, operations: { retry: true, close: true },
};

beforeEach(() => {
  push.mockReset(); refresh.mockReset(); apiPost.mockReset();
});

describe('WhatsAppOpsContent — PROD-14 PR 4.1', () => {
  it('muestra críticos y advertencias diferenciados y avisa que las notificaciones están apagadas', () => {
    render(<WhatsAppOpsContent tab="resumen" params={{}} overview={OVERVIEW} data={null} canOperate={false} canRunCheck />);
    expect(screen.getByText('Incidente crítico')).toBeInTheDocument();
    expect(screen.getByText('Advertencia operativa')).toBeInTheDocument();
    expect(screen.getByText(/WHATSAPP_OPS_ALERTS_ENABLED=false/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /ejecutar chequeo/i })).toBeInTheDocument();
  });

  it('oculta el chequeo a quien no puede ejecutarlo', () => {
    render(<WhatsAppOpsContent tab="resumen" params={{}} overview={OVERVIEW} data={null} canOperate={false} canRunCheck={false} />);
    expect(screen.queryByRole('button', { name: /ejecutar chequeo/i })).not.toBeInTheDocument();
  });

  it('diferencia lo registrado en Mi Rubro de lo verificado en Meta y solo muestra el número enmascarado', () => {
    const { container } = render(
      <WhatsAppOpsContent tab="conexiones" params={{}} overview={OVERVIEW} data={page([CHANNEL])} canOperate canRunCheck />,
    );
    expect(screen.getAllByText('Registrado en Mi Rubro').length).toBeGreaterThan(0);
    expect(screen.getAllByText('Verificado en Meta').length).toBeGreaterThan(0);
    expect(screen.getByText('•••• 4321')).toBeInTheDocument();
    expect(container.textContent).not.toMatch(/token|access_token|pin/i);
  });

  it('operations ve las desconexiones pero no las acciones de superadmin', () => {
    render(<WhatsAppOpsContent tab="desconexiones" params={{}} overview={OVERVIEW} data={page([DISCONNECTION])} canOperate={false} canRunCheck />);
    expect(screen.getByText('Escalada')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /reintentar/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /cerrar como no confirmada/i })).not.toBeInTheDocument();
  });

  it('el reintento exige motivo y confirmación explícita antes de llamar al backend', async () => {
    apiPost.mockResolvedValue({ outcome: 'scheduled' });
    render(<WhatsAppOpsContent tab="desconexiones" params={{}} overview={OVERVIEW} data={page([DISCONNECTION])} canOperate canRunCheck />);
    fireEvent.click(screen.getByRole('button', { name: 'Reintentar' }));
    fireEvent.click(screen.getByRole('button', { name: 'Programar reintento' }));
    expect(apiPost).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText('Motivo'), { target: { value: 'Meta volvió a responder' } });
    fireEvent.click(screen.getByRole('button', { name: 'Programar reintento' }));
    expect(apiPost).not.toHaveBeenCalled();
    expect(screen.getByText(/confirmá que entendés/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('checkbox'));
    fireEvent.click(screen.getByRole('button', { name: 'Programar reintento' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledTimes(1));
    expect(apiPost).toHaveBeenCalledWith(
      `/api/v1/platform-admin/whatsapp/disconnections/${DISCONNECTION.id}/retry/`,
      { reason: 'Meta volvió a responder', confirm: true },
    );
    await waitFor(() => expect(refresh).toHaveBeenCalled());
  });

  it('traduce el cooldown del backend a un mensaje claro', async () => {
    apiPost.mockRejectedValue(new ApiError('409', 409, { code: 'retry_cooldown' }));
    render(<WhatsAppOpsContent tab="desconexiones" params={{}} overview={OVERVIEW} data={page([DISCONNECTION])} canOperate canRunCheck />);
    fireEvent.click(screen.getByRole('button', { name: 'Reintentar' }));
    fireEvent.change(screen.getByLabelText('Motivo'), { target: { value: 'Otro intento' } });
    fireEvent.click(screen.getByRole('checkbox'));
    fireEvent.click(screen.getByRole('button', { name: 'Programar reintento' }));
    expect(await screen.findByText(/hace menos de 10 minutos/i)).toBeInTheDocument();
    expect(refresh).not.toHaveBeenCalled();
  });

  it('eliminación: el aviso de Meta no se borra desde la lista y la ejecución apagada no ofrece borrar', () => {
    render(
      <WhatsAppOpsContent tab="eliminacion" params={{}} overview={OVERVIEW} canOperate canRunCheck
        privacy={{ ...page([]), execution_enabled: false, remote_enabled: false }}
        data={{ ...page([{ id: 'd1', confirmation_code: 'DEL-ABC', confirmation_code_masked: false, status: 'review_pending', identification: 'unidentifiable',
          requests_count: 1, privacy_request_id: null, received_at: '2026-12-10T00:00:00Z', days_open: 11, overdue: true, reviewed_at: null, reviewed_by: null }]),
          effective_deletion_available: false }} />,
    );
    expect(screen.getByText('DEL-ABC')).toBeInTheDocument();
    expect(screen.getByText('Sin solicitud')).toBeInTheDocument();
    expect(screen.getByText(/ejecución destructiva deshabilitada en este entorno/i)).toBeInTheDocument();
    expect(screen.queryAllByRole('button').filter((b) => /elimin|borrar|marcar/i.test(b.textContent ?? ''))).toHaveLength(0);
  });

  it('declara la evaluación parcial y no usa la corrida manual como latido programado', () => {
    const partial: WhatsAppOpsOverview = {
      ...OVERVIEW,
      kpis: { ...OVERVIEW.kpis, active_channels: 2500, active_unclassified: 500 },
      evaluation: { complete: false, evaluated: 2000, total: 2500, limit: 2000 },
      isolation_heartbeats: {
        scheduled: null, manual: { ran_at: '2026-12-21T11:00:00Z', violations: 0, trigger: 'manual', requested_by: 'ops@example.test' },
        monitoring_started_at: '2026-12-18T00:00:00Z', reference: 'monitoring_start',
      },
    };
    render(<WhatsAppOpsContent tab="resumen" params={{}} overview={partial} data={null} canOperate canRunCheck />);
    expect(screen.getByText(/resumen parcial: se evaluaron 2000 de 2500/i)).toBeInTheDocument();
    expect(screen.getByText(/sin latido de la tarea diaria; monitoreo iniciado/i)).toBeInTheDocument();
  });
});
