import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { AnchorHTMLAttributes } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

// PROD-10D2: verificar en Meta, suscribir webhook y rotar credencial.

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
vi.mock('@/features/reception/receptionist-config-form', async (importOriginal) => ({
    ...(await importOriginal<typeof import('@/features/reception/receptionist-config-form')>()),
    ReceptionistConfigForm: () => null,
}));

import { ClienteDetailContent } from '@/app/admin/clientes/[clienteId]/cliente-detail-content';
import type {
    AdminWhatsAppChannel, AdminWhatsAppChannelOperationResponse, AdminWhatsAppConnections,
    AdminWhatsAppRotationResponse,
} from '@/features/reception/types';
import type { AdminClientDetail } from '@/lib/admin/types';
import { ApiError, apiGet, apiPatch, apiPost } from '@/lib/api/client';

const getMock = vi.mocked(apiGet);
const postMock = vi.mocked(apiPost);
const base = (id: number) => `/api/v1/platform-admin/clients/${id}`;
const connectionsPath = (id: number) => `${base(id)}/whatsapp-connections/`;
const TOKEN = 'EAAG-token-rotado-NO-REAL-0123456789abcdef';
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

function connections(channels: AdminWhatsAppChannel[], businessId = 7): AdminWhatsAppConnections {
    return {
        contract_version: 1, business_id: businessId, evaluated_at: '2026-11-28T18:00:00+00:00', channels,
        external_verification: { performed: false, meta_connectivity: 'unknown', detail: 'Estado local.' },
    };
}

function serve(byBusiness: Record<number, { channels: AdminWhatsAppChannel[]; attention?: boolean }>) {
    getMock.mockImplementation(async (path: string) => {
        for (const [id, value] of Object.entries(byBusiness)) {
            if (path.startsWith(connectionsPath(Number(id)))) return connections(value.channels, Number(id));
            if (path.startsWith(`${base(Number(id))}/receptionist-config/`)) {
                return { config: { id: 'cfg', status: 'ready', version: 3, missing_for_ready: [],
                    automatic_attention_enabled: value.attention ?? false } };
            }
        }
        throw new Error(`unexpected GET ${path}`);
    });
}

function operation(outcome: string): AdminWhatsAppChannelOperationResponse {
    return {
        contract_version: 1, business_id: 7, outcome, automatic_attention_enabled: false,
        evaluated_at: '2026-11-28T18:00:00+00:00',
        channel: channel(PHONE, { meta_verification: {
            status: 'valid', verified_at: '2026-11-28T17:00:00+00:00', source: 'assisted', resources_verified: true,
            waba_id: WABA, phone_number_id: PHONE, app_subscribed_observed: true, override_callback_observed: false,
            phone: { display_phone_number: null, verified_name: null, code_verification_status: null,
                quality_rating: null, platform_type: 'CLOUD_API' },
            legal_ownership_verified: false,
        } }),
    };
}

function rotation(count = 1): AdminWhatsAppRotationResponse {
    return {
        contract_version: 1, business_id: 7, outcome: 'rotated', authorization_id: 'auth-1',
        automatic_attention_enabled: false, evaluated_at: '2026-11-28T18:00:00+00:00',
        channels: Array.from({ length: count }, (_, i) => channel(`10020030040${i}`)),
    };
}

const apiError = (status: number, code?: string) => new ApiError('detalle', status, code
    ? { code, detail: 'detalle', field: null, retryable: status >= 500 } : { detail: 'detalle' });

async function card() {
    const heading = await screen.findByRole('heading', { name: 'Conexiones WhatsApp' });
    return heading.closest('div.rounded-xl') as HTMLElement;
}

async function item(phone = PHONE) {
    const section = await card();
    const label = await within(section).findByText(phone);
    return label.closest('li') as HTMLElement;
}

const connectionCalls = (id = 7) => getMock.mock.calls.filter(([path]) => path === connectionsPath(id)).length;
const dialog = (name: string) => screen.getByRole('dialog', { name });
const click = (el: HTMLElement, name: string | RegExp) => fireEvent.click(within(el).getByRole('button', { name }));

beforeEach(() => {
    getMock.mockReset();
    postMock.mockReset();
    vi.mocked(apiPatch).mockReset();
    localStorage.clear();
    sessionStorage.clear();
});

describe('Disponibilidad de acciones', () => {
    it('operations (sin permiso) no ve acciones', async () => {
        serve({ 7: { channels: [channel(PHONE)] } });
        render(<ClienteDetailContent client={client()} />);
        const li = await item();
        expect(within(li).queryByRole('button')).toBeNull();
    });

    it('superadmin: acciones según el estado de cada canal', async () => {
        serve({ 7: { channels: [
            channel(PHONE),
            channel('2001', {}, { id: 'auth-exp', expired: true }),
            channel('2002', {}, { id: 'auth-inv', status: 'invalid' }),
            channel('2003', {}, { id: 'auth-rev', status: 'revoked', revoked_at: '2026-11-28T00:00:00+00:00' }),
            channel('2004', {}, { id: 'auth-plat', kind: 'platform', owned_by_this_business: null }),
            channel('2005', { is_active: false, deactivated_at: '2026-11-28T00:00:00+00:00' }),
            channel('2006', { agent_instance: { external_id: 'x', name: 'x', is_enabled: false, disabled_at: null } }),
        ] } });
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        const names = async (phone: string) => within(await item(phone)).queryAllByRole('button').map((b) => b.textContent);
        // PROD-10D3 suma las restrictivas (desactivar / revocar), disponibles también con credencial inválida o vencida.
        const RESTRICT = ['Desactivar canal', 'Revocar autorización'];
        expect(await names(PHONE)).toEqual(['Verificar en Meta', 'Suscribir webhook', 'Rotar credencial', ...RESTRICT]);
        for (const phone of ['2001', '2002']) {
            expect(await names(phone)).toEqual(['Rotar credencial', ...RESTRICT]);
            expect(within(await item(phone)).getByText(/rotala para recuperarla/)).toBeInTheDocument();
        }
        expect(await names('2003')).toEqual(['Desactivar canal']); // revocada: terminal
        expect(await names('2004')).toEqual(['Desactivar canal']); // plataforma: no se revoca desde acá
        expect(within(await item('2004')).getByText(/Autorización de plataforma/)).toBeInTheDocument();
        expect(await names('2005')).toEqual(['Revocar autorización']); // canal ya desactivado
        expect(await names('2006')).toEqual(['Verificar en Meta', 'Rotar credencial', ...RESTRICT]);
    });
});

describe('Verificar en Meta', () => {
    it('body vacío, estado de proceso, evidencia refrescada y sin afirmar funcionamiento', async () => {
        serve({ 7: { channels: [channel(PHONE)] } });
        let resolve: (v: AdminWhatsAppChannelOperationResponse) => void = () => {};
        postMock.mockImplementationOnce(() => new Promise((r) => { resolve = r; }));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        const li = await item();
        const before = connectionCalls();
        click(li, 'Verificar en Meta');
        expect(within(li).getByRole('button', { name: 'Verificando…' })).toBeDisabled();
        expect(within(li).getByRole('button', { name: 'Rotar credencial' })).toBeDisabled();
        expect(screen.getByRole('button', { name: 'Vincular número' })).toBeDisabled(); // una a la vez
        click(li, 'Verificando…');
        expect(postMock).toHaveBeenCalledTimes(1);
        expect(postMock).toHaveBeenCalledWith(`${connectionsPath(7)}ch-${PHONE}/verify/`, {});
        await act(async () => resolve(operation('verified')));
        expect(await screen.findByText(/Recursos verificados en Meta el .*No confirma que el número reciba mensajes/))
            .toBeInTheDocument();
        await waitFor(() => expect(connectionCalls()).toBe(before + 1));
    });

    it('una negativa también refresca (puede haber cambiado la autorización o la evidencia)', async () => {
        serve({ 7: { channels: [channel(PHONE)] } });
        postMock.mockRejectedValueOnce(apiError(422, 'token_invalid'));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        const li = await item();
        const before = connectionCalls();
        click(li, 'Verificar en Meta');
        expect(await within(await item()).findByText('Meta rechazó el token.')).toBeInTheDocument();
        await waitFor(() => expect(connectionCalls()).toBe(before + 1));
        expect(postMock).toHaveBeenCalledTimes(1); // sin reintentos
    });

    it.each([
        [422, 'whatsapp_authorization_expired', /Rotá la credencial para recuperarla/],
        [409, 'whatsapp_authorization_invalid', /marcada como inválida/],
        [409, 'whatsapp_authorization_revoked', /revocada: no se puede usar ni rotar/],
        [503, 'meta_unavailable', /Meta no está disponible/],
        [409, 'channel_changed_concurrently', /cambiaron mientras se operaba/],
        [403, undefined, /Solo un superadmin/],
        [429, undefined, /Demasiados intentos/],
    ])('error %s %s', async (status, code, message) => {
        serve({ 7: { channels: [channel(PHONE)] } });
        postMock.mockRejectedValueOnce(apiError(status, code));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        click(await item(), 'Verificar en Meta');
        expect(await screen.findByText(message)).toBeInTheDocument();
    });
});

describe('Suscribir webhook', () => {
    it('confirma comercio, número y WABA, avisa del alcance y distingue los resultados', async () => {
        serve({ 7: { channels: [channel(PHONE)] } });
        postMock.mockResolvedValueOnce(operation('subscribed')).mockResolvedValueOnce(operation('already_subscribed'));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        click(await item(), 'Suscribir webhook');
        const modal = dialog('Suscribir webhook');
        expect(within(modal).getByText('Clínica Sol (ID 7)')).toBeInTheDocument();
        expect(within(modal).getByText(PHONE)).toBeInTheDocument();
        expect(within(modal).getByText(WABA)).toBeInTheDocument();
        expect(within(modal).getByText('toda la WABA')).toBeInTheDocument();
        expect(postMock).not.toHaveBeenCalled(); // nada sin confirmar
        const before = connectionCalls();
        click(modal, 'Suscribir webhook');
        expect(await screen.findByText(/quedó suscripta a la WABA \(confirmado con una lectura posterior\)/)).toBeInTheDocument();
        expect(postMock).toHaveBeenCalledWith(`${connectionsPath(7)}ch-${PHONE}/subscribe-webhook/`, {});
        await waitFor(() => expect(connectionCalls()).toBe(before + 1));
        click(await item(), 'Suscribir webhook');
        click(dialog('Suscribir webhook'), 'Suscribir webhook');
        expect(await screen.findByText(/ya estaba suscripta a esta WABA: no se hizo ningún cambio en Meta/)).toBeInTheDocument();
    });

    it('atención habilitada: avisa y no toca el interruptor', async () => {
        serve({ 7: { channels: [channel(PHONE)], attention: true } });
        postMock.mockRejectedValueOnce(apiError(409, 'automatic_attention_must_be_paused'));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        click(await item(), 'Suscribir webhook');
        expect(within(dialog('Suscribir webhook')).getByRole('alert')).toHaveTextContent(/Pausala desde «Preparación del agente»/);
        click(dialog('Suscribir webhook'), 'Suscribir webhook');
        expect(await within(dialog('Suscribir webhook')).findByText(/y volvé a intentar/)).toBeInTheDocument();
        expect(apiPatch).not.toHaveBeenCalled();
    });

    it.each([
        [409, 'webhook_override_configured', /callback alternativo configurado por otra integración/],
        [409, 'waba_shared_with_other_client', /no son de este cliente/],
        [502, 'webhook_subscription_unconfirmed', /Meta no confirmó.*Verificar en Meta/],
        [502, 'webhook_subscribed_not_recorded', /no pudo registrarla.*Verificar en Meta/],
        [503, 'meta_unavailable', /Meta no está disponible/],
    ])('error %s %s', async (status, code, message) => {
        serve({ 7: { channels: [channel(PHONE)] } });
        postMock.mockRejectedValueOnce(apiError(status, code));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        const before = connectionCalls();
        click(await item(), 'Suscribir webhook');
        click(dialog('Suscribir webhook'), 'Suscribir webhook');
        expect(await within(dialog('Suscribir webhook')).findByText(message)).toBeInTheDocument();
        await waitFor(() => expect(connectionCalls()).toBeGreaterThan(before)); // refresca también ante fallas parciales
    });
});

describe('Rotar credencial', () => {
    const shared = () => [
        channel(PHONE),
        channel(PHONE_2, { waba_id: '555444333' }),
        channel('100200300499', { is_active: false, deactivated_at: '2026-11-27T00:00:00+00:00' }),
        channel('3001', {}, { id: 'auth-otra' }),
    ];

    it('muestra la autorización y todos sus canales, envía el body exacto y avisa que no revoca en Meta', async () => {
        serve({ 7: { channels: shared() } });
        postMock.mockResolvedValueOnce(rotation(2));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        click(await item(), 'Rotar credencial');
        const modal = dialog('Rotar credencial');
        expect(within(modal).getByText('auth-1')).toBeInTheDocument();
        expect(within(modal).getByText('compartida')).toBeInTheDocument();
        expect(within(modal).getByText(new RegExp(PHONE))).toBeInTheDocument();
        expect(within(modal).getByText(/100200300401 · WABA 555444333/)).toBeInTheDocument();
        expect(within(modal).getByText(/desactivado \(no se verifica\)/)).toBeInTheDocument();
        expect(within(modal).queryByText(/3001/)).toBeNull(); // otra autorización
        expect(within(modal).getByText(/no se revoca en Meta/)).toBeInTheDocument();
        const token = within(modal).getByLabelText('Token de acceso') as HTMLInputElement;
        expect(token.type).toBe('password');
        fireEvent.change(token, { target: { value: TOKEN } });
        fireEvent.change(within(modal).getByLabelText('Motivo'), { target: { value: '  Token nuevo  ' } });
        const before = connectionCalls();
        click(modal, 'Rotar credencial');
        expect(await screen.findByText(/reemplazada y verificada para 2 canales.*no se revocó en Meta/)).toBeInTheDocument();
        expect(postMock).toHaveBeenCalledWith(`${connectionsPath(7)}authorizations/auth-1/rotate/`,
            { access_token: TOKEN, reason: 'Token nuevo' });
        expect(Object.keys(postMock.mock.calls[0][1] as object).sort()).toEqual(['access_token', 'reason']);
        await waitFor(() => expect(connectionCalls()).toBe(before + 1));
    });

    it('recupera credenciales inválidas o vencidas', async () => {
        serve({ 7: { channels: [channel(PHONE, { local_status: 'whatsapp_authorization_invalid' }, { status: 'invalid' })] } });
        postMock.mockResolvedValueOnce(rotation(1));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        click(await item(), 'Rotar credencial');
        const modal = dialog('Rotar credencial');
        fireEvent.change(within(modal).getByLabelText('Token de acceso'), { target: { value: TOKEN } });
        fireEvent.change(within(modal).getByLabelText('Motivo'), { target: { value: 'Recuperar' } });
        click(modal, 'Rotar credencial');
        expect(await screen.findByText(/reemplazada y verificada para 1 canal\./)).toBeInTheDocument();
    });

    it('valida, previene doble envío y borra el token ante cualquier respuesta', async () => {
        serve({ 7: { channels: [channel(PHONE)], attention: true } });
        let reject: (e: unknown) => void = () => {};
        postMock.mockImplementationOnce(() => new Promise((_, r) => { reject = r; }));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        click(await item(), 'Rotar credencial');
        const modal = dialog('Rotar credencial');
        expect(within(modal).getByRole('alert')).toHaveTextContent(/Pausala/);
        click(modal, 'Rotar credencial');
        expect(within(modal).getByText(/al menos 20 caracteres/)).toBeInTheDocument();
        expect(within(modal).getByText('Indicá el motivo.')).toBeInTheDocument();
        expect(postMock).not.toHaveBeenCalled();
        fireEvent.change(within(modal).getByLabelText('Token de acceso'), { target: { value: TOKEN } });
        fireEvent.change(within(modal).getByLabelText('Motivo'), { target: { value: 'x' } });
        click(modal, 'Rotar credencial');
        click(modal, 'Rotando…');
        expect(postMock).toHaveBeenCalledTimes(1);
        await act(async () => reject(apiError(409, 'automatic_attention_must_be_paused')));
        expect(await within(modal).findByText(/Pausala desde «Preparación del agente» y volvé a intentar/)).toBeInTheDocument();
        expect((within(modal).getByLabelText('Token de acceso') as HTMLInputElement).value).toBe('');
        expect((within(modal).getByLabelText('Motivo') as HTMLTextAreaElement).value).toBe('x');
    });

    it.each([
        [422, 'resource_scope_not_granted', /no cubre esa WABA/],
        [422, 'phone_number_not_in_waba', /no pertenece a esa WABA/],
        [409, 'whatsapp_authorization_revoked', /revocada/],
        [404, 'authorization_not_found', /ya no pertenece a este cliente/],
        [503, 'meta_unavailable', /Meta no está disponible/],
    ])('error %s %s conserva la credencial anterior', async (status, code, message) => {
        serve({ 7: { channels: [channel(PHONE)] } });
        postMock.mockRejectedValueOnce(apiError(status, code));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        click(await item(), 'Rotar credencial');
        const modal = dialog('Rotar credencial');
        fireEvent.change(within(modal).getByLabelText('Token de acceso'), { target: { value: TOKEN } });
        fireEvent.change(within(modal).getByLabelText('Motivo'), { target: { value: 'x' } });
        click(modal, 'Rotar credencial');
        expect(await within(modal).findByText(message)).toBeInTheDocument();
        expect((within(modal).getByLabelText('Token de acceso') as HTMLInputElement).value).toBe('');
    });

    it('cerrar limpia el token; nada queda en storage, consola, DOM ni cachés', async () => {
        const spies = (['log', 'info', 'warn', 'error', 'debug'] as const).map((m) => vi.spyOn(console, m));
        const { QueryClient } = await import('@tanstack/react-query');
        const clients: InstanceType<typeof QueryClient>[] = [];
        const original = QueryClient.prototype.mount;
        const mount = vi.spyOn(QueryClient.prototype, 'mount').mockImplementation(function (this: InstanceType<typeof QueryClient>) {
            clients.push(this);
            return original.call(this);
        });
        serve({ 7: { channels: [channel(PHONE)] } });
        postMock.mockResolvedValueOnce(rotation(1));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        click(await item(), 'Rotar credencial');
        fireEvent.change(within(dialog('Rotar credencial')).getByLabelText('Token de acceso'), { target: { value: TOKEN } });
        click(dialog('Rotar credencial'), 'Cancelar');
        click(await item(), 'Rotar credencial');
        expect((within(dialog('Rotar credencial')).getByLabelText('Token de acceso') as HTMLInputElement).value).toBe('');
        fireEvent.change(within(dialog('Rotar credencial')).getByLabelText('Token de acceso'), { target: { value: TOKEN } });
        fireEvent.change(within(dialog('Rotar credencial')).getByLabelText('Motivo'), { target: { value: 'x' } });
        click(dialog('Rotar credencial'), 'Rotar credencial');
        await screen.findByText(/reemplazada y verificada/);
        expect(JSON.stringify({ ...localStorage }) + JSON.stringify({ ...sessionStorage })).not.toContain(TOKEN);
        expect(window.location.href).not.toContain(TOKEN);
        expect(document.body.innerHTML).not.toContain(TOKEN);
        for (const spy of spies) {
            expect(JSON.stringify(spy.mock.calls)).not.toContain(TOKEN);
            spy.mockRestore();
        }
        expect(clients.length).toBeGreaterThan(0);
        for (const qc of clients) {
            expect(JSON.stringify(qc.getQueryCache().getAll().map((q) => [q.queryKey, q.state.data]))).not.toContain(TOKEN);
            expect(JSON.stringify(qc.getMutationCache().getAll().map((m) => m.state))).not.toContain(TOKEN);
        }
        mount.mockRestore();
    });
});

describe('Cambio de cliente durante una operación', () => {
    it('una respuesta tardía no modifica el estado visible del cliente actual (también con datos en caché)', async () => {
        serve({ 7: { channels: [channel(PHONE)] }, 8: { channels: [channel(PHONE_2)] } });
        let resolve: (v: AdminWhatsAppChannelOperationResponse) => void = () => {};
        postMock.mockImplementationOnce(() => new Promise((r) => { resolve = r; }));
        // Visitar 8 primero: al volver, su configuración ya está en caché y el bloque no se desmonta solo.
        const { rerender } = render(<ClienteDetailContent client={client(8, 'Otra clínica')} canLinkWhatsApp />);
        await item(PHONE_2);
        rerender(<ClienteDetailContent client={client(7)} canLinkWhatsApp />);
        click(await item(), 'Verificar en Meta');
        expect(screen.getByRole('button', { name: 'Vincular número' })).toBeDisabled();
        rerender(<ClienteDetailContent client={client(8, 'Otra clínica')} canLinkWhatsApp />);
        const other = await item(PHONE_2);
        expect(within(other).getByRole('button', { name: 'Verificar en Meta' })).toBeEnabled();
        expect(screen.getByRole('button', { name: 'Vincular número' })).toBeEnabled();
        await act(async () => resolve(operation('verified')));
        expect(screen.queryByText(/Recursos verificados en Meta el/)).toBeNull();
        expect(within(await item(PHONE_2)).getByRole('button', { name: 'Verificar en Meta' })).toBeEnabled();
    });
});
