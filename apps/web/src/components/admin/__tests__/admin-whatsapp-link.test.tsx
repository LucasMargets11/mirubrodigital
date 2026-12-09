import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { AnchorHTMLAttributes } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

// PROD-10D1: evidencia de Meta y «Vincular número» en «Conexiones WhatsApp».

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
    AdminWhatsAppChannel, AdminWhatsAppConnections, AdminWhatsAppLinkResponse, WhatsAppMetaVerification,
} from '@/features/reception/types';
import type { AdminClientDetail } from '@/lib/admin/types';
import { ApiError, apiGet, apiPost } from '@/lib/api/client';

const getMock = vi.mocked(apiGet);
const postMock = vi.mocked(apiPost);
const base = (id: number) => `/api/v1/platform-admin/clients/${id}`;
const connectionsPath = (id: number) => `${base(id)}/whatsapp-connections/`;
const TOKEN = 'EAAG-token-de-prueba-NO-REAL-0123456789abcdef';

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

const VALID: WhatsAppMetaVerification = {
    status: 'valid', verified_at: '2026-11-28T15:00:00+00:00', source: 'assisted', operation: 'link',
    resources_verified: true, waba_id: '900800700600', phone_number_id: '100200300400',
    app_subscribed_observed: false, override_callback_observed: null,
    phone: {
        display_phone_number: '+54 9 11 5555-0000', verified_name: 'Clínica Sol', code_verification_status: 'VERIFIED',
        quality_rating: 'GREEN', platform_type: 'CLOUD_API',
    },
    legal_ownership_verified: false,
};

function channel(phone: string, overrides: Partial<AdminWhatsAppChannel> = {}): AdminWhatsAppChannel {
    return {
        id: `ch-${phone}`, provider: 'whatsapp_cloud', phone_number_id: phone, waba_id: '900800700600',
        is_active: true, created_at: '2026-11-20T15:00:00+00:00', deactivated_at: null,
        agent_instance: { external_id: 'recepcion-prod', name: 'Recepcionista prod', is_enabled: true, disabled_at: null },
        authorization: {
            id: `auth-${phone}`, kind: 'business', owned_by_this_business: true, status: 'active', expired: false,
            expires_at: '2027-01-15T15:00:00+00:00', revoked_at: null,
            created_at: '2026-11-20T15:05:00+00:00', updated_at: '2026-11-20T15:05:00+00:00',
        },
        local_status: 'credential_ready',
        ...overrides,
    };
}

function connections(channels: AdminWhatsAppChannel[], businessId = 7): AdminWhatsAppConnections {
    return {
        contract_version: 1, business_id: businessId, evaluated_at: '2026-11-28T18:00:00+00:00', channels,
        external_verification: { performed: false, meta_connectivity: 'unknown', detail: 'Estado local.' },
    };
}

const config = (attention: boolean | undefined) => ({
    config: { id: 'cfg', status: 'ready', version: 3, missing_for_ready: [], automatic_attention_enabled: attention },
});

function serve(byBusiness: Record<number, { conn: () => AdminWhatsAppConnections; attention?: boolean | undefined }>) {
    getMock.mockImplementation(async (path: string) => {
        for (const [id, value] of Object.entries(byBusiness)) {
            if (path.startsWith(connectionsPath(Number(id)))) return value.conn();
            if (path.startsWith(`${base(Number(id))}/receptionist-config/`)) return config(value.attention);
        }
        throw new Error(`unexpected GET ${path}`);
    });
}

function linked(outcome: 'linked' | 'already_linked' = 'linked'): AdminWhatsAppLinkResponse {
    return {
        contract_version: 1, business_id: 7, outcome, created_channel: outcome === 'linked',
        created_authorization: outcome === 'linked', automatic_attention_enabled: false,
        evaluated_at: '2026-11-28T18:00:00+00:00', channel: channel('100200300400', { meta_verification: VALID }),
    };
}

async function section() {
    const heading = await screen.findByRole('heading', { name: 'Conexiones WhatsApp' });
    return heading.closest('div.rounded-xl') as HTMLElement;
}

const dialog = () => screen.getByRole('dialog', { name: 'Vincular número' });
const field = (label: string) => within(dialog()).getByLabelText(label) as HTMLInputElement;
const connectionCalls = (id = 7) => getMock.mock.calls.filter(([path]) => path === connectionsPath(id)).length;

async function openLink() {
    fireEvent.click(await screen.findByRole('button', { name: 'Vincular número' }));
    return dialog();
}

function fill(values: Partial<Record<'WABA ID' | 'Phone Number ID' | 'Token de acceso' | 'Motivo', string>> = {}) {
    const all = {
        'WABA ID': '900800700600', 'Phone Number ID': '100200300400', 'Token de acceso': TOKEN,
        Motivo: 'Alta pedida por el comercio', ...values,
    };
    for (const [label, value] of Object.entries(all)) fireEvent.change(field(label), { target: { value } });
}

const submit = () => fireEvent.click(within(dialog()).getByRole('button', { name: /Vincular número|Vinculando/ }));

beforeEach(() => {
    getMock.mockReset();
    postMock.mockReset();
    localStorage.clear();
    sessionStorage.clear();
});

describe('Conexiones WhatsApp — evidencia de Meta', () => {
    it('distingue valid, invalidated, rejected, missing y legacy sin afirmar conectividad', async () => {
        serve({ 7: { conn: () => connections([
            channel('100200300400', { meta_verification: VALID }),
            channel('100200300401', { meta_verification: { status: 'invalidated' } }),
            channel('100200300402', {
                meta_verification: { status: 'rejected', checked_at: '2026-11-28T16:00:00+00:00', code: 'permissions_missing' },
            }),
            channel('100200300403', { meta_verification: { status: 'missing' } }),
            channel('100200300404'), // legacy: el contrato no trae meta_verification
            channel('100200300405', { meta_verification: { status: 'otro_estado' } }),
        ]) } });
        render(<ClienteDetailContent client={client()} />);
        const card = await section();
        await within(card).findByText('Recursos verificados en Meta');
        expect(within(card).getByText(/Observado el/)).toBeInTheDocument();
        expect(within(card).getByText('Verificación anterior ya no vigente')).toBeInTheDocument();
        expect(within(card).getByText('Meta rechazó la última verificación')).toBeInTheDocument();
        expect(within(card).getByText(/permissions_missing/)).toBeInTheDocument();
        expect(within(card).getAllByText('Sin verificación en Meta')).toHaveLength(2); // missing + legacy
        expect(within(card).getByText('Verificación no reconocida')).toBeInTheDocument();
        expect(within(card).getByText('No suscripta (observado)')).toBeInTheDocument();
        expect(within(card).getAllByText('Sin dato').length).toBeGreaterThan(0); // override null nunca es «no»
        expect(within(card).getByText('+54 9 11 5555-0000')).toBeInTheDocument();
        expect(within(card).getAllByText(/Funcionamiento real sin comprobar/)).toHaveLength(6);
        // Ninguna etiqueta positiva de conectividad: solo observaciones y aclaraciones.
        for (const claim of [/^Conectado$/i, /^Online$/i, /^Operativo$/i, /^WhatsApp conectado$/i, /^Funcionando$/i]) {
            expect(within(card).queryByText(claim)).toBeNull();
        }
    });
});

describe('Vincular número — permisos', () => {
    it('solo superadmin ve la acción', async () => {
        serve({ 7: { conn: () => connections([]), attention: false } });
        const { unmount } = render(<ClienteDetailContent client={client()} />);
        await section();
        await waitFor(() => expect(connectionCalls()).toBeGreaterThan(0));
        expect(screen.queryByRole('button', { name: 'Vincular número' })).toBeNull();
        unmount();
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        expect(await screen.findByRole('button', { name: 'Vincular número' })).toBeInTheDocument();
    });
});

describe('Vincular número — formulario', () => {
    it('envía el body exacto, distingue alta nueva y refresca las conexiones compartidas', async () => {
        serve({ 7: { conn: () => connections([]), attention: false } });
        postMock.mockResolvedValueOnce(linked('linked'));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        await openLink();
        expect(within(dialog()).getByText('Clínica Sol (ID 7)')).toBeInTheDocument();
        expect(field('Token de acceso').type).toBe('password');
        fill({ 'WABA ID': ' 900800700600 ', Motivo: '  Alta pedida por el comercio  ' });
        const before = connectionCalls();
        submit();
        await screen.findByText(/Número 100200300400 vinculado/);
        expect(postMock).toHaveBeenCalledTimes(1);
        expect(postMock).toHaveBeenCalledWith(connectionsPath(7), {
            waba_id: '900800700600', phone_number_id: '100200300400', access_token: TOKEN,
            reason: 'Alta pedida por el comercio',
        });
        expect(Object.keys(postMock.mock.calls[0][1] as object).sort()).toEqual(
            ['access_token', 'phone_number_id', 'reason', 'waba_id'],
        );
        expect(screen.queryByRole('dialog')).toBeNull();
        await waitFor(() => expect(connectionCalls()).toBe(before + 1)); // misma query que el checklist
        expect(screen.getByText(/Sigue sin comprobarse que funcione/)).toBeInTheDocument();
    });

    it('repetición equivalente se informa distinto', async () => {
        serve({ 7: { conn: () => connections([]), attention: false } });
        postMock.mockResolvedValueOnce(linked('already_linked'));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        await openLink();
        fill();
        submit();
        expect(await screen.findByText(/ya estaba vinculado con esta credencial/)).toBeInTheDocument();
    });

    it('valida campos sin llamar al backend', async () => {
        serve({ 7: { conn: () => connections([]), attention: false } });
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        await openLink();
        fill({ 'WABA ID': 'abc', 'Phone Number ID': '', 'Token de acceso': 'corto', Motivo: '   ' });
        submit();
        expect(within(dialog()).getAllByText('Solo dígitos (1 a 32).')).toHaveLength(2);
        expect(within(dialog()).getByText(/sin espacios, al menos 20 caracteres/)).toBeInTheDocument();
        expect(within(dialog()).getByText('Indicá el motivo de la vinculación.')).toBeInTheDocument();
        fill({ Motivo: 'x'.repeat(256) });
        submit();
        expect(within(dialog()).getByText('Máximo 255 caracteres.')).toBeInTheDocument();
        fill({ 'Token de acceso': `${TOKEN} con espacio` });
        submit();
        expect(within(dialog()).getByText(/sin espacios/)).toBeInTheDocument();
        expect(postMock).not.toHaveBeenCalled();
    });

    it('previene el doble envío', async () => {
        serve({ 7: { conn: () => connections([]), attention: false } });
        let resolve: (value: AdminWhatsAppLinkResponse) => void = () => {};
        postMock.mockImplementationOnce(() => new Promise((r) => { resolve = r; }));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        await openLink();
        fill();
        submit();
        submit();
        fireEvent.click(within(dialog()).getByRole('button', { name: 'Vinculando…' }));
        expect(postMock).toHaveBeenCalledTimes(1);
        expect(within(dialog()).getByRole('button', { name: 'Vinculando…' })).toBeDisabled();
        resolve(linked());
        await screen.findByText(/vinculado/);
    });

    it('atención habilitada: explica cómo pausarla y no la toca', async () => {
        serve({ 7: { conn: () => connections([]), attention: true } });
        postMock.mockRejectedValueOnce(new ApiError('x', 409, {
            code: 'automatic_attention_must_be_paused', detail: 'x', field: null, retryable: false,
        }));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        await openLink();
        expect(within(dialog()).getByRole('alert')).toHaveTextContent(/pausala desde «Preparación del agente»/);
        fill();
        submit();
        expect(await within(dialog()).findByText(/La atención automática está habilitada. Pausala/)).toBeInTheDocument();
        expect(vi.mocked((await import('@/lib/api/client')).apiPatch)).not.toHaveBeenCalled();
    });

    it.each([
        [400, 'invalid_token', /Revisá el token/],
        [403, undefined, /Solo un superadmin puede vincular/],
        [404, 'client_not_found', /ya no tiene Recepcionista IA aplicable/],
        [409, 'phone_number_unavailable', /no está disponible para vincular a este cliente/],
        [409, 'channel_credential_conflict', /Reemplazarla es una rotación explícita/],
        [422, 'phone_platform_not_supported', /no opera con WhatsApp Cloud API/],
        [422, 'token_invalid', /Meta rechazó el token/],
        [422, 'phone_number_not_in_waba', /no pertenece a esa WABA/],
        [429, undefined, /Demasiados intentos seguidos/],
        [503, 'meta_unavailable', /Meta no está disponible/],
        [503, 'agent_instance_not_configured', /instancia compartida del agente no está configurada/],
        [502, 'meta_error', /No pudimos completar la vinculación ahora/],
    ])('error %s %s', async (status, code, message) => {
        serve({ 7: { conn: () => connections([]), attention: false } });
        postMock.mockRejectedValueOnce(new ApiError('detalle del backend', status, code
            ? { code, detail: 'detalle del backend', field: null, retryable: status >= 500 }
            : { detail: 'detalle del backend' }));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        await openLink();
        fill();
        submit();
        expect(await within(dialog()).findByText(message)).toBeInTheDocument();
        expect(postMock).toHaveBeenCalledTimes(1); // sin reintentos
        expect(field('Token de acceso').value).toBe(''); // el token no sobrevive a la respuesta
        expect(field('WABA ID').value).toBe('900800700600');
    });
});

describe('Vincular número — seguridad del token', () => {
    it('se limpia al cerrar y no queda en storage, URL ni logs', async () => {
        const spies = (['log', 'info', 'warn', 'error', 'debug'] as const).map((m) => vi.spyOn(console, m));
        serve({ 7: { conn: () => connections([]), attention: false } });
        postMock.mockRejectedValueOnce(new ApiError('x', 503, { code: 'meta_unavailable', detail: 'x' }));
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        await openLink();
        fill();
        fireEvent.click(within(dialog()).getByRole('button', { name: 'Cancelar' }));
        await openLink();
        expect(field('Token de acceso').value).toBe('');
        fill();
        submit();
        await within(dialog()).findByText(/Meta no está disponible/);
        const storage = JSON.stringify({ ...localStorage }) + JSON.stringify({ ...sessionStorage });
        expect(storage).not.toContain(TOKEN);
        expect(window.location.href).not.toContain(TOKEN);
        for (const spy of spies) {
            expect(JSON.stringify(spy.mock.calls)).not.toContain(TOKEN);
            spy.mockRestore();
        }
        expect(document.body.innerHTML).not.toContain(TOKEN);
    });

    it('no pasa por React Query: ni query ni mutation cache lo contienen', async () => {
        serve({ 7: { conn: () => connections([]), attention: false } });
        postMock.mockResolvedValueOnce(linked());
        const { QueryClient } = await import('@tanstack/react-query');
        const builds: InstanceType<typeof QueryClient>[] = [];
        const original = QueryClient.prototype.mount;
        const mount = vi.spyOn(QueryClient.prototype, 'mount').mockImplementation(function (this: InstanceType<typeof QueryClient>) {
            builds.push(this);
            return original.call(this);
        });
        render(<ClienteDetailContent client={client()} canLinkWhatsApp />);
        await openLink();
        fill();
        submit();
        await screen.findByText(/vinculado/);
        expect(builds.length).toBeGreaterThan(0);
        for (const queryClient of builds) {
            const queries = JSON.stringify(queryClient.getQueryCache().getAll().map((q) => [q.queryKey, q.state.data]));
            const mutations = JSON.stringify(queryClient.getMutationCache().getAll().map((m) => m.state));
            expect(queries).not.toContain(TOKEN);
            expect(mutations).not.toContain(TOKEN);
        }
        mount.mockRestore();
    });

    it('cambiar de cliente descarta el formulario y el token', async () => {
        serve({
            7: { conn: () => connections([]), attention: false },
            8: { conn: () => connections([], 8), attention: false },
        });
        const { rerender } = render(<ClienteDetailContent client={client(7)} canLinkWhatsApp />);
        await openLink();
        fill();
        rerender(<ClienteDetailContent client={client(8, 'Otra clínica')} canLinkWhatsApp />);
        await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
        await openLink();
        expect(within(dialog()).getByText('Otra clínica (ID 8)')).toBeInTheDocument();
        expect(field('Token de acceso').value).toBe('');
        expect(field('WABA ID').value).toBe('');
    });
});
