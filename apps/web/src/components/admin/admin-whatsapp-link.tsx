'use client';

import { useEffect, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';

import {
    CredentialFields, FieldMessage, ID_PATTERN, INPUT_CLASS, LABEL_CLASS, REASON_MAX, describedBy, validateCredential,
    whatsAppFailure, type Failure, type FieldErrors,
} from '@/components/admin/whatsapp-admin-shared';
import { Button } from '@/components/ui/button';
import { Modal } from '@/components/ui/modal';
import { linkAdminWhatsAppChannel } from '@/features/reception/api';
import { adminWhatsAppConnectionsKey } from '@/features/reception/hooks';
import type { AttentionState } from '@/features/reception/receptionist-config-form';

export const LINK_REASON_MAX = REASON_MAX;

export function linkFailure(error: unknown): Failure {
    return whatsAppFailure(error, {
        forbidden: 'Solo un superadmin puede vincular números de WhatsApp.',
        unavailable: 'No pudimos completar la vinculación ahora. Intentá nuevamente más tarde.',
        fallback: 'No pudimos vincular el número. No se cambió nada.',
    });
}

type Props = {
    businessId: number;
    businessName: string;
    attention: AttentionState;
    /** PROD-10D2: otra operación de la sección en curso (una a la vez). */
    disabled?: boolean;
    onBusyChange?: (busy: boolean) => void;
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
export function AdminWhatsAppLink({ businessId, businessName, attention, disabled = false, onBusyChange }: Props) {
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

    const busy = (value: boolean) => {
        pendingRef.current = value;
        setPending(value);
        onBusyChange?.(value);
    };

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

    const set = (field: keyof typeof EMPTY, value: string) => {
        setValues((prev) => ({ ...prev, [field]: value }));
        setErrors((prev) => ({ ...prev, [field]: undefined }));
    };

    const validate = (): FieldErrors => {
        const result: FieldErrors = validateCredential(values, 'Indicá el motivo de la vinculación.');
        if (!ID_PATTERN.test(values.waba_id.trim())) result.waba_id = 'Solo dígitos (1 a 32).';
        if (!ID_PATTERN.test(values.phone_number_id.trim())) result.phone_number_id = 'Solo dígitos (1 a 32).';
        return result;
    };

    const submit = async () => {
        if (pendingRef.current) return;
        const found = validate();
        setErrors(found);
        setFailure(null);
        if (Object.values(found).some(Boolean)) return;
        busy(true);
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
            setValues((prev) => ({ ...prev, access_token: '' }));
            const result = linkFailure(error);
            setFailure(result);
            if (result.fields) setErrors(result.fields);
        } finally {
            busy(false);
        }
    };

    const ids = { waba_id: 'whatsapp-link-waba_id', phone_number_id: 'whatsapp-link-phone_number_id' };

    return (
        <div className="space-y-2">
            <Button type="button" size="sm" onClick={openModal} disabled={disabled}>Vincular número</Button>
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
                    {(['waba_id', 'phone_number_id'] as const).map((field) => (
                        <div key={field}>
                            <label htmlFor={ids[field]} className={LABEL_CLASS}>
                                {field === 'waba_id' ? 'WABA ID' : 'Phone Number ID'}
                            </label>
                            <input id={ids[field]} className={INPUT_CLASS} inputMode="numeric" autoComplete="off"
                                value={values[field]} onChange={(e) => set(field, e.target.value)}
                                {...describedBy(ids[field], errors[field])} />
                            <FieldMessage id={ids[field]} error={errors[field]} />
                        </div>
                    ))}
                    <CredentialFields prefix="whatsapp-link" values={values} errors={errors} onChange={set} />
                </fieldset>
                {failure ? <p role="alert" className="mt-3 text-sm text-rose-700">{failure.text}</p> : null}
            </Modal>
        </div>
    );
}
