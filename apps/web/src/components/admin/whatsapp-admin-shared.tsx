'use client';

import { errorCode } from '@/features/reception/receptionist-config-form';
import { ApiError } from '@/lib/api/client';

/**
 * Piezas compartidas por las operaciones WhatsApp de Platform Admin
 * (vincular 10D1, verificar / suscribir / rotar 10D2): campos de credencial,
 * su validación y la tabla de errores del backend (10C1–10C3A).
 */

export const REASON_MAX = 255;
export const ID_PATTERN = /^\d{1,32}$/;
export const TOKEN_PATTERN = /^[\x21-\x7e]{20,4096}$/;

export type Field = 'waba_id' | 'phone_number_id' | 'access_token' | 'reason';
export type FieldErrors = Partial<Record<Field, string>>;
export type Failure = { text: string; fields?: FieldErrors; recheck?: boolean };
export type CredentialValues = { access_token: string; reason: string };

const PAUSE = 'La atención automática está habilitada. Pausala desde «Preparación del agente» y volvé a intentar.';
const RECHECK = 'El resultado en Meta puede haber cambiado: usá «Verificar en Meta» para comprobarlo antes de reintentar.';

/** Códigos documentados → texto propio. Nunca se muestra texto de Meta ni de otros comercios. */
const MESSAGES: Record<string, Failure> = {
    automatic_attention_must_be_paused: { text: PAUSE },
    phone_number_unavailable: { text: 'Ese número no está disponible para vincular a este cliente.' },
    channel_waba_mismatch: { text: 'Este número ya está vinculado a este cliente con otra WABA.' },
    channel_agent_instance_mismatch: { text: 'Este número ya está vinculado con otra instancia del agente.' },
    channel_credential_conflict: {
        text: 'El número ya tiene otra credencial. Reemplazarla es una rotación explícita, no una nueva vinculación.',
    },
    channel_changed_concurrently: {
        text: 'La conexión o su credencial cambiaron mientras se operaba. Revisá el estado actualizado y volvé a intentar.',
    },
    phone_platform_not_supported: {
        text: 'El número no opera con WhatsApp Cloud API.',
        fields: { phone_number_id: 'Número no compatible con Cloud API.' },
    },
    phone_number_not_in_waba: {
        text: 'Meta indica que el número no pertenece a esa WABA.',
        fields: { phone_number_id: 'No pertenece a la WABA indicada.' },
    },
    resource_scope_not_granted: { text: 'El token no cubre esa WABA.', fields: { waba_id: 'El token no tiene alcance sobre esta WABA.' } },
    resource_scope_unverified: { text: 'No se pudo comprobar el alcance del token sobre la WABA.' },
    resource_not_found: { text: 'Meta no encontró la WABA.', fields: { waba_id: 'WABA no encontrada.' } },
    permission_denied: { text: 'Meta negó el acceso a la WABA con ese token.' },
    token_invalid: { text: 'Meta rechazó el token.', fields: { access_token: 'Token rechazado por Meta.' } },
    token_expired: { text: 'El token está vencido.', fields: { access_token: 'Token vencido.' } },
    data_access_expired: { text: 'El acceso a datos del token está vencido.', fields: { access_token: 'Acceso a datos vencido.' } },
    token_app_mismatch: {
        text: 'El token no pertenece a la aplicación de Mi Rubro.',
        fields: { access_token: 'Token de otra aplicación.' },
    },
    permissions_missing: { text: 'Al token le faltan permisos de WhatsApp.', fields: { access_token: 'Faltan permisos.' } },
    whatsapp_authorization_expired: { text: 'La autorización está vencida. Rotá la credencial para recuperarla.' },
    whatsapp_authorization_invalid: { text: 'La autorización está marcada como inválida. Rotá la credencial para recuperarla.' },
    whatsapp_authorization_revoked: { text: 'La autorización está revocada: no se puede usar ni rotar.' },
    whatsapp_authorization_missing: { text: 'El canal no tiene autorización.' },
    whatsapp_waba_missing: { text: 'Un canal no tiene WABA asociada.' },
    channel_not_active: { text: 'El canal está desactivado.' },
    channel_not_found: { text: 'El canal ya no pertenece a este cliente.' },
    authorization_not_found: { text: 'La autorización ya no pertenece a este cliente.' },
    authorization_without_active_channels: { text: 'La autorización no tiene canales activos que verificar.' },
    platform_authorization_not_supported: { text: 'El canal usa una autorización de plataforma: no se opera desde acá.' },
    agent_instance_disabled: { text: 'La instancia del agente del canal está deshabilitada.' },
    webhook_override_configured: {
        text: 'La WABA tiene un callback alternativo configurado por otra integración. Mi Rubro no lo sobrescribe.',
    },
    waba_shared_with_other_client: { text: 'La WABA alcanza números que no son de este cliente. No se suscribió.' },
    webhook_subscription_unconfirmed: { text: `Meta no confirmó la suscripción. ${RECHECK}`, recheck: true },
    webhook_subscribed_not_recorded: {
        text: `Meta confirmó la suscripción pero Mi Rubro no pudo registrarla. ${RECHECK}`, recheck: true,
    },
    invalid_token: { text: 'Revisá el token.', fields: { access_token: 'Formato de token inválido.' } },
    invalid_reason: { text: 'Revisá el motivo.', fields: { reason: `Indicá un motivo de 1 a ${REASON_MAX} caracteres.` } },
    client_not_found: { text: 'El cliente ya no tiene Recepcionista IA aplicable.' },
    agent_instance_not_configured: { text: 'La instancia compartida del agente no está configurada en Mi Rubro.' },
    agent_instance_unavailable: { text: 'La instancia compartida del agente no está disponible.' },
    meta_not_configured: { text: 'La integración con Meta no está configurada en Mi Rubro.' },
    meta_unavailable: { text: 'Meta no está disponible en este momento. Intentá nuevamente más tarde.' },
    meta_rate_limited: { text: 'Meta limitó las consultas. Intentá nuevamente más tarde.' },
};

type FailureTexts = { forbidden?: string; unavailable?: string; fallback?: string };

export function whatsAppFailure(error: unknown, texts: FailureTexts = {}): Failure {
    const code = errorCode(error);
    if (code && MESSAGES[code]) return MESSAGES[code];
    const status = error instanceof ApiError ? error.status : 0;
    if (status === 400 && code) {
        const field = (error as ApiError).payload as { field?: unknown } | undefined;
        const name = typeof field?.field === 'string' ? (field.field as Field) : undefined;
        return { text: 'Revisá los datos ingresados.', fields: name ? { [name]: 'Campo inválido.' } : undefined };
    }
    if (status === 403) return { text: texts.forbidden ?? 'Solo un superadmin puede operar las conexiones WhatsApp.' };
    if (status === 404) return { text: 'El cliente ya no tiene Recepcionista IA aplicable.' };
    if (status === 429) return { text: 'Demasiados intentos seguidos. Esperá un minuto antes de volver a intentar.' };
    if (status >= 500) {
        return { text: texts.unavailable ?? 'No pudimos completar la operación ahora. Intentá nuevamente más tarde.' };
    }
    return { text: texts.fallback ?? 'No se pudo completar la operación. No se cambió nada.' };
}

export function validateReason(value: string, missingReason = 'Indicá el motivo.'): string | undefined {
    const reason = value.trim();
    if (!reason) return missingReason;
    if (reason.length > REASON_MAX) return `Máximo ${REASON_MAX} caracteres.`;
    return undefined;
}

export function validateCredential(values: CredentialValues, missingReason = 'Indicá el motivo.'): FieldErrors {
    const result: FieldErrors = {};
    if (!TOKEN_PATTERN.test(values.access_token)) {
        result.access_token = 'Pegá el token completo: sin espacios, al menos 20 caracteres.';
    }
    const reason = validateReason(values.reason, missingReason);
    if (reason) result.reason = reason;
    return result;
}

export const INPUT_CLASS = 'mt-1 w-full rounded-md border border-slate-300 px-3 py-2 text-sm font-normal focus:border-slate-500 focus:outline-none';
export const LABEL_CLASS = 'block text-sm font-medium text-slate-700';

export function FieldMessage({ id, error }: { id: string; error?: string }) {
    return error ? <p id={`${id}-error`} className="mt-1 text-xs text-rose-700">{error}</p> : null;
}

export function describedBy(id: string, error?: string) {
    return error ? { 'aria-describedby': `${id}-error`, 'aria-invalid': true } : {};
}

/** Motivo obligatorio (1 a 255), compartido por todas las operaciones con auditoría. */
export function ReasonField({ prefix, value, error, onChange }: {
    prefix: string;
    value: string;
    error?: string;
    onChange: (value: string) => void;
}) {
    const id = `${prefix}-reason`;
    return (
        <div>
            <label htmlFor={id} className={LABEL_CLASS}>Motivo</label>
            <textarea id={id} className={INPUT_CLASS} rows={2} maxLength={REASON_MAX + 50} value={value}
                onChange={(e) => onChange(e.target.value)} {...describedBy(id, error)} />
            <FieldMessage id={id} error={error} />
        </div>
    );
}

/** Token (`password`, sin autocompletado) y motivo. El valor nunca sale del estado del llamador. */
export function CredentialFields({ prefix, values, errors, onChange }: {
    prefix: string;
    values: CredentialValues;
    errors: FieldErrors;
    onChange: (field: 'access_token' | 'reason', value: string) => void;
}) {
    const token = `${prefix}-access_token`;
    return (
        <>
            <div>
                <label htmlFor={token} className={LABEL_CLASS}>Token de acceso</label>
                <input id={token} className={INPUT_CLASS} type="password" autoComplete="new-password" spellCheck={false}
                    value={values.access_token} onChange={(e) => onChange('access_token', e.target.value)}
                    {...describedBy(token, errors.access_token)} />
                <FieldMessage id={token} error={errors.access_token} />
            </div>
            <ReasonField prefix={prefix} value={values.reason} error={errors.reason}
                onChange={(value) => onChange('reason', value)} />
        </>
    );
}
