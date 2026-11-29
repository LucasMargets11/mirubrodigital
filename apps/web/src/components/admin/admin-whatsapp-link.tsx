'use client';

import { useEffect, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';

import { Button } from '@/components/ui/button';
import { Modal } from '@/components/ui/modal';
import { linkAdminWhatsAppChannel } from '@/features/reception/api';
import { adminWhatsAppConnectionsKey } from '@/features/reception/hooks';
import type { AttentionState } from '@/features/reception/receptionist-config-form';
import { errorCode } from '@/features/reception/receptionist-config-form';
import { ApiError } from '@/lib/api/client';

export const LINK_REASON_MAX = 255;
const ID_PATTERN = /^\d{1,32}$/;
const TOKEN_PATTERN = /^[\x21-\x7e]{20,4096}$/;

type Field = 'waba_id' | 'phone_number_id' | 'access_token' | 'reason';
type FieldErrors = Partial<Record<Field, string>>;
type Failure = { text: string; fields?: FieldErrors };

/**
 * Errores documentados de PROD-10C1 → texto. Nunca se muestra el `detail`
 * del backend para códigos de Meta (es fijo, pero no aporta) ni datos de
 * otros comercios: el backend tampoco los envía.
 */
const MESSAGES: Record<string, Failure> = {
    automatic_attention_must_be_paused: {
        text: 'La atención automática está habilitada. Pausala desde «Preparación del agente» y volvé a intentar.',
    },
    phone_number_unavailable: { text: 'Ese número no está disponible para vincular a este cliente.' },
    channel_waba_mismatch: { text: 'Este número ya está vinculado a este cliente con otra WABA.' },
    channel_agent_instance_mismatch: { text: 'Este número ya está vinculado con otra instancia del agente.' },
    channel_credential_conflict: {
        text: 'El número ya tiene otra credencial. Reemplazarla es una rotación explícita, no una nueva vinculación.',
    },
    channel_changed_concurrently: { text: 'La conexión cambió mientras se vinculaba. Actualizá y volvé a intentar.' },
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
    whatsapp_authorization_expired: { text: 'El token venció durante la vinculación.' },
    invalid_token: { text: 'Revisá el token.', fields: { access_token: 'Formato de token inválido.' } },
    invalid_reason: { text: 'Revisá el motivo.', fields: { reason: `Indicá un motivo de 1 a ${LINK_REASON_MAX} caracteres.` } },
    client_not_found: { text: 'El cliente ya no tiene Recepcionista IA aplicable.' },
    agent_instance_not_configured: { text: 'La instancia compartida del agente no está configurada en Mi Rubro.' },
    agent_instance_unavailable: { text: 'La instancia compartida del agente no está disponible.' },
    meta_not_configured: { text: 'La integración con Meta no está configurada en Mi Rubro.' },
    meta_unavailable: { text: 'Meta no está disponible en este momento. Intentá nuevamente más tarde.' },
    meta_rate_limited: { text: 'Meta limitó las consultas. Intentá nuevamente más tarde.' },
};

export function linkFailure(error: unknown): Failure {
    const code = errorCode(error);
    if (code && MESSAGES[code]) return MESSAGES[code];
    const status = error instanceof ApiError ? error.status : 0;
    if (status === 400 && code) {
        const field = (error as ApiError).payload as { field?: unknown } | undefined;
        const name = typeof field?.field === 'string' ? (field.field as Field) : undefined;
        return { text: 'Revisá los datos ingresados.', fields: name ? { [name]: 'Campo inválido.' } : undefined };
    }
    if (status === 403) return { text: 'Solo un superadmin puede vincular números de WhatsApp.' };
    if (status === 404) return { text: 'El cliente ya no tiene Recepcionista IA aplicable.' };
    if (status === 429) return { text: 'Demasiados intentos seguidos. Esperá un minuto antes de volver a intentar.' };
    if (status >= 500) return { text: 'No pudimos completar la vinculación ahora. Intentá nuevamente más tarde.' };
    return { text: 'No pudimos vincular el número. No se cambió nada.' };
}

type Props = {
    businessId: number;
    businessName: string;
    attention: AttentionState;
};

const EMPTY = { waba_id: '', phone_number_id: '', access_token: '', reason: '' };

/**
 * PROD-10D1 — «Vincular número» (superadmin) sobre el POST de PROD-10C1.
 *
 * El token vive solo en el estado local de este componente: no pasa por
 * React Query (ni query ni mutation cache), URL ni storage, y se borra al
 * cerrar, al recibir cualquier respuesta del servidor y al cambiar de
 * cliente. Sin estado optimista: tras el éxito se invalida la query de
 * conexiones, compartida con el checklist de preparación.
 */
export function AdminWhatsAppLink({ businessId, businessName, attention }: Props) {
    const queryClient = useQueryClient();
    const [open, setOpen] = useState(false);
    const [values, setValues] = useState(EMPTY);
    const [errors, setErrors] = useState<FieldErrors>({});
    const [failure, setFailure] = useState<Failure | null>(null);
    const [success, setSuccess] = useState<string | null>(null);
    const [pending, setPending] = useState(false);
    const pendingRef = useRef(false);

    // Cambio de cliente: nada del anterior (ni el token) sobrevive.
    useEffect(() => {
        setOpen(false);
        setValues(EMPTY);
        setErrors({});
        setFailure(null);
        setSuccess(null);
    }, [businessId]);

    const clearToken = () => setValues((prev) => ({ ...prev, access_token: '' }));

    const openModal = () => {
        setValues(EMPTY);
        setErrors({});
        setFailure(null);
        setSuccess(null);
        setOpen(true);
    };

    const close = () => {
        if (pendingRef.current) return;
        setOpen(false);
        setValues(EMPTY);
    };

    const set = (field: Field) => (event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => {
        const { value } = event.target;
        setValues((prev) => ({ ...prev, [field]: value }));
        setErrors((prev) => ({ ...prev, [field]: undefined }));
    };

    const validate = (): FieldErrors => {
        const result: FieldErrors = {};
        if (!ID_PATTERN.test(values.waba_id.trim())) result.waba_id = 'Solo dígitos (1 a 32).';
        if (!ID_PATTERN.test(values.phone_number_id.trim())) result.phone_number_id = 'Solo dígitos (1 a 32).';
        if (!TOKEN_PATTERN.test(values.access_token)) {
            result.access_token = 'Pegá el token completo: sin espacios, al menos 20 caracteres.';
        }
        const reason = values.reason.trim();
        if (!reason) result.reason = 'Indicá el motivo de la vinculación.';
        else if (reason.length > LINK_REASON_MAX) result.reason = `Máximo ${LINK_REASON_MAX} caracteres.`;
        return result;
    };

    const submit = async () => {
        if (pendingRef.current) return;
        const found = validate();
        setErrors(found);
        setFailure(null);
        if (Object.values(found).some(Boolean)) return;
        pendingRef.current = true;
        setPending(true);
        try {
            const response = await linkAdminWhatsAppChannel(businessId, {
                waba_id: values.waba_id.trim(),
                phone_number_id: values.phone_number_id.trim(),
                access_token: values.access_token,
                reason: values.reason.trim(),
            });
            pendingRef.current = false;
            setOpen(false);
            setValues(EMPTY);
            setSuccess(
                response.outcome === 'linked'
                    ? `Número ${response.channel.phone_number_id} vinculado. Sigue sin comprobarse que funcione.`
                    : `El número ${response.channel.phone_number_id} ya estaba vinculado con esta credencial: se registró una nueva verificación.`,
            );
            await queryClient.invalidateQueries({ queryKey: adminWhatsAppConnectionsKey(businessId) });
        } catch (error) {
            clearToken();
            const result = linkFailure(error);
            setFailure(result);
            if (result.fields) setErrors(result.fields);
        } finally {
            pendingRef.current = false;
            setPending(false);
        }
    };

    const input = 'mt-1 w-full rounded-md border border-slate-300 px-3 py-2 text-sm font-normal focus:border-slate-500 focus:outline-none';
    const label = 'block text-sm font-medium text-slate-700';
    const fieldId = (field: Field) => `whatsapp-link-${field}`;
    const describe = (field: Field) => (errors[field] ? { 'aria-describedby': `${fieldId(field)}-error`, 'aria-invalid': true } : {});
    const fieldError = (field: Field) => (errors[field]
        ? <p id={`${fieldId(field)}-error`} className="mt-1 text-xs text-rose-700">{errors[field]}</p>
        : null);

    return (
        <div className="space-y-2">
            <Button type="button" size="sm" onClick={openModal}>Vincular número</Button>
            {success ? <p className="text-xs text-emerald-700" role="status">{success}</p> : null}

            <Modal
                open={open}
                title="Vincular número"
                eyebrow={null}
                onClose={close}
                footer={
                    <div className="flex justify-end gap-2">
                        <Button type="button" variant="outline" disabled={pending} onClick={close}>Cancelar</Button>
                        <Button type="button" disabled={pending} onClick={submit}>
                            {pending ? 'Vinculando…' : 'Vincular número'}
                        </Button>
                    </div>
                }
            >
                <dl className="text-sm">
                    <dt className="text-xs uppercase tracking-wide text-slate-400">Comercio</dt>
                    <dd className="font-medium text-slate-800">{businessName}</dd>
                </dl>
                {attention === 'enabled' ? (
                    <p role="alert" className="mt-3 rounded-md bg-amber-50 p-3 text-sm text-amber-800">
                        La atención automática está habilitada. Para vincular un número nuevo, primero pausala desde
                        «Preparación del agente». Mi Rubro rechaza la vinculación mientras siga habilitada.
                    </p>
                ) : null}
                {attention === 'unknown' ? (
                    <p className="mt-3 text-xs text-slate-500">
                        No pudimos leer el estado de la atención automática. Mi Rubro lo vuelve a comprobar al vincular.
                    </p>
                ) : null}
                <p className="mt-3 text-xs text-slate-500">
                    Mi Rubro verifica el token, los permisos y el número con Meta antes de guardar. Vincular no
                    suscribe el webhook ni habilita la atención automática.
                </p>

                <fieldset disabled={pending} className="mt-4 space-y-3">
                    <div>
                        <label htmlFor={fieldId('waba_id')} className={label}>WABA ID</label>
                        <input id={fieldId('waba_id')} className={input} inputMode="numeric" autoComplete="off"
                            value={values.waba_id} onChange={set('waba_id')} {...describe('waba_id')} />
                        {fieldError('waba_id')}
                    </div>
                    <div>
                        <label htmlFor={fieldId('phone_number_id')} className={label}>Phone Number ID</label>
                        <input id={fieldId('phone_number_id')} className={input} inputMode="numeric" autoComplete="off"
                            value={values.phone_number_id} onChange={set('phone_number_id')} {...describe('phone_number_id')} />
                        {fieldError('phone_number_id')}
                    </div>
                    <div>
                        <label htmlFor={fieldId('access_token')} className={label}>Token de acceso</label>
                        <input id={fieldId('access_token')} className={input} type="password" autoComplete="new-password"
                            spellCheck={false} value={values.access_token} onChange={set('access_token')}
                            {...describe('access_token')} />
                        {fieldError('access_token')}
                    </div>
                    <div>
                        <label htmlFor={fieldId('reason')} className={label}>Motivo</label>
                        <textarea id={fieldId('reason')} className={input} rows={2} maxLength={LINK_REASON_MAX + 50}
                            value={values.reason} onChange={set('reason')} {...describe('reason')} />
                        {fieldError('reason')}
                    </div>
                </fieldset>
                {failure ? <p role="alert" className="mt-3 text-sm text-rose-700">{failure.text}</p> : null}
            </Modal>
        </div>
    );
}
