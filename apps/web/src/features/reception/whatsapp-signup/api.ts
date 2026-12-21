import { ApiError, apiGet, apiPost } from '@/lib/api/client';

import type {
    CancelBody,
    CompleteBody,
    EmbeddedSignupAttempt,
    EmbeddedSignupErrorBody,
    EmbeddedSignupReadiness,
    StartedAttempt,
    WhatsAppDisconnection,
} from './types';

const BASE = '/api/v1/whatsapp/embedded-signup/';

/**
 * Cliente del comercio. Igual que la configuración del agente (PROD-08C),
 * cada llamada fija `X-Business-Id` con el negocio de la pantalla: el backend
 * lo exige sin fallback, así que una pestaña con otro negocio activo nunca
 * escribe sobre este, y un intento nunca se completa contra otro negocio.
 */
export function embeddedSignupApi(businessId: number) {
    const options = { headers: { 'X-Business-Id': String(businessId) } };
    const attempt = (id: string) => `${BASE}attempts/${encodeURIComponent(id)}/`;
    return {
        key: ['reception', 'whatsapp-embedded-signup', businessId] as const,
        readiness: () => apiGet<EmbeddedSignupReadiness>(BASE, options),
        start: () => apiPost<StartedAttempt>(`${BASE}attempts/`, {}, options),
        status: (id: string) => apiGet<EmbeddedSignupAttempt>(attempt(id), options),
        complete: (id: string, body: CompleteBody) => apiPost<EmbeddedSignupAttempt>(`${attempt(id)}complete/`, body, options),
        cancel: (id: string, body: CancelBody) => apiPost<EmbeddedSignupAttempt>(`${attempt(id)}cancel/`, body, options),
        resume: (id: string) => apiPost<EmbeddedSignupAttempt>(`${attempt(id)}resume/`, {}, options),
        disconnect: (channelId: string) =>
            apiPost<WhatsAppDisconnection>(`${BASE}channels/${encodeURIComponent(channelId)}/disconnect/`, { confirm: true }, options),
    };
}

export type EmbeddedSignupApi = ReturnType<typeof embeddedSignupApi>;

/**
 * `complete` y `resume` responden 409/422 con el ESTADO del intento cuando
 * terminó fallido (no con un error normalizado). Se devuelve ese estado para
 * mostrarlo; cualquier otra cosa es un error del pedido.
 */
export function attemptFromError(error: unknown): EmbeddedSignupAttempt | null {
    if (!(error instanceof ApiError) || !error.payload || typeof error.payload !== 'object') return null;
    const payload = error.payload as Partial<EmbeddedSignupAttempt>;
    return typeof payload.attempt_id === 'string' && typeof payload.status === 'string'
        ? (payload as EmbeddedSignupAttempt)
        : null;
}

export function errorBodyOf(error: unknown): (EmbeddedSignupErrorBody & { httpStatus: number }) | null {
    if (!(error instanceof ApiError)) return null;
    const payload = (error.payload && typeof error.payload === 'object' ? error.payload : {}) as Record<string, unknown>;
    return {
        httpStatus: error.status,
        code: typeof payload.code === 'string' ? payload.code : `http_${error.status}`,
        retryable: payload.retryable === true,
        blockers: Array.isArray(payload.blockers) ? payload.blockers.filter((b): b is string => typeof b === 'string') : [],
    };
}
