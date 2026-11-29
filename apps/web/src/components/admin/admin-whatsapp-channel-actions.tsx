'use client';

import { useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';

import {
    CredentialFields, validateCredential, whatsAppFailure, type CredentialValues, type FieldErrors,
} from '@/components/admin/whatsapp-admin-shared';
import { Button } from '@/components/ui/button';
import { Modal } from '@/components/ui/modal';
import {
    rotateAdminWhatsAppAuthorization, subscribeAdminWhatsAppWebhook, verifyAdminWhatsAppChannel,
} from '@/features/reception/api';
import { adminWhatsAppConnectionsKey } from '@/features/reception/hooks';
import type { AttentionState } from '@/features/reception/receptionist-config-form';
import type { AdminWhatsAppChannel } from '@/features/reception/types';
import { formatDateTimeAR } from '@/lib/dates';

type Notice = { tone: 'success' | 'error'; text: string } | null;
type Props = {
    businessId: number;
    businessName: string;
    channel: AdminWhatsAppChannel;
    /** Todos los canales del cliente: la rotación muestra los que comparten la autorización. */
    channels: AdminWhatsAppChannel[];
    attention: AttentionState;
    /** Otra operación de la sección en curso: una a la vez. */
    disabled: boolean;
    onBusyChange: (busy: boolean) => void;
};

const EMPTY: CredentialValues = { access_token: '', reason: '' };
const NOT_REAL = 'No confirma que el número reciba mensajes ni que el agente responda.';

/** Qué ofrece cada canal. Guía visual: el backend (10C2/10C3A) decide. */
export function channelActions(channel: AdminWhatsAppChannel) {
    const auth = channel.authorization;
    const own = !!auth && auth.kind === 'business';
    const usable = own && auth.status === 'active' && !auth.expired;
    return {
        verify: channel.is_active && usable,
        subscribe: channel.is_active && usable && channel.agent_instance.is_enabled,
        rotate: channel.is_active && own && auth.status !== 'revoked',
        recoverable: channel.is_active && own && auth.status !== 'revoked' && (auth.status === 'invalid' || auth.expired),
        platform: !!auth && auth.kind === 'platform',
    };
}

function Detail({ label, children }: { label: string; children: React.ReactNode }) {
    return (
        <div>
            <dt className="text-xs uppercase tracking-wide text-slate-400">{label}</dt>
            <dd className="break-words text-sm text-slate-700">{children}</dd>
        </div>
    );
}

/**
 * PROD-10D2 — Mantenimiento de un canal vinculado (superadmin): «Verificar
 * en Meta», «Suscribir webhook» y «Rotar credencial».
 *
 * Sin estado optimista ni reintentos. Tras CUALQUIER respuesta (también un
 * error: una negativa de Meta puede haber invalidado la autorización o la
 * evidencia) se invalida la query de conexiones, compartida con el
 * checklist. El token de la rotación vive solo en el estado local (sin
 * mutation cache) y se borra al cerrar y ante cualquier respuesta. La
 * sección se remonta al cambiar de cliente, así que una respuesta tardía
 * nunca toca el estado visible de otro cliente.
 */
export function AdminWhatsAppChannelActions({
    businessId, businessName, channel, channels, attention, disabled, onBusyChange,
}: Props) {
    const queryClient = useQueryClient();
    const allowed = channelActions(channel);
    const auth = channel.authorization;
    const [pending, setPending] = useState<'verify' | 'subscribe' | 'rotate' | null>(null);
    const pendingRef = useRef(false);
    const [notice, setNotice] = useState<Notice>(null);
    const [modal, setModal] = useState<'subscribe' | 'rotate' | null>(null);
    const [values, setValues] = useState(EMPTY);
    const [errors, setErrors] = useState<FieldErrors>({});
    const [modalError, setModalError] = useState<string | null>(null);

    const sharing = auth ? channels.filter((c) => c.authorization?.id === auth.id) : [];
    const waba = channel.waba_id ?? 'Sin WABA';

    const run = async <T,>(kind: 'verify' | 'subscribe' | 'rotate', call: () => Promise<T>) => {
        if (pendingRef.current) return null;
        pendingRef.current = true;
        setPending(kind);
        onBusyChange(true);
        try {
            return { ok: true as const, value: await call() };
        } catch (error) {
            return { ok: false as const, error };
        } finally {
            pendingRef.current = false;
            setPending(null);
            onBusyChange(false);
            await queryClient.invalidateQueries({ queryKey: adminWhatsAppConnectionsKey(businessId) });
        }
    };

    const verify = async () => {
        setNotice(null);
        const result = await run('verify', () => verifyAdminWhatsAppChannel(businessId, channel.id));
        if (!result) return;
        if (result.ok) {
            const evidence = result.value.channel.meta_verification;
            const when = evidence && 'verified_at' in evidence && evidence.verified_at
                ? ` el ${formatDateTimeAR(evidence.verified_at)}` : '';
            setNotice({ tone: 'success', text: `Recursos verificados en Meta${when}. ${NOT_REAL}` });
        } else {
            setNotice({ tone: 'error', text: whatsAppFailure(result.error).text });
        }
    };

    const closeModal = () => {
        if (pendingRef.current) return;
        setModal(null);
        setValues(EMPTY);
        setErrors({});
        setModalError(null);
    };

    const subscribe = async () => {
        setModalError(null);
        const result = await run('subscribe', () => subscribeAdminWhatsAppWebhook(businessId, channel.id));
        if (!result) return;
        if (result.ok) {
            setModal(null);
            setNotice({
                tone: 'success',
                text: result.value.outcome === 'already_subscribed'
                    ? 'La app de Mi Rubro ya estaba suscripta a esta WABA: no se hizo ningún cambio en Meta.'
                    : `La app de Mi Rubro quedó suscripta a la WABA (confirmado con una lectura posterior). ${NOT_REAL}`,
            });
        } else {
            setModalError(whatsAppFailure(result.error).text);
        }
    };

    const rotate = async () => {
        if (pendingRef.current) return;
        const found = validateCredential(values);
        setErrors(found);
        setModalError(null);
        if (Object.values(found).some(Boolean) || !auth) return;
        const body = { access_token: values.access_token, reason: values.reason.trim() };
        const result = await run('rotate', () => rotateAdminWhatsAppAuthorization(businessId, auth.id, body));
        setValues((prev) => ({ ...prev, access_token: '' }));
        if (!result) return;
        if (result.ok) {
            setModal(null);
            setValues(EMPTY);
            const count = result.value.channels.length;
            setNotice({
                tone: 'success',
                text: `Credencial reemplazada y verificada para ${count} ${count === 1 ? 'canal' : 'canales'}. `
                    + 'El token anterior no se revocó en Meta: revocalo allí si corresponde.',
            });
        } else {
            const failure = whatsAppFailure(result.error);
            setModalError(failure.text);
            if (failure.fields) setErrors(failure.fields);
        }
    };

    if (!allowed.verify && !allowed.subscribe && !allowed.rotate) {
        return allowed.platform ? (
            <p className="text-xs text-slate-500">Autorización de plataforma: no se opera desde Platform Admin.</p>
        ) : null;
    }

    const attentionWarning = attention === 'enabled' ? (
        <p role="alert" className="mt-3 rounded-md bg-amber-50 p-3 text-sm text-amber-800">
            La atención automática está habilitada. Pausala desde «Preparación del agente» antes de continuar;
            Mi Rubro rechaza la operación mientras siga habilitada.
        </p>
    ) : null;

    return (
        <div className="space-y-2 border-t border-slate-100 pt-3">
            <div className="flex flex-wrap gap-2">
                {allowed.verify ? (
                    <Button type="button" size="sm" variant="outline" disabled={disabled} onClick={verify}>
                        {pending === 'verify' ? 'Verificando…' : 'Verificar en Meta'}
                    </Button>
                ) : null}
                {allowed.subscribe ? (
                    <Button type="button" size="sm" variant="outline" disabled={disabled}
                        onClick={() => { setNotice(null); setModalError(null); setModal('subscribe'); }}>
                        Suscribir webhook
                    </Button>
                ) : null}
                {allowed.rotate ? (
                    <Button type="button" size="sm" variant="outline" disabled={disabled}
                        onClick={() => { setNotice(null); setValues(EMPTY); setErrors({}); setModalError(null); setModal('rotate'); }}>
                        Rotar credencial
                    </Button>
                ) : null}
            </div>
            {allowed.recoverable ? (
                <p className="text-xs text-amber-800">Credencial inválida o vencida: rotala para recuperarla.</p>
            ) : null}
            {notice ? (
                <p role={notice.tone === 'error' ? 'alert' : 'status'}
                    className={`text-xs ${notice.tone === 'error' ? 'text-rose-700' : 'text-emerald-700'}`}>
                    {notice.text}
                </p>
            ) : null}

            <Modal
                open={modal === 'subscribe'}
                title="Suscribir webhook"
                eyebrow={null}
                onClose={closeModal}
                footer={
                    <div className="flex justify-end gap-2">
                        <Button type="button" variant="outline" disabled={pending !== null} onClick={closeModal}>Cancelar</Button>
                        <Button type="button" disabled={pending !== null} onClick={subscribe}>
                            {pending === 'subscribe' ? 'Suscribiendo…' : 'Suscribir webhook'}
                        </Button>
                    </div>
                }
            >
                <dl className="grid gap-2 sm:grid-cols-3">
                    <Detail label="Comercio">{businessName}</Detail>
                    <Detail label="Phone Number ID"><span className="font-mono">{channel.phone_number_id}</span></Detail>
                    <Detail label="WABA ID"><span className="font-mono">{waba}</span></Detail>
                </dl>
                <p className="mt-3 text-sm text-slate-700">
                    La suscripción vale para <strong>toda la WABA</strong>: Meta enviará a Mi Rubro los eventos de
                    todos sus números. Si ya está suscripta, no se cambia nada en Meta. Nunca se sobrescribe un
                    callback alternativo configurado por otra integración.
                </p>
                {attentionWarning}
                <p className="mt-3 text-xs text-slate-500">
                    Suscribir no habilita la atención automática ni confirma que lleguen mensajes.
                </p>
                {modalError ? <p role="alert" className="mt-3 text-sm text-rose-700">{modalError}</p> : null}
            </Modal>

            <Modal
                open={modal === 'rotate'}
                title="Rotar credencial"
                eyebrow={null}
                onClose={closeModal}
                footer={
                    <div className="flex justify-end gap-2">
                        <Button type="button" variant="outline" disabled={pending !== null} onClick={closeModal}>Cancelar</Button>
                        <Button type="button" disabled={pending !== null} onClick={rotate}>
                            {pending === 'rotate' ? 'Rotando…' : 'Rotar credencial'}
                        </Button>
                    </div>
                }
            >
                <dl className="grid gap-2 sm:grid-cols-2">
                    <Detail label="Comercio">{businessName}</Detail>
                    <Detail label="Autorización"><span className="font-mono">{auth?.id}</span></Detail>
                </dl>
                <p className="mt-3 text-sm text-slate-700">
                    Se reemplaza la credencial <strong>compartida</strong>, no solo la de este número. Mi Rubro
                    verifica el token nuevo en Meta para cada canal activo antes de guardarlo:
                </p>
                <ul className="mt-2 space-y-1 text-sm">
                    {sharing.map((c) => (
                        <li key={c.id} className="font-mono text-slate-700">
                            {c.phone_number_id} · WABA {c.waba_id ?? 'sin dato'}
                            <span className="font-sans text-xs text-slate-500">{c.is_active ? '' : ' · desactivado (no se verifica)'}</span>
                        </li>
                    ))}
                </ul>
                {attentionWarning}
                <p className="mt-3 text-xs text-slate-500">
                    El token anterior no se revoca en Meta. Si algo falla, la credencial anterior queda intacta.
                </p>
                <fieldset disabled={pending !== null} className="mt-4 space-y-3">
                    <CredentialFields
                        prefix="whatsapp-rotate"
                        values={values}
                        errors={errors}
                        onChange={(field, value) => {
                            setValues((prev) => ({ ...prev, [field]: value }));
                            setErrors((prev) => ({ ...prev, [field]: undefined }));
                        }}
                    />
                </fieldset>
                {modalError ? <p role="alert" className="mt-3 text-sm text-rose-700">{modalError}</p> : null}
            </Modal>
        </div>
    );
}
