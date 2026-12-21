import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// PROD-14 (PR 2): conexión de WhatsApp por Embedded Signup en «Mi agente».
// SDK de Meta y backend simulados: ninguna llamada real a Meta.

vi.mock('@/lib/api/client', async (importOriginal) => ({
    ...(await importOriginal<typeof import('@/lib/api/client')>()),
    apiGet: vi.fn(),
    apiPost: vi.fn(),
}));

import { ApiError, apiGet, apiPost } from '@/lib/api/client';

import { whatsappSignupUiEnabled } from '../flags';
import { FACEBOOK_SDK_SCRIPT_ID, __resetFacebookSdkForTests, type FacebookLoginOptions, type FacebookLoginResponse } from '../meta-sdk';
import type { EmbeddedSignupAttempt, EmbeddedSignupReadiness, StartedAttempt } from '../types';
import { WhatsAppConnectionSection } from '../whatsapp-connection-section';

const getMock = vi.mocked(apiGet);
const postMock = vi.mocked(apiPost);

const BASE = '/api/v1/whatsapp/embedded-signup/';
const TOKEN = 'attempt-token-NOT-REAL-0123456789abcdef';
const CODE = 'AQD-fake-code-NOT-REAL-' + 'c'.repeat(40);
const FB_ORIGIN = 'https://www.facebook.com';
const META = { app_id: '2388667031614146', config_id: '1511215147599636', graph_version: 'v21.0', extras: { sessionInfoVersion: '3' } };

function readiness(overrides: Partial<EmbeddedSignupReadiness> = {}): EmbeddedSignupReadiness {
    return {
        contract_version: 1, enabled: true, coexistence_enabled: false, can_connect: true, blockers: [], meta: META,
        connection: { channels: [] }, active_attempt: null, ...overrides,
    };
}

function attempt(overrides: Partial<EmbeddedSignupAttempt> = {}): EmbeddedSignupAttempt {
    return {
        contract_version: 1, attempt_id: 'a-1', status: 'started', onboarding_mode: null, error: null, channel: null,
        steps: { registration: null, webhook: null }, expires_at: new Date(Date.now() + 15 * 60_000).toISOString(),
        resume_deadline: null, ...overrides,
    };
}

function started(overrides: Partial<StartedAttempt> = {}): StartedAttempt {
    return { ...attempt(), attempt_token: TOKEN, meta: META, ...overrides };
}

const completed = attempt({
    status: 'completed', onboarding_mode: 'cloud_api',
    channel: { id: 'ch-1', phone_number_id: '222', waba_id: '111', display_phone_number: '+54 9 11 5555-0000', verified_name: 'Clínica Sol' },
    steps: { registration: 'not_required', webhook: 'subscribed' },
});

type Login = { callback: (r: FacebookLoginResponse) => void; options: FacebookLoginOptions };
let logins: Login[] = [];
let readinessBody: EmbeddedSignupReadiness | Error = readiness();
let postHandlers: Record<string, (body: unknown) => unknown> = {};
const order: string[] = [];

function installFakeSdk() {
    window.FB = {
        init: vi.fn(),
        login: vi.fn((callback, options) => {
            order.push('FB.login');
            logins.push({ callback, options });
        }),
    };
}

let configBody: unknown = { config: null };

function routeGet(path: string) {
    if (path === '/api/v1/receptionist-config/') {
        return configBody instanceof Error ? Promise.reject(configBody) : Promise.resolve(configBody);
    }
    if (path === BASE) {
        if (readinessBody instanceof Error) return Promise.reject(readinessBody);
        return Promise.resolve(readinessBody);
    }
    const handler = postHandlers[`GET ${path}`];
    return handler ? Promise.resolve().then(() => handler(undefined)) : Promise.reject(new ApiError('x', 404, { code: 'attempt_not_found' }));
}

function routePost(path: string, body: unknown) {
    order.push(`POST ${path.replace(BASE, '')}`);
    const handler = postHandlers[path];
    if (!handler) return Promise.reject(new Error(`sin ruta ${path}`));
    return Promise.resolve().then(() => handler(body));
}

function renderSection(businessId = 1) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const Wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    const view = render(<WhatsAppConnectionSection businessId={businessId} />, { wrapper: Wrapper });
    return { ...view, rerenderWith: (id: number) => view.rerender(<WhatsAppConnectionSection businessId={id} />) };
}

function metaMessage(event: string, data: Record<string, unknown>, origin = FB_ORIGIN) {
    act(() => {
        window.dispatchEvent(new MessageEvent('message', { origin, data: JSON.stringify({ type: 'WA_EMBEDDED_SIGNUP', event, data }) }));
    });
}

function finish(extra: Record<string, unknown> = {}, origin?: string) {
    metaMessage('FINISH', { waba_id: '111', phone_number_id: '222', business_id: '333', ...extra }, origin);
}

function loginCallback(index: number, response: FacebookLoginResponse) {
    act(() => logins[index].callback(response));
}

async function clickConnect() {
    const button = await screen.findByRole('button', { name: 'Conectar WhatsApp Business' });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    await waitFor(() => expect(logins.length).toBeGreaterThan(0));
}

/** Deja correr promesas y temporizadores cortos dentro de act(). */
async function settle(ms = 50) {
    await act(async () => {
        await new Promise((r) => setTimeout(r, ms));
    });
}

function completeCalls() {
    return postMock.mock.calls.filter(([path]) => String(path).endsWith('/complete/'));
}

beforeEach(() => {
    __resetFacebookSdkForTests();
    logins = [];
    order.length = 0;
    readinessBody = readiness();
    configBody = new ApiError('x', 404, {});
    postHandlers = {
        [`${BASE}attempts/`]: () => started(),
        [`${BASE}attempts/a-1/complete/`]: () => completed,
        [`${BASE}attempts/a-1/cancel/`]: () => attempt({ status: 'canceled', error: { code: 'signup_canceled', retryable: false, step: null } }),
    };
    getMock.mockReset();
    postMock.mockReset();
    getMock.mockImplementation((path: string) => routeGet(path) as never);
    postMock.mockImplementation((path: string, body?: unknown) => routePost(path, body) as never);
    installFakeSdk();
});

afterEach(() => {
    __resetFacebookSdkForTests();
    localStorage.clear();
    sessionStorage.clear();
    vi.unstubAllEnvs();
});

describe('bandera, disponibilidad y permisos', () => {
    it('la bandera del frontend está apagada por defecto', () => {
        vi.stubEnv('NEXT_PUBLIC_WHATSAPP_EMBEDDED_SIGNUP_ENABLED', '');
        expect(whatsappSignupUiEnabled()).toBe(false);
        vi.stubEnv('NEXT_PUBLIC_WHATSAPP_EMBEDDED_SIGNUP_ENABLED', 'true');
        expect(whatsappSignupUiEnabled()).toBe(true);
    });

    it('backend apagado (404): no renderiza nada ni carga el SDK', async () => {
        delete window.FB;
        readinessBody = new ApiError('Not found', 404);
        const { container } = renderSection();
        await waitFor(() => expect(getMock).toHaveBeenCalled());
        await waitFor(() => expect(container).toBeEmptyDOMElement());
        expect(document.getElementById(FACEBOOK_SDK_SCRIPT_ID)).toBeNull();
    });

    it('fija X-Business-Id del negocio de la pantalla', async () => {
        renderSection(7);
        await screen.findByRole('button', { name: 'Conectar WhatsApp Business' });
        expect(getMock).toHaveBeenCalledWith(BASE, { headers: { 'X-Business-Id': '7' } });
    });

    it('sin permiso (403): mensaje claro, sin botón ni SDK', async () => {
        delete window.FB;
        readinessBody = new ApiError('Forbidden', 403, { code: 'permission_denied' });
        renderSection();
        expect(await screen.findByText(/Solo el dueño o un administrador/)).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: /Conectar/ })).not.toBeInTheDocument();
        expect(document.getElementById(FACEBOOK_SDK_SCRIPT_ID)).toBeNull();
    });

    it('comercio no elegible y atención automática activa: impedimentos, sin botón ni SDK', async () => {
        delete window.FB;
        readinessBody = readiness({ can_connect: false, blockers: ['client_not_eligible', 'automatic_attention_must_be_paused'] });
        renderSection();
        expect(await screen.findByText('Todavía no podés conectar WhatsApp')).toBeInTheDocument();
        expect(screen.getByText(/Tu plan de Recepcionista IA todavía no permite/)).toBeInTheDocument();
        expect(screen.getByText(/la atención automática tiene que estar pausada/)).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: /Conectar/ })).not.toBeInTheDocument();
        expect(document.getElementById(FACEBOOK_SDK_SCRIPT_ID)).toBeNull();
    });

    it('configuración pública incompleta: no ofrece conectar', async () => {
        readinessBody = readiness({ meta: { ...META, config_id: null } });
        renderSection();
        expect(await screen.findByText('Sin conectar')).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: /Conectar/ })).not.toBeInTheDocument();
    });

    it('error al consultar: reintentar', async () => {
        readinessBody = new ApiError('boom', 500);
        renderSection();
        expect(await screen.findByText(/No pudimos consultar la conexión/)).toBeInTheDocument();
        readinessBody = readiness();
        fireEvent.click(screen.getByRole('button', { name: 'Reintentar' }));
        expect(await screen.findByRole('button', { name: 'Conectar WhatsApp Business' })).toBeInTheDocument();
    });
});

describe('SDK de Meta', () => {
    it('falla la carga: aviso y reintento', async () => {
        delete window.FB;
        renderSection();
        await waitFor(() => expect(document.getElementById(FACEBOOK_SDK_SCRIPT_ID)).not.toBeNull());
        act(() => {
            (document.getElementById(FACEBOOK_SDK_SCRIPT_ID) as HTMLScriptElement).onerror?.(new Event('error'));
        });
        expect(await screen.findByText('No pudimos preparar la conexión')).toBeInTheDocument();
        fireEvent.click(screen.getByRole('button', { name: 'Reintentar' }));
        await waitFor(() => expect(document.getElementById(FACEBOOK_SDK_SCRIPT_ID)).not.toBeNull());
        installFakeSdk();
        act(() => window.fbAsyncInit?.());
        await waitFor(() => expect(screen.getByRole('button', { name: 'Conectar WhatsApp Business' })).toBeEnabled());
    });

    it('usa la configuración del backend en FB.init y FB.login', async () => {
        renderSection();
        await clickConnect();
        expect(window.FB?.init).toHaveBeenCalledWith(expect.objectContaining({ appId: META.app_id, version: 'v21.0' }));
        expect(logins[0].options).toEqual({
            config_id: META.config_id, response_type: 'code', override_default_response_type: true,
            extras: { setup: {}, sessionInfoVersion: '3' },
        });
    });

    it('Coexistence habilitada: featureType llega desde el backend', async () => {
        const coexMeta = { ...META, extras: { sessionInfoVersion: '3', featureType: 'whatsapp_business_app_onboarding' } };
        readinessBody = readiness({ coexistence_enabled: true, meta: coexMeta });
        postHandlers[`${BASE}attempts/`] = () => started({ meta: coexMeta });
        renderSection();
        expect(await screen.findByText(/podés conectarlo y seguir usando la app/)).toBeInTheDocument();
        await clickConnect();
        expect(logins[0].options.extras).toEqual({ setup: {}, sessionInfoVersion: '3', featureType: 'whatsapp_business_app_onboarding' });
    });

    it('Coexistence deshabilitada: pide un número fuera de la app', async () => {
        renderSection();
        expect(await screen.findByText('Usá un número que no esté en uso en la app WhatsApp Business.')).toBeInTheDocument();
    });
});

describe('flujo completo', () => {
    it('inicia el intento ANTES de abrir Meta y completa con callback → evento', async () => {
        renderSection();
        await clickConnect();
        expect(order).toEqual(['POST attempts/', 'FB.login']);
        expect(screen.getByText('Continuá en la ventana de Meta')).toBeInTheDocument();
        loginCallback(0, { authResponse: { code: CODE } });
        expect(completeCalls()).toHaveLength(0);
        finish();
        await waitFor(() => expect(completeCalls()).toHaveLength(1));
        expect(completeCalls()[0]).toEqual([
            `${BASE}attempts/a-1/complete/`,
            { code: CODE, event: 'FINISH', waba_id: '111', phone_number_id: '222', meta_business_id: '333', attempt_token: TOKEN },
            { headers: { 'X-Business-Id': '1' } },
        ]);
        expect(await screen.findByText(/quedó vinculado a Mi Rubro/)).toBeInTheDocument();
        expect(screen.getByText('+54 9 11 5555-0000')).toBeInTheDocument();
        expect(screen.getAllByText('Cuenta vinculada')).toHaveLength(2); // distintivo + panel
        expect(screen.queryByText('Sin conectar')).not.toBeInTheDocument();
    });

    it('evento → callback produce el mismo resultado', async () => {
        renderSection();
        await clickConnect();
        finish();
        expect(completeCalls()).toHaveLength(0);
        loginCallback(0, { authResponse: { code: CODE } });
        expect(await screen.findByText(/quedó vinculado a Mi Rubro/)).toBeInTheDocument();
        expect(completeCalls()).toHaveLength(1);
    });

    it('no muestra éxito mientras el backend verifica', async () => {
        let resolve!: (value: EmbeddedSignupAttempt) => void;
        postHandlers[`${BASE}attempts/a-1/complete/`] = () => new Promise((r) => { resolve = r; });
        renderSection();
        await clickConnect();
        finish();
        loginCallback(0, { authResponse: { code: CODE } });
        expect(await screen.findByText('Verificando la conexión')).toBeInTheDocument();
        expect(screen.queryByText(/quedó vinculado a Mi Rubro/)).not.toBeInTheDocument();
        await act(async () => resolve(completed));
        expect(await screen.findByText(/quedó vinculado a Mi Rubro/)).toBeInTheDocument();
    });

    it('múltiples clics: un solo intento y una sola ventana', async () => {
        renderSection();
        const button = await screen.findByRole('button', { name: 'Conectar WhatsApp Business' });
        await waitFor(() => expect(button).toBeEnabled());
        fireEvent.click(button);
        fireEvent.click(button);
        fireEvent.click(button);
        await waitFor(() => expect(logins).toHaveLength(1));
        expect(postMock.mock.calls.filter(([path]) => path === `${BASE}attempts/`)).toHaveLength(1);
    });

    it('eventos duplicados: un solo complete', async () => {
        renderSection();
        await clickConnect();
        finish();
        finish();
        loginCallback(0, { authResponse: { code: CODE } });
        loginCallback(0, { authResponse: { code: CODE } });
        finish();
        expect(await screen.findByText(/quedó vinculado a Mi Rubro/)).toBeInTheDocument();
        expect(completeCalls()).toHaveLength(1);
    });

    it('origen no autorizado y mensajes incompletos se ignoran', async () => {
        renderSection();
        await clickConnect();
        finish({}, 'https://evilfacebook.com');
        finish({}, 'http://www.facebook.com');
        metaMessage('FINISH', { phone_number_id: '222' });
        metaMessage('FINISH', { waba_id: 'abc', phone_number_id: '222' });
        act(() => {
            window.dispatchEvent(new MessageEvent('message', { origin: FB_ORIGIN, data: 'no-json' }));
        });
        loginCallback(0, { authResponse: { code: CODE } });
        await settle();
        expect(completeCalls()).toHaveLength(0);
        expect(screen.getByText('Continuá en la ventana de Meta')).toBeInTheDocument();
        finish();
        expect(await screen.findByText(/quedó vinculado a Mi Rubro/)).toBeInTheDocument();
    });

    it('CANCEL de Meta: avisa al backend con el token y muestra la cancelación', async () => {
        renderSection();
        await clickConnect();
        metaMessage('CANCEL', { current_step: 'PHONE_NUMBER_SETUP' });
        expect(await screen.findByText('Conexión cancelada')).toBeInTheDocument();
        const cancel = postMock.mock.calls.find(([path]) => String(path).endsWith('/cancel/'));
        expect(cancel?.[1]).toEqual({ event: 'CANCEL', current_step: 'PHONE_NUMBER_SETUP', attempt_token: TOKEN });
        loginCallback(0, { authResponse: { code: CODE } });
        finish();
        await settle();
        expect(completeCalls()).toHaveLength(0);
    });

    it('ERROR de Meta: error recuperable', async () => {
        renderSection();
        await clickConnect();
        metaMessage('ERROR', { error_code: '1234', session_id: 'sess', error_message: 'algo interno' });
        expect(await screen.findByText('La ventana de Meta informó un error')).toBeInTheDocument();
        expect(screen.queryByText(/algo interno/)).not.toBeInTheDocument();
        fireEvent.click(screen.getByRole('button', { name: 'Volver a empezar' }));
        expect(await screen.findByRole('button', { name: 'Conectar WhatsApp Business' })).toBeInTheDocument();
    });

    it('ventana cerrada o bloqueada: reabre con el MISMO intento y sigue', async () => {
        renderSection();
        await clickConnect();
        loginCallback(0, { status: 'unknown', authResponse: null });
        expect(await screen.findByText('La conexión no se completó', {}, { timeout: 4000 })).toBeInTheDocument();
        expect(screen.getByText(/ventanas emergentes/)).toBeInTheDocument();
        fireEvent.click(screen.getByRole('button', { name: 'Volver a abrir la ventana de Meta' }));
        await waitFor(() => expect(logins).toHaveLength(2));
        expect(postMock.mock.calls.filter(([path]) => path === `${BASE}attempts/`)).toHaveLength(1);
        // Respuesta tardía de la PRIMERA ventana: se ignora.
        loginCallback(0, { authResponse: { code: 'AQD-old-code-NOT-REAL-' + 'o'.repeat(40) } });
        finish();
        loginCallback(1, { authResponse: { code: CODE } });
        expect(await screen.findByText(/quedó vinculado a Mi Rubro/)).toBeInTheDocument();
        expect(completeCalls()).toHaveLength(1);
        expect((completeCalls()[0][1] as { code: string }).code).toBe(CODE);
    });

    it('cancelar desde el panel mientras Meta está abierta', async () => {
        renderSection();
        await clickConnect();
        fireEvent.click(screen.getByRole('button', { name: 'Cancelar' }));
        expect(await screen.findByText('Conexión cancelada')).toBeInTheDocument();
        loginCallback(0, { authResponse: { code: CODE } });
        finish();
        await settle();
        expect(completeCalls()).toHaveLength(0);
    });

    it('intento vencido antes de completar: no envía el code', async () => {
        postHandlers[`${BASE}attempts/`] = () => started({ expires_at: new Date(Date.now() + 150).toISOString() });
        renderSection();
        await clickConnect();
        expect(await screen.findByText('El tiempo para conectar venció', {}, { timeout: 2000 })).toBeInTheDocument();
        loginCallback(0, { authResponse: { code: CODE } });
        finish();
        await settle();
        expect(completeCalls()).toHaveLength(0);
    });

    it('cambio de comercio durante la autorización: nada se completa', async () => {
        const view = renderSection(1);
        await clickConnect();
        view.rerenderWith(2);
        loginCallback(0, { authResponse: { code: CODE } });
        finish();
        await settle();
        expect(completeCalls()).toHaveLength(0);
        await screen.findByRole('button', { name: 'Conectar WhatsApp Business' });
        expect(getMock).toHaveBeenCalledWith(BASE, { headers: { 'X-Business-Id': '2' } });
    });

    it('Coexistence sin número en el evento: no completa', async () => {
        renderSection();
        await clickConnect();
        metaMessage('FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING', { waba_id: '111' });
        loginCallback(0, { authResponse: { code: CODE } });
        expect(await screen.findByText(/Meta no informó qué número elegiste/)).toBeInTheDocument();
        expect(completeCalls()).toHaveLength(0);
    });
});

describe('resultados del backend', () => {
    async function runToComplete() {
        renderSection();
        await clickConnect();
        finish();
        loginCallback(0, { authResponse: { code: CODE } });
    }

    it('parcial (202) reanudable: acción requerida y reanudación', async () => {
        postHandlers[`${BASE}attempts/a-1/complete/`] = () =>
            attempt({ status: 'linked', error: { code: 'webhook_subscription_unconfirmed', retryable: true, step: 'subscribe' } });
        postHandlers[`${BASE}attempts/a-1/resume/`] = () => completed;
        await runToComplete();
        expect(await screen.findByText('La conexión necesita un paso más')).toBeInTheDocument();
        expect(screen.queryByText(/quedó vinculado a Mi Rubro/)).not.toBeInTheDocument();
        fireEvent.click(screen.getByRole('button', { name: 'Retomar conexión' }));
        expect(await screen.findByText(/quedó vinculado a Mi Rubro/)).toBeInTheDocument();
    });

    it('parcial no reanudable: deriva al equipo, sin botón de retomar', async () => {
        postHandlers[`${BASE}attempts/a-1/complete/`] = () =>
            attempt({ status: 'exchanged', error: { code: 'registration_state_unknown', retryable: false, step: 'register' } });
        await runToComplete();
        expect(await screen.findByText(/falta activarlo para enviar mensajes/)).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Retomar conexión' })).not.toBeInTheDocument();
    });

    it('fallo definitivo (409 con estado): mensaje del código, nunca el detalle técnico', async () => {
        postHandlers[`${BASE}attempts/a-1/complete/`] = () => {
            throw new ApiError('waba conflict internal', 409, attempt({ status: 'failed', error: { code: 'waba_shared_with_other_client', retryable: false, step: 'verify' } }));
        };
        await runToComplete();
        expect(await screen.findByText('No se pudo conectar WhatsApp')).toBeInTheDocument();
        expect(screen.getByText(/ya está en uso en otra cuenta de Mi Rubro/)).toBeInTheDocument();
        expect(screen.queryByText(/internal/)).not.toBeInTheDocument();
    });

    it('vencido en el servidor', async () => {
        postHandlers[`${BASE}attempts/a-1/complete/`] = () => {
            throw new ApiError('x', 409, { code: 'attempt_expired', detail: 'El intento venció', field: null, retryable: false });
        };
        await runToComplete();
        expect(await screen.findByText('El tiempo para conectar venció')).toBeInTheDocument();
    });

    it('code ya usado: consulta el estado real en vez de suponer', async () => {
        postHandlers[`${BASE}attempts/a-1/complete/`] = () => {
            throw new ApiError('x', 409, { code: 'code_already_used', retryable: false });
        };
        postHandlers[`GET ${BASE}attempts/a-1/`] = () => completed;
        await runToComplete();
        expect(await screen.findByText(/quedó vinculado a Mi Rubro/)).toBeInTheDocument();
    });

    it('procesándose: consulta el estado hasta confirmar', async () => {
        postHandlers[`${BASE}attempts/a-1/complete/`] = () => attempt({ status: 'exchanging' });
        let calls = 0;
        postHandlers[`GET ${BASE}attempts/a-1/`] = () => (++calls < 2 ? attempt({ status: 'exchanging' }) : completed);
        await runToComplete();
        expect(await screen.findByText('Estamos terminando de conectar tu número')).toBeInTheDocument();
        expect(await screen.findByText(/quedó vinculado a Mi Rubro/, {}, { timeout: 8000 })).toBeInTheDocument();
    }, 12_000);

    it('límite de pedidos (429) al iniciar', async () => {
        postHandlers[`${BASE}attempts/`] = () => {
            throw new ApiError('x', 429, {});
        };
        renderSection();
        const button = await screen.findByRole('button', { name: 'Conectar WhatsApp Business' });
        await waitFor(() => expect(button).toBeEnabled());
        fireEvent.click(button);
        expect(await screen.findByText(/Esperá un minuto/)).toBeInTheDocument();
        expect(logins).toHaveLength(0);
    });

    it('impedimento que aparece al iniciar (409 not_ready): lista y no abre Meta', async () => {
        postHandlers[`${BASE}attempts/`] = () => {
            throw new ApiError('x', 409, { code: 'embedded_signup_not_ready', blockers: ['automatic_attention_must_be_paused'] });
        };
        renderSection();
        const button = await screen.findByRole('button', { name: 'Conectar WhatsApp Business' });
        await waitFor(() => expect(button).toBeEnabled());
        fireEvent.click(button);
        expect(await screen.findByText(/tiene que estar pausada/)).toBeInTheDocument();
        expect(logins).toHaveLength(0);
    });
});

describe('estado persistido en el servidor', () => {
    it('número conectado: lo muestra y no ofrece conectar otro', async () => {
        readinessBody = readiness({
            connection: { channels: [{ id: 'c', display_phone_number: '+54 9 11 4444-0000', verified_name: 'Clínica Sol', onboarding_mode: 'cloud_api', source: 'embedded_signup', status: 'active' }] },
        });
        renderSection();
        expect(await screen.findByText('+54 9 11 4444-0000')).toBeInTheDocument();
        expect(screen.getAllByText('Cuenta vinculada')).toHaveLength(2); // distintivo + número
        expect(screen.getByText(/no una verificación en tiempo real con Meta/)).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: /Conectar/ })).not.toBeInTheDocument();
        expect(screen.getByText(/Para cambiar o quitar el número/)).toBeInTheDocument();
    });

    it('número en Coexistence: aclara que la atención automática no está disponible', async () => {
        readinessBody = readiness({
            coexistence_enabled: true,
            connection: { channels: [{ id: 'c', display_phone_number: '+54 9 11 4444-0000', verified_name: null, onboarding_mode: 'coexistence', source: 'embedded_signup', status: 'active' }] },
        });
        renderSection();
        expect(await screen.findByText('Compartido con la app WhatsApp Business')).toBeInTheDocument();
        expect(screen.getByText(/la atención automática no está\s+disponible para números compartidos/)).toBeInTheDocument();
    });

    it('número con problema: requiere atención', async () => {
        readinessBody = readiness({
            connection: { channels: [{ id: 'c', display_phone_number: null, verified_name: null, onboarding_mode: null, source: 'assisted', status: 'attention_required' }] },
        });
        renderSection();
        expect(await screen.findAllByText('Requiere atención')).not.toHaveLength(0);
    });

    it('alta parcial tras recargar: se retoma desde el panel', async () => {
        readinessBody = readiness({ active_attempt: attempt({ attempt_id: 'a-9', status: 'linked', error: { code: 'webhook_subscription_unconfirmed', retryable: true, step: 'subscribe' } }) });
        postHandlers[`${BASE}attempts/a-9/resume/`] = () => ({ ...completed, attempt_id: 'a-9' });
        renderSection();
        expect(await screen.findAllByText('Vinculación pendiente')).toHaveLength(2);
        fireEvent.click(screen.getByRole('button', { name: 'Retomar conexión' }));
        expect(await screen.findByText(/quedó vinculado a Mi Rubro/)).toBeInTheDocument();
        expect(postMock).toHaveBeenCalledWith(`${BASE}attempts/a-9/resume/`, {}, { headers: { 'X-Business-Id': '1' } });
    });

    it('alta procesándose en el servidor', async () => {
        readinessBody = readiness({ active_attempt: attempt({ status: 'exchanging' }) });
        renderSection();
        expect(await screen.findByText('Estamos terminando de conectar tu número')).toBeInTheDocument();
        expect(screen.getByText('Vinculación pendiente')).toBeInTheDocument();
    });
});

describe('datos sensibles', () => {
    it('ni el token de intento ni el code quedan en storage, DOM o consola', async () => {
        const spies = (['log', 'info', 'warn', 'error', 'debug'] as const).map((level) => vi.spyOn(console, level));
        renderSection();
        await clickConnect();
        finish();
        loginCallback(0, { authResponse: { code: CODE } });
        await screen.findByText(/quedó vinculado a Mi Rubro/);
        const persisted = JSON.stringify({ ...localStorage }) + JSON.stringify({ ...sessionStorage }) + document.cookie;
        for (const secret of [TOKEN, CODE]) {
            expect(persisted).not.toContain(secret);
            expect(document.body.innerHTML).not.toContain(secret);
            for (const spy of spies) expect(JSON.stringify(spy.mock.calls)).not.toContain(secret);
        }
        expect(localStorage.length + sessionStorage.length).toBe(0);
        spies.forEach((spy) => spy.mockRestore());
    });
});

describe('correlación de eventos con la ventana de Meta', () => {
    type Popup = Window;
    const popups: Popup[] = [];

    /** SDK que, como el real (supuesto pendiente de validar), abre la ventana con window.open dentro de FB.login. */
    function installPopupSdk() {
        vi.spyOn(window, 'open').mockImplementation(() => {
            const frame = document.createElement('iframe');
            document.body.appendChild(frame);
            const popup = frame.contentWindow as Window;
            popups.push(popup);
            return popup;
        });
        window.FB = {
            init: vi.fn(),
            login: vi.fn((callback, options) => {
                window.open('https://www.facebook.com/v21.0/dialog/oauth', 'fb', 'popup');
                logins.push({ callback, options });
            }),
        };
    }

    function messageFrom(source: MessageEventSource | null, event: string, data: Record<string, unknown>) {
        act(() => {
            window.dispatchEvent(new MessageEvent('message', {
                origin: FB_ORIGIN, source, data: JSON.stringify({ type: 'WA_EMBEDDED_SIGNUP', event, data }),
            }));
        });
    }

    beforeEach(() => {
        popups.length = 0;
    });

    afterEach(() => {
        vi.restoreAllMocks();
        document.querySelectorAll('iframe').forEach((frame) => frame.remove());
    });

    it('un FINISH tardío de la ventana 1 no se combina con el code de la ventana 2', async () => {
        installPopupSdk();
        renderSection();
        await clickConnect();
        loginCallback(0, { status: 'unknown', authResponse: null }); // la ventana 1 se cierra sin code
        fireEvent.click(await screen.findByRole('button', { name: 'Volver a abrir la ventana de Meta' }, { timeout: 4000 }));
        await waitFor(() => expect(logins).toHaveLength(2));
        expect(popups).toHaveLength(2);
        // Llega tarde el FINISH de la ventana 1 (otra cuenta), y otros sin ventana identificable.
        messageFrom(popups[0], 'FINISH', { waba_id: '999', phone_number_id: '998' });
        messageFrom(null, 'FINISH', { waba_id: '777', phone_number_id: '776' });
        messageFrom(window, 'FINISH', { waba_id: '555', phone_number_id: '554' });
        loginCallback(1, { authResponse: { code: CODE } });
        await settle();
        expect(completeCalls()).toHaveLength(0); // ningún FINISH aceptado todavía
        messageFrom(popups[1], 'FINISH', { waba_id: '111', phone_number_id: '222' });
        expect(await screen.findByText(/quedó vinculado a Mi Rubro/)).toBeInTheDocument();
        expect(completeCalls()).toHaveLength(1);
        expect(completeCalls()[0][1]).toMatchObject({ code: CODE, waba_id: '111', phone_number_id: '222' });
    });

    it('un CANCEL de otra ventana no cancela la apertura actual', async () => {
        installPopupSdk();
        renderSection();
        await clickConnect();
        messageFrom(window, 'CANCEL', { current_step: 'X' });
        await settle();
        expect(screen.getByText('Continuá en la ventana de Meta')).toBeInTheDocument();
        expect(postMock.mock.calls.some(([path]) => String(path).endsWith('/cancel/'))).toBe(false);
    });

    it('sin referencia a la ventana: no se abre otra hasta que la anterior termina', async () => {
        renderSection(); // SDK simulado que NO usa window.open: no hay ventana identificable
        await clickConnect();
        fireEvent.click(screen.getByRole('button', { name: 'Cancelar' }));
        expect(await screen.findByText('Conexión cancelada')).toBeInTheDocument();
        fireEvent.click(screen.getByRole('button', { name: 'Volver a empezar' }));
        const connect = await screen.findByRole('button', { name: 'Conectar WhatsApp Business' });
        expect(connect).toBeDisabled();
        expect(screen.getByText(/La ventana anterior de Meta sigue abierta/)).toBeInTheDocument();
        // Un FINISH de esa ventana que llega ahora no tiene a dónde ir.
        finish({ waba_id: '999', phone_number_id: '998' });
        loginCallback(0, { authResponse: { code: 'AQD-old-code-NOT-REAL-' + 'o'.repeat(40) } }); // la ventana 1 termina
        await waitFor(() => expect(connect).toBeEnabled());
        expect(screen.queryByText(/La ventana anterior de Meta sigue abierta/)).not.toBeInTheDocument();
        postHandlers[`${BASE}attempts/`] = () => started({ attempt_id: 'a-2' });
        postHandlers[`${BASE}attempts/a-2/complete/`] = () => ({ ...completed, attempt_id: 'a-2' });
        fireEvent.click(connect);
        await waitFor(() => expect(logins).toHaveLength(2));
        finish();
        loginCallback(1, { authResponse: { code: CODE } });
        expect(await screen.findByText(/quedó vinculado a Mi Rubro/)).toBeInTheDocument();
        expect(completeCalls()).toHaveLength(1);
        expect(completeCalls()[0][0]).toBe(`${BASE}attempts/a-2/complete/`);
        expect(completeCalls()[0][1]).toMatchObject({ code: CODE, waba_id: '111', phone_number_id: '222' });
    });

    it('cancelar desde el panel cierra la ventana identificada; desmontar también', async () => {
        installPopupSdk();
        const view = renderSection();
        await clickConnect();
        const close = vi.spyOn(popups[0], 'close');
        fireEvent.click(screen.getByRole('button', { name: 'Cancelar' }));
        expect(close).toHaveBeenCalled();
        fireEvent.click(await screen.findByRole('button', { name: 'Volver a empezar' }));
        loginCallback(0, { authResponse: null });
        const connect = await screen.findByRole('button', { name: 'Conectar WhatsApp Business' });
        await waitFor(() => expect(connect).toBeEnabled());
        fireEvent.click(connect);
        await waitFor(() => expect(popups).toHaveLength(2));
        const close2 = vi.spyOn(popups[1], 'close');
        view.unmount();
        expect(close2).toHaveBeenCalled();
    });
});

describe('estado de la atención automática', () => {
    it.each([
        [true, 'Habilitada'],
        [false, 'Pausada'],
    ])('automatic_attention_enabled=%s → «%s»', async (value, label) => {
        configBody = { config: { automatic_attention_enabled: value } };
        renderSection();
        expect(await screen.findByText('Atención automática:')).toBeInTheDocument();
        expect(screen.getByText(label)).toBeInTheDocument();
    });

    it('sin el dato: estado desconocido, nunca habilitada', async () => {
        configBody = { config: null };
        renderSection();
        expect(await screen.findByText('Estado desconocido')).toBeInTheDocument();
        expect(screen.queryByText('Habilitada')).not.toBeInTheDocument();
    });

    it('si no se pudo leer, no se muestra nada', async () => {
        configBody = new ApiError('x', 403, {});
        renderSection();
        await screen.findByRole('button', { name: 'Conectar WhatsApp Business' });
        await settle();
        expect(screen.queryByText('Atención automática:')).not.toBeInTheDocument();
    });
});
