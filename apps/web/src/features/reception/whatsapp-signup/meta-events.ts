/**
 * PROD-14 (PR 2) — Validación de los mensajes `WA_EMBEDDED_SIGNUP` que la
 * ventana de Meta envía con `postMessage`.
 *
 * Solo forma y origen: nada de esto prueba la vinculación. El backend verifica
 * en Meta todo lo que declara el navegador (el `FINISH` no confirma nada).
 * Cualquier mensaje que no cumpla exactamente la forma esperada se ignora.
 */
import type { FinishEvent } from './types';

export type ParsedSignupMessage =
    | {
          type: 'finish';
          event: FinishEvent;
          wabaId: string;
          /** Puede faltar en Coexistence según el ejemplo de Meta (pendiente de validar). */
          phoneNumberId: string | null;
          metaBusinessId: string | null;
      }
    | { type: 'cancel'; currentStep: string | null }
    | { type: 'error'; errorCode: string | null; sessionId: string | null };

const ID_RE = /^[0-9]{1,32}$/;
const SHORT_TEXT_RE = /^[\x20-\x7e]+$/;
const FINISH_EVENTS: readonly string[] = ['FINISH', 'FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING'];

/** `https` y `facebook.com` o un subdominio suyo; nunca un sufijo de texto. */
export function isTrustedMetaOrigin(origin: unknown): boolean {
    if (typeof origin !== 'string' || !origin) return false;
    let url: URL;
    try {
        url = new URL(origin);
    } catch {
        return false;
    }
    if (url.protocol !== 'https:' || url.port !== '' || url.username || url.password) return false;
    if (url.origin !== origin) return false;
    const host = url.hostname.toLowerCase();
    return host === 'facebook.com' || host.endsWith('.facebook.com');
}

function id(value: unknown): string | null {
    return typeof value === 'string' && ID_RE.test(value) ? value : null;
}

function shortText(value: unknown, limit: number): string | null {
    if (typeof value === 'number' && Number.isInteger(value)) value = String(value);
    return typeof value === 'string' && value.length <= limit && SHORT_TEXT_RE.test(value) ? value : null;
}

function asObject(raw: unknown): Record<string, unknown> | null {
    let value = raw;
    if (typeof raw === 'string') {
        if (raw.length > 8_192) return null;
        try {
            value = JSON.parse(raw);
        } catch {
            return null;
        }
    }
    return value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
}

export function parseSignupMessage(origin: unknown, raw: unknown): ParsedSignupMessage | null {
    if (!isTrustedMetaOrigin(origin)) return null;
    const message = asObject(raw);
    if (!message || message.type !== 'WA_EMBEDDED_SIGNUP' || typeof message.event !== 'string') return null;
    const data = asObject(message.data) ?? {};
    const event = message.event;

    if (FINISH_EVENTS.includes(event)) {
        const wabaId = id(data.waba_id);
        if (!wabaId) return null;
        const phoneRaw = data.phone_number_id;
        const phoneNumberId = id(phoneRaw);
        // Un valor presente pero mal formado invalida todo el mensaje.
        if (phoneRaw !== undefined && phoneRaw !== null && phoneNumberId === null) return null;
        return {
            type: 'finish',
            event: event as FinishEvent,
            wabaId,
            phoneNumberId,
            metaBusinessId: id(data.business_id),
        };
    }
    if (event === 'CANCEL') return { type: 'cancel', currentStep: shortText(data.current_step, 64) };
    if (event === 'ERROR') {
        return {
            type: 'error',
            errorCode: shortText(data.error_code ?? data.error_id, 32),
            sessionId: shortText(data.session_id, 128),
        };
    }
    return null;
}
