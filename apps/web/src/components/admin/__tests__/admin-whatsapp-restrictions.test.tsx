import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { AnchorHTMLAttributes } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

// PROD-10D3: revocar, desactivar y acceso de emergencia a «Conexiones WhatsApp».

vi.mock('@/lib/api/client', async (importOriginal) => ({
    ...(await importOriginal<typeof import('@/lib/api/client')>()),
    apiGet: vi.fn(),
    apiPost: vi.fn(),
    apiPatch: vi.fn(),
}));
vi.mock('next/navigation', () => ({ useRouter: () => ({ refresh: vi.fn() }) }));
vi.mock('next/link', () => ({
    __esModule: true,
    default: ({ href, children, ...props }: AnchorHTMLAttributes<HTMLAnchorElement> & { href: string }) => (
        <a href={href} {...props}>{children}</a>
    ),
}));
vi.mock('@/components/admin/qr-reviews-card', () => ({ QRResenasCard: () => null }));
vi.mock('@/components/admin/receptionist-readiness-section', () => ({ ReceptionistReadinessSection: () => null }));
vi.mock('@/components/admin/admin-operational-metrics-section', () => ({ AdminOperationalMetricsSection: () => null }));
vi.mock('@/components/admin/admin-ai-usage-section', () => ({ AdminAIUsageSection: () => null }));
vi.mock('@/components/admin/add-reception-service', () => ({ AddReceptionServiceSection: () => <p>alta-recepcionista</p> }));
vi.mock('@/features/reception/receptionist-config-form', async (importOriginal) => ({
    ...(await importOriginal<typeof import('@/features/reception/receptionist-config-form')>()),
    ReceptionistConfigForm: () => <p>config-form</p>,
}));

import { ClienteDetailContent } from '@/app/admin/clientes/[clienteId]/cliente-detail-content';
import type {
    AdminWhatsAppChannel, AdminWhatsAppConnections, AdminWhatsAppDeactivateResponse, AdminWhatsAppRevokeResponse,
} from '@/features/reception/types';
import type { AdminClientDetail } from '@/lib/admin/types';
import { ApiError, apiGet, apiPatch, apiPost } from '@/lib/api/client';

const getMock = vi.mocked(apiGet);
const postMock = vi.mocked(apiPost);
const base = (id: number) => `/api/v1/platform-admin/clients/${id}`;
const connectionsPath = (id: number) => `${base(id)}/whatsapp-connections/`;
const PHONE = '100200300400';
const PHONE_2 = '100200300401';
const WABA = '900800700600';

function client(id = 7, name = 'Clínica Sol'): AdminClientDetail {
    return {
        id, name, slug: `c-${id}`, status: 'active', service_type: 'management', country: 'AR', currency: 'ARS',
        created_at: null, activated_at: null, trial_starts_at: null, trial_ends_at: null, owner: null,
        members: [], member_count: 0, branch_count: 0, subscription: null, risk_badges: [],
        recent_payments: [], recent_events: [], recent_audit: [], notes: [], billing_profile: null,
        support_summary: {
            total_tickets: 0, open_tickets: 0, resolved_tickets: 0, last_ticket_at: null,
            last_ticket_reference: null, recent_tickets: [],
        },
    };
}

type Auth = NonNullable<AdminWhatsAppChannel['authorization']>;

function channel(phone: string, overrides: Partial<AdminWhatsAppChannel> = {}, auth: Partial<Auth> = {}): AdminWhatsAppChannel {
    return {
        id: `ch-${phone}`, provider: 'whatsapp_cloud', phone_number_id: phone, waba_id: WABA,
        is_active: true, created_at: '2026-11-20T15:00:00+00:00', deactivated_at: null,
        agent_instance: { external_id: 'recepcion-prod', name: 'Recepcionista prod', is_enabled: true, disabled_at: null },
        authorization: {
            id: 'auth-1', kind: 'business', owned_by_this_business: true, status: 'active', expired: false,
            expires_at: '2027-01-15T15:00:00+00:00', revoked_at: null,
            created_at: '2026-11-20T15:05:00+00:00', updated_at: '2026-11-20T15:05:00+00:00', ...auth,
        },
        local_status: 'credential_ready',
        meta_verification: { status: 'missing' },
        ...overrides,
    };
}

type Setup = {
    channels?: AdminWhatsAppChannel[] | Error;
    scope?: 'full' | 'restrictive_only';
    reception?: boolean;
    attention?: boolean;
};

function serve(byBusiness: Record<number, Setup>) {
    getMock.mockImplementation(async (path: string) => {
        for (const [key, value] of Object.entries(byBusiness)) {
            const id = Number(key);
            if (path.startsWith(connectionsPath(id))) {
                if (value.channels instanceof Error) throw value.channels;
                return {
                    contract_version: 1, business_id: id, evaluated_at: '2026-11-29T18:00:00+00:00',
                    channels: value.channels ?? [], access_scope: value.scope ?? 'full',
                    external_verification: { performed: false, meta_connectivity: 'unknown', detail: 'Estado local.' },
                } satisfies AdminWhatsAppConnections;
            }
            if (path.startsWith(`${base(id)}/receptionist-config/`)) {
                if (value.reception === false) {
                    throw new ApiError('Cliente no encontrado.', 404, { code: 'client_not_found', detail: 'x' });
                }
                return { config: { id: 'cfg', status: 'ready', version: 3, missing_for_ready: [],
                    automatic_attention_enabled: value.attention ?? false } };
            }
        }
        throw new Error(`unexpected GET ${path}`);
    });
}

const canceled = (channels: AdminWhatsAppChannel[] | Error = [channel(PHONE)]): Setup => (
    { reception: false, scope: 'restrictive_only', channels }
);

function revoked(outcome = 'revoked', count = 2): AdminWhatsAppRevokeResponse {
    return {
        contract_version: 1, business_id: 7, evaluated_at: '2026-11-29T18:00:00+00:00', outcome,
        changed: outcome === 'revoked', authorization_id: 'auth-1',
        revocation: { scope: 'local', meta_revocation: 'not_performed' },
        channels: Array.from({ length: count }, (_, i) => channel(`10020030040${i}`)),
    };
}

function deactivated(outcome = 'deactivated'): AdminWhatsAppDeactivateResponse {
    return {
        contract_version: 1, business_id: 7, evaluated_at: '2026-11-29T18:00:00+00:00', outcome,
        changed: outcome === 'deactivated', channel_id: `ch-${PHONE}`,
        effects: { credential_delivery: 'blocked', authorization_revoked: false, meta_webhook_unsubscribed: false },
        channels: [channel(PHONE, { is_active: false })],
    };
}

const apiError = (status: number, code?: string) => new ApiError('detalle', status, code
    ? { code, detail: 'detalle', field: code === 'invalid_reason' ? 'reason' : null, retryable: status >= 500 }
    : { detail: 'detalle' });

async function item(phone = PHONE) {
    const heading = await screen.findByRole('heading', { name: 'Conexiones WhatsApp' });
    const section = heading.closest('div.rounded-xl') as HTMLElement;
    return (await within(section).findByText(phone)).closest('li') as HTMLElement;
}

const buttons = (el: HTMLElement) => within(el).queryAllByRole('button').map((b) => b.textContent);
const dialog = (name: string) => screen.getByRole('dialog', { name });
const click = (el: HTMLElement, name: string | RegExp) => fireEvent.click(within(el).getByRole('button', { name }));
const connectionCalls = (id = 7) => getMock.mock.calls.filter(([path]) => path === connectionsPath(id)).length;
const fillReason = (modal: HTMLElement, value: string) => fireEvent.change(within(modal).getByLabelText('Motivo'), { target: { value } });

beforeEach(() => {
    getMock.mockReset();
    postMock.mockReset();
    vi.mocked(apiPatch).mockReset();
});

describe('Acceso de emergencia (Recepcionista sin acceso comercial vigente)', () => {
    it('superadmin ve las conexiones solo con operaciones restrictivas, sin configuración ni alta', async () => {
        serve({ 7: canceled([channel(PHONE), channel(PHONE_2, {}, { status: 'invalid' })]) });
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        const li = await item();
        expect(screen.getByText(/Acceso de emergencia/)).toHaveTextContent(/Solo se permiten operaciones restrictivas/);
        expect(buttons(li)).toEqual(['Desactivar canal', 'Revocar autorización']);
        expect(buttons(await item(PHONE_2))).toEqual(['Desactivar canal', 'Revocar autorización']); // también inválida
        expect(screen.queryByRole('button', { name: 'Vincular número' })).toBeNull();
        expect(screen.queryByText('config-form')).toBeNull();
        expect(screen.queryByText(/rotala para recuperarla/)).toBeNull();
    });

    it('operations (u otro rol) no consulta ni ve nada', async () => {
        serve({ 7: canceled() });
        render(<ClienteDetailContent client={client()} />);
        await waitFor(() => expect(getMock.mock.calls.some(([p]) => String(p).includes('receptionist-config'))).toBe(true));
        expect(connectionCalls()).toBe(0);
        expect(screen.queryByRole('heading', { name: 'Conexiones WhatsApp' })).toBeNull();
    });

    it('cliente sin conexiones históricas: no muestra una sección vacía', async () => {
        serve({ 7: canceled(apiError(404, 'client_not_found')) });
        render(<ClienteDetailContent client={client()} canLinkWhatsApp canAddReception />);
        expect(await screen.findByText('alta-recepcionista')).toBeInTheDocument();
        await waitFor(() => expect(connectionCalls()).toBeGreaterThan(0));
        expect(screen.queryByRole('heading', { name: 'Conexiones WhatsApp' })).toBeNull();
        expect(screen.queryByText(/Conexiones no disponibles/)).toBeNull();
    });

    it('un error que no es «sin conexiones» no se confunde con ausencia de suscripción', async () => {
        serve({ 7: canceled(apiError(500)) });
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        expect(await screen.findByText('Conexiones no disponibles')).toBeInTheDocument();
    });

    it('las operaciones restrictivas funcionan en emergencia y refrescan las conexiones', async () => {
        serve({ 7: canceled() });
        postMock.mockResolvedValueOnce(deactivated());
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        click(await item(), 'Desactivar canal');
        fillReason(dialog('Desactivar canal'), 'Emergencia');
        const before = connectionCalls();
        click(dialog('Desactivar canal'), 'Desactivar canal');
        expect(await screen.findByText(/Canal 100200300400 desactivado/)).toBeInTheDocument();
        expect(postMock).toHaveBeenCalledWith(`${connectionsPath(7)}ch-${PHONE}/deactivate/`, { reason: 'Emergencia' });
        await waitFor(() => expect(connectionCalls()).toBe(before + 1));
    });
});

describe('Revocar autorización', () => {
    it('muestra autorización y todos sus canales, explica que es terminal y local, y envía {reason}', async () => {
        serve({ 7: { channels: [
            channel(PHONE), channel(PHONE_2), channel('100200300499', { is_active: false }), channel('3001', {}, { id: 'auth-otra' }),
        ] } });
        postMock.mockResolvedValueOnce(revoked('revoked', 3)).mockResolvedValueOnce(revoked('already_revoked', 3));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        click(await item(), 'Revocar autorización');
        const modal = dialog('Revocar autorización');
        expect(within(modal).getByText('auth-1')).toBeInTheDocument();
        expect(within(modal).getByText('Clínica Sol (ID 7)')).toBeInTheDocument();
        for (const phone of [PHONE, PHONE_2, '100200300499']) expect(within(modal).getByText(new RegExp(phone))).toBeInTheDocument();
        expect(within(modal).queryByText(/3001/)).toBeNull();
        expect(within(modal).getByText('terminal')).toBeInTheDocument();
        expect(within(modal).getByText(/no revoca el token en Meta/)).toBeInTheDocument();
        click(modal, 'Revocar autorización');
        expect(within(modal).getByText('Indicá el motivo.')).toBeInTheDocument();
        fillReason(modal, 'x'.repeat(256));
        click(modal, 'Revocar autorización');
        expect(within(modal).getByText('Máximo 255 caracteres.')).toBeInTheDocument();
        expect(postMock).not.toHaveBeenCalled();
        fillReason(modal, '  Número comprometido  ');
        const before = connectionCalls();
        click(modal, 'Revocar autorización');
        expect(await screen.findByText(/revocada localmente: 3 canales dejan de recibir la credencial.*sigue válido en Meta/))
            .toBeInTheDocument();
        expect(postMock).toHaveBeenCalledWith(`${connectionsPath(7)}authorizations/auth-1/revoke/`, { reason: 'Número comprometido' });
        expect(Object.keys(postMock.mock.calls[0][1] as object)).toEqual(['reason']);
        await waitFor(() => expect(connectionCalls()).toBe(before + 1));
        click(await item(), 'Revocar autorización');
        fillReason(dialog('Revocar autorización'), 'otra vez');
        click(dialog('Revocar autorización'), 'Revocar autorización');
        expect(await screen.findByText('La autorización ya estaba revocada: no se cambió nada.')).toBeInTheDocument();
    });

    it('no exige pausa: con la atención habilitada no avisa ni la toca', async () => {
        serve({ 7: { channels: [channel(PHONE)], attention: true } });
        postMock.mockResolvedValueOnce(revoked('revoked', 1));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        click(await item(), 'Revocar autorización');
        const modal = dialog('Revocar autorización');
        expect(within(modal).queryByText(/Pausala/)).toBeNull();
        fillReason(modal, 'x');
        click(modal, 'Revocar autorización');
        expect(await screen.findByText(/1 canal deja de recibir la credencial/)).toBeInTheDocument();
        expect(apiPatch).not.toHaveBeenCalled();
    });

    it('plataforma y revocadas no ofrecen revocar', async () => {
        serve({ 7: { channels: [
            channel(PHONE, {}, { kind: 'platform', owned_by_this_business: null }),
            channel(PHONE_2, {}, { id: 'auth-rev', status: 'revoked', revoked_at: '2026-11-28T00:00:00+00:00' }),
        ] } });
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        expect(buttons(await item())).toEqual(['Desactivar canal']);
        expect(buttons(await item(PHONE_2))).toEqual(['Desactivar canal']);
    });

    it.each([
        [404, 'authorization_not_found', /ya no pertenece a este cliente/],
        [400, 'invalid_reason', /Revisá el motivo/],
        [403, undefined, /Solo un superadmin/],
        [503, undefined, /No pudimos completar la operación ahora/],
    ])('error %s %s refresca y no reintenta', async (status, code, message) => {
        serve({ 7: { channels: [channel(PHONE)] } });
        postMock.mockRejectedValueOnce(apiError(status, code));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        click(await item(), 'Revocar autorización');
        fillReason(dialog('Revocar autorización'), 'x');
        const before = connectionCalls();
        click(dialog('Revocar autorización'), 'Revocar autorización');
        expect(await within(dialog('Revocar autorización')).findByText(message)).toBeInTheDocument();
        await waitFor(() => expect(connectionCalls()).toBe(before + 1));
        expect(postMock).toHaveBeenCalledTimes(1);
    });
});

describe('Desactivar canal', () => {
    it('muestra comercio y número, explica efectos y distingue resultados', async () => {
        serve({ 7: { channels: [channel(PHONE), channel(PHONE_2)], attention: true } });
        postMock.mockResolvedValueOnce(deactivated()).mockResolvedValueOnce(deactivated('already_inactive'));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        click(await item(), 'Desactivar canal');
        const modal = dialog('Desactivar canal');
        expect(within(modal).getByText('Clínica Sol (ID 7)')).toBeInTheDocument();
        expect(within(modal).getByText(PHONE)).toBeInTheDocument();
        expect(within(modal).getByText(WABA)).toBeInTheDocument();
        expect(within(modal).getByText(/No revoca la autorización, aunque sea compartida/)).toBeInTheDocument();
        expect(within(modal).getByText(/No desuscribe el webhook/)).toBeInTheDocument();
        expect(within(modal).getByText('no podrá volver a vincularse')).toBeInTheDocument();
        expect(within(modal).queryByText(/Pausala/)).toBeNull(); // sin pausa previa
        fillReason(modal, 'Baja del número');
        click(modal, 'Desactivar canal');
        expect(await screen.findByText(/desactivado: deja de recibir la credencial. La autorización y el webhook no se tocaron/))
            .toBeInTheDocument();
        expect(postMock).toHaveBeenCalledWith(`${connectionsPath(7)}ch-${PHONE}/deactivate/`, { reason: 'Baja del número' });
        click(await item(), 'Desactivar canal');
        fillReason(dialog('Desactivar canal'), 'otra vez');
        click(dialog('Desactivar canal'), 'Desactivar canal');
        expect(await screen.findByText('El canal ya estaba desactivado: no se cambió nada.')).toBeInTheDocument();
        expect(apiPatch).not.toHaveBeenCalled();
    });

    it('previene doble envío y bloquea las demás operaciones de la sección', async () => {
        serve({ 7: { channels: [channel(PHONE), channel(PHONE_2)] } });
        let resolve: (v: AdminWhatsAppDeactivateResponse) => void = () => {};
        postMock.mockImplementationOnce(() => new Promise((r) => { resolve = r; }));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        click(await item(), 'Desactivar canal');
        fillReason(dialog('Desactivar canal'), 'x');
        click(dialog('Desactivar canal'), 'Desactivar canal');
        click(dialog('Desactivar canal'), 'Desactivando…');
        expect(postMock).toHaveBeenCalledTimes(1);
        expect(within(await item(PHONE_2)).getByRole('button', { name: 'Revocar autorización' })).toBeDisabled();
        expect(screen.getByRole('button', { name: 'Vincular número' })).toBeDisabled();
        await act(async () => resolve(deactivated()));
        await screen.findByText(/desactivado: deja de recibir/);
    });

    it('cambio de cliente: una respuesta tardía no afecta al cliente actual', async () => {
        serve({ 7: { channels: [channel(PHONE)] }, 8: canceled([channel(PHONE_2)]) });
        let resolve: (v: AdminWhatsAppDeactivateResponse) => void = () => {};
        postMock.mockImplementationOnce(() => new Promise((r) => { resolve = r; }));
        const { rerender } = render(<ClienteDetailContent client={client(7)} canLinkWhatsApp />);
        click(await item(), 'Desactivar canal');
        fillReason(dialog('Desactivar canal'), 'x');
        click(dialog('Desactivar canal'), 'Desactivar canal');
        rerender(<ClienteDetailContent client={client(8, 'Otra clínica')} canLinkWhatsApp />);
        const other = await item(PHONE_2);
        expect(within(other).getByRole('button', { name: 'Desactivar canal' })).toBeEnabled();
        await act(async () => resolve(deactivated()));
        expect(screen.queryByText(/desactivado: deja de recibir/)).toBeNull();
        expect(screen.queryByRole('dialog')).toBeNull();
        expect(screen.getByText(/Acceso de emergencia/)).toBeInTheDocument();
    });
});
