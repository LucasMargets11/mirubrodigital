"use client";

import type { ReactNode } from 'react';

import { ApiError } from '@/lib/api/client';

import { ATTENTION_LABELS, CARD, PRIMARY, SECONDARY, attentionStateOf, useReceptionistConfig } from '../receptionist-config-form';
import {
    INCOMPLETE_MESSAGES, MODE_LABELS, SDK_ERROR_MESSAGE, blockerMessage, disconnectErrorMessage, errorMessage,
} from './messages';
import {
    PROCESSING_STATUSES, RESUMABLE_STATUSES, type ConnectedChannel, type EmbeddedSignupAttempt, type WhatsAppDisconnection,
    type WhatsAppDisconnectionSteps,
} from './types';
import { useWhatsAppDisconnect } from './use-whatsapp-disconnect';
import { useWhatsAppSignup, type FlowPhase } from './use-whatsapp-signup';

/**
 * PROD-14 (PR 2) — Conexión de WhatsApp Business por Embedded Signup, dentro
 * de «Mi agente». El backend decide disponibilidad, permisos, elegibilidad y
 * estado; esta sección solo los muestra. Con la funcionalidad apagada (404) no
 * se renderiza nada y no se carga el SDK de Meta.
 *
 * PR 3: desconexión voluntaria de los números conectados por el comercio
 * (Embedded Signup) y estado «Autorización revocada» cuando Meta retira el
 * acceso. Los números de la vía asistida los quita el equipo de Mi Rubro.
 */

type Tone = 'neutral' | 'success' | 'warning' | 'danger' | 'info';

const BADGE: Record<Tone, string> = {
    neutral: 'bg-slate-100 text-slate-600',
    success: 'bg-emerald-50 text-emerald-700',
    warning: 'bg-amber-100 text-amber-800',
    danger: 'bg-rose-50 text-rose-700',
    info: 'bg-sky-50 text-sky-700',
};

const DANGER_BUTTON =
    'rounded-lg border border-rose-600 bg-rose-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-rose-700 disabled:cursor-not-allowed disabled:opacity-50';
const DANGER_OUTLINE =
    'rounded-lg border border-rose-200 bg-white px-3 py-1.5 text-sm font-medium text-rose-700 hover:bg-rose-50 disabled:cursor-not-allowed disabled:opacity-50';

const PANEL: Record<Tone, string> = {
    neutral: 'border-slate-200 bg-slate-50 text-slate-700',
    success: 'border-emerald-200 bg-emerald-50 text-emerald-900',
    warning: 'border-amber-200 bg-amber-50 text-amber-900',
    danger: 'border-rose-200 bg-rose-50 text-rose-900',
    info: 'border-sky-200 bg-sky-50 text-sky-900',
};

function Badge({ tone, children }: { tone: Tone; children: ReactNode }) {
    return <span className={`rounded-full px-2.5 py-0.5 text-xs font-semibold ${BADGE[tone]}`}>{children}</span>;
}

function Notice({ tone, title, children, live = false }: { tone: Tone; title: string; children?: ReactNode; live?: boolean }) {
    return (
        <div
            role={live ? (tone === 'danger' ? 'alert' : 'status') : undefined}
            className={`space-y-2 rounded-xl border p-3 text-sm ${PANEL[tone]}`}
        >
            <p className="font-semibold">{title}</p>
            {children}
        </div>
    );
}

function Actions({ children }: { children: ReactNode }) {
    return <div className="flex flex-wrap gap-2 pt-1">{children}</div>;
}

function Spinner() {
    return (
        <span
            aria-hidden="true"
            className="inline-block h-3.5 w-3.5 animate-spin rounded-full border-2 border-current border-t-transparent align-[-2px]"
        />
    );
}

function phoneLabel(item: { display_phone_number: string | null; verified_name: string | null }) {
    return item.display_phone_number ?? 'Número conectado';
}

type Disconnect = ReturnType<typeof useWhatsAppDisconnect>;

const STATUS_BADGES: Record<ConnectedChannel['status'], { tone: Tone; label: string }> = {
    active: { tone: 'success', label: 'Cuenta vinculada' },
    attention_required: { tone: 'warning', label: 'Requiere atención' },
    authorization_revoked: { tone: 'danger', label: 'Autorización revocada' },
};

function DisconnectConfirm({ channel, disconnect }: { channel: ConnectedChannel; disconnect: Disconnect }) {
    const titleId = `disconnect-title-${channel.id}`;
    return (
        <div role="alertdialog" aria-labelledby={titleId} className={`space-y-2 rounded-xl border p-3 text-sm ${PANEL.warning}`}>
            <p id={titleId} className="font-semibold">¿Desconectar {phoneLabel(channel)} de Mi Rubro?</p>
            <ul className="list-disc space-y-1 pl-5">
                <li>Tu Recepcionista IA deja de recibir y responder los mensajes de este número.</li>
                <li>
                    No se borra nada en WhatsApp: tu cuenta de WhatsApp Business, el número y tus chats siguen siendo tuyos.
                </li>
                <li>Las conversaciones y los leads que ya están en Mi Rubro se conservan.</li>
                <li>Si este es tu único número, la atención automática queda pausada.</li>
                <li>
                    Los mensajes del equipo a tus clientes que todavía no salieron se cancelan. Los que ya se estaban
                    enviando podrían terminar de enviarse.
                </li>
                <li>
                    Mi Rubro deja de usar el acceso que le diste en Meta, pero no puede quitártelo: si querés retirarlo,
                    hacelo desde tu cuenta de Meta.
                </li>
                <li>Podés volver a conectarlo cuando quieras.</li>
            </ul>
            <Actions>
                <button type="button" className={DANGER_BUTTON} onClick={() => void disconnect.confirm(channel.id)} autoFocus>
                    Sí, desconectar
                </button>
                <button type="button" className={SECONDARY} onClick={disconnect.dismiss}>
                    Cancelar
                </button>
            </Actions>
        </div>
    );
}

function ChannelRow({ channel, disconnect, canDisconnect }: { channel: ConnectedChannel; disconnect: Disconnect; canDisconnect: boolean }) {
    const coexistence = channel.onboarding_mode === 'coexistence';
    const badge = STATUS_BADGES[channel.status] ?? STATUS_BADGES.attention_required;
    const state = disconnect.state;
    const mine = state.kind !== 'idle' && state.channelId === channel.id;
    const ownConnection = channel.source === 'embedded_signup';
    return (
        <li className="space-y-2 rounded-xl border border-slate-200 p-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="min-w-0">
                    <p className="truncate text-sm font-semibold text-slate-900">{phoneLabel(channel)}</p>
                    {channel.verified_name ? <p className="truncate text-xs text-slate-500">{channel.verified_name}</p> : null}
                </div>
                <div className="flex flex-wrap gap-1.5">
                    <Badge tone={badge.tone}>{badge.label}</Badge>
                    {channel.onboarding_mode ? <Badge tone="neutral">{MODE_LABELS[channel.onboarding_mode]}</Badge> : null}
                </div>
            </div>
            {channel.status === 'attention_required' ? (
                <p className="text-xs text-amber-800">
                    Mi Rubro no puede usar este número en este momento. El equipo de Mi Rubro lo va a revisar con vos.
                </p>
            ) : null}
            {channel.status === 'authorization_revoked' ? (
                <p className="text-xs text-rose-800">
                    Meta ya no le permite a Mi Rubro usar este número (por ejemplo, se quitó el acceso desde tu cuenta de
                    Meta). Tu Recepcionista IA no puede responder por él.
                    {ownConnection ? ' Desconectalo y volvé a conectarlo si querés seguir usándolo.' : ' El equipo de Mi Rubro lo va a revisar con vos.'}
                </p>
            ) : null}
            {coexistence ? (
                <p className="text-xs text-slate-600">
                    Este número también se usa desde la app WhatsApp Business. Por ahora la atención automática no está
                    disponible para números compartidos con la app: los mensajes quedan en tu bandeja para responderlos vos.
                </p>
            ) : null}
            {ownConnection && canDisconnect ? (
                mine && state.kind === 'confirming' ? (
                    <DisconnectConfirm channel={channel} disconnect={disconnect} />
                ) : mine && state.kind === 'disconnecting' ? (
                    <p role="status" className="text-sm text-slate-600"><Spinner /> Desconectando el número…</p>
                ) : (
                    <>
                        {mine && state.kind === 'error' ? (
                            <Notice tone="danger" title="No se pudo desconectar" live>
                                <p>{disconnectErrorMessage(state.code)}</p>
                            </Notice>
                        ) : null}
                        <Actions>
                            <button
                                type="button"
                                className={DANGER_OUTLINE}
                                disabled={state.kind === 'disconnecting'}
                                onClick={() => disconnect.ask(channel.id)}
                            >
                                Desconectar de Mi Rubro
                            </button>
                        </Actions>
                    </>
                )
            ) : null}
        </li>
    );
}

const WEBHOOK_STEP: Record<WhatsAppDisconnection['webhook'], string> = {
    pending: 'Pendiente: lo reintentamos automáticamente.',
    unsubscribed: 'Mi Rubro dejó de recibir los avisos de Meta de esta cuenta.',
    kept_in_use: 'Se mantienen: otro número conectado usa la misma cuenta de WhatsApp Business.',
    not_applicable: 'No corresponde para esta conexión.',
    access_lost: 'Meta ya no acepta el acceso de Mi Rubro, así que no hay avisos que cortar.',
    unconfirmed: 'No pudimos confirmar que Meta dejó de enviarlos. Como el número ya no está conectado, Mi Rubro no los usa.',
};

const CREDENTIAL_STEP: Record<WhatsAppDisconnectionSteps['credential'], string> = {
    deleted: 'Mi Rubro borró la credencial que guardaba para este número.',
    pending: 'Se borra cuando termine el paso con Meta.',
    not_owned: 'Se conserva porque la usa otra conexión activa.',
};

/** PR 3.1: qué se hizo y qué no, sin presentar los avisos como permisos. */
function DisconnectionSteps({ steps }: { steps: WhatsAppDisconnectionSteps }) {
    return (
        <dl className="mt-2 grid gap-1.5 text-xs sm:grid-cols-[auto_1fr] sm:gap-x-3">
            <dt className="font-semibold">En Mi Rubro</dt>
            <dd>Listo: dejamos de usar el número.</dd>
            <dt className="font-semibold">Avisos de Meta</dt>
            <dd>{WEBHOOK_STEP[steps.webhooks]}</dd>
            <dt className="font-semibold">Credencial guardada</dt>
            <dd>{CREDENTIAL_STEP[steps.credential]}</dd>
            <dt className="font-semibold">Permisos en Meta</dt>
            <dd>
                Siguen otorgados en tu cuenta de Meta: Mi Rubro no puede quitarlos por vos. Para retirarlos, entrá a la
                configuración del negocio en Meta Business Suite (business.facebook.com/settings) y dejá de compartir
                con la app de Mi Rubro, primero la cuenta de mensajería (Messaging accounts) y después la cuenta de
                WhatsApp (WhatsApp accounts). Los nombres de los menús pueden variar según cómo veas Meta.
            </dd>
        </dl>
    );
}

/** Resultado de la última desconexión según el servidor. */
function DisconnectionPanel({ disconnection, disconnect }: { disconnection: WhatsAppDisconnection; disconnect: Disconnect }) {
    const number = disconnection.display_phone_number ?? 'El número';
    const busy = disconnect.state.kind === 'disconnecting';
    if (disconnection.status === 'completed') {
        return (
            <Notice tone="success" title="Número desconectado" live>
                <p>{number} ya no está conectado a Mi Rubro. Tu cuenta de WhatsApp Business y el número no se modificaron.</p>
                {disconnection.attention_paused ? <p>La atención automática quedó pausada.</p> : null}
                {disconnection.steps ? <DisconnectionSteps steps={disconnection.steps} /> : null}
            </Notice>
        );
    }
    if (disconnection.status === 'in_progress') {
        return (
            <Notice tone="info" title="Desconexión en curso" live>
                <p><Spinner /> {number} ya no recibe respuestas de Mi Rubro. Estamos dejando de recibir los avisos de Meta.</p>
                {disconnection.steps ? <DisconnectionSteps steps={disconnection.steps} /> : null}
            </Notice>
        );
    }
    const retryable = disconnection.error?.retryable ?? false;
    return (
        <Notice tone="warning" title="Desconectado de Mi Rubro, falta un paso con Meta" live>
            <p>
                {number} ya no recibe respuestas de Mi Rubro. Falta que Meta deje de enviarnos sus avisos; lo reintentamos
                automáticamente.
            </p>
            {!retryable ? <p>{disconnectErrorMessage(disconnection.error?.code)}</p> : null}
            {disconnection.steps ? <DisconnectionSteps steps={disconnection.steps} /> : null}
            {retryable ? (
                <Actions>
                    <button
                        type="button"
                        className={SECONDARY}
                        disabled={busy}
                        aria-busy={busy}
                        onClick={() => void disconnect.retry(disconnection.channel_id)}
                    >
                        {busy ? 'Reintentando…' : 'Reintentar ahora'}
                    </button>
                </Actions>
            ) : null}
        </Notice>
    );
}

function attemptNumber(attempt: EmbeddedSignupAttempt) {
    return attempt.channel ? phoneLabel(attempt.channel) : null;
}

type Flow = ReturnType<typeof useWhatsAppSignup>;

/** Atención automática según `/receptionist-config/` (la misma lectura que el formulario de abajo). */
function AttentionStatus({ businessId }: { businessId: number }) {
    const { query } = useReceptionistConfig({ kind: 'business', businessId });
    if (!query.isSuccess) return null; // sin dato confiable no se muestra nada
    const state = attentionStateOf(query.data?.config ?? null);
    const badge = ATTENTION_LABELS[state];
    return (
        <p className="flex flex-wrap items-center gap-2 text-xs text-slate-600">
            <span className="font-medium text-slate-700">Atención automática:</span>
            <span className={`rounded-full px-2.5 py-0.5 text-xs font-semibold ${badge.className}`}>{badge.label}</span>
            <span>La habilita o la pausa el equipo de Mi Rubro.</span>
        </p>
    );
}

function PreviousWindowNotice() {
    return (
        <p role="status" className="text-xs text-amber-800">
            La ventana anterior de Meta sigue abierta. Cerrala para poder abrir una nueva.
        </p>
    );
}

function PendingAttempt({ attempt, flow }: { attempt: EmbeddedSignupAttempt; flow: Flow }) {
    if (PROCESSING_STATUSES.includes(attempt.status)) {
        return (
            <Notice tone="info" title="Estamos terminando de conectar tu número" live>
                <p>
                    <Spinner /> Puede tardar unos segundos. Esta pantalla se actualiza sola.
                </p>
            </Notice>
        );
    }
    const retryable = !attempt.error || attempt.error.retryable;
    return (
        <Notice tone="warning" title="Vinculación pendiente">
            <p>{attempt.error ? errorMessage(attempt.error.code) : 'La conexión quedó a mitad de camino. Podés retomarla desde donde quedó.'}</p>
            {retryable ? (
                <Actions>
                    <button type="button" className={PRIMARY} onClick={() => void flow.resume(attempt.attempt_id)}>
                        Retomar conexión
                    </button>
                </Actions>
            ) : (
                <p className="text-xs">El equipo de Mi Rubro te va a ayudar a terminarla.</p>
            )}
        </Notice>
    );
}

function PhasePanel({ phase, flow }: { phase: FlowPhase; flow: Flow }) {
    const restart = (
        <button type="button" className={SECONDARY} onClick={flow.dismiss}>
            Volver a empezar
        </button>
    );
    switch (phase.kind) {
        case 'idle':
            return null;
        case 'starting':
            return (
                <Notice tone="info" title="Preparando la conexión" live>
                    <p><Spinner /> Un momento…</p>
                </Notice>
            );
        case 'awaiting_meta':
            return (
                <Notice tone="info" title="Continuá en la ventana de Meta" live>
                    <p>Elegí tu cuenta de WhatsApp Business y el número. Cuando termines, volvé a esta pestaña.</p>
                    <Actions>
                        <button type="button" className={SECONDARY} onClick={() => void flow.cancelOpen()}>
                            Cancelar
                        </button>
                    </Actions>
                </Notice>
            );
        case 'verifying':
            return (
                <Notice tone="info" title="Verificando la conexión" live>
                    <p><Spinner /> Estamos confirmando los datos con Meta. No cierres esta pestaña.</p>
                </Notice>
            );
        case 'processing':
            return phase.stalled ? (
                <Notice tone="warning" title="La conexión está tardando más de lo habitual" live>
                    <p>Seguimos procesándola. Podés consultar el estado en unos minutos.</p>
                    <Actions>
                        <button type="button" className={SECONDARY} onClick={() => void flow.checkStatus(phase.attemptId)}>
                            Consultar estado
                        </button>
                    </Actions>
                </Notice>
            ) : (
                <Notice tone="info" title="Estamos terminando de conectar tu número" live>
                    <p><Spinner /> Puede tardar unos segundos.</p>
                </Notice>
            );
        case 'completed': {
            const number = attemptNumber(phase.attempt);
            return (
                <Notice tone="success" title="Cuenta vinculada" live>
                    <p>
                        {number ? <>El número <span className="font-semibold">{number}</span> quedó vinculado a Mi Rubro.</> : 'Tu número quedó vinculado a Mi Rubro.'}
                    </p>
                    {phase.attempt.onboarding_mode === 'coexistence' ? (
                        <p className="text-xs">Seguís usando la app WhatsApp Business. La atención automática no está disponible para este número por ahora.</p>
                    ) : (
                        <p className="text-xs">Vinculada no significa que el agente ya esté respondiendo: eso depende de la atención automática, que habilita el equipo de Mi Rubro.</p>
                    )}
                    <Actions>
                        <button type="button" className={SECONDARY} onClick={flow.dismiss}>
                            Listo
                        </button>
                    </Actions>
                </Notice>
            );
        }
        case 'action_required':
            return (
                <Notice tone="warning" title="La conexión necesita un paso más" live>
                    <p>{errorMessage(phase.attempt.error?.code)}</p>
                    <Actions>
                        {phase.retryable ? (
                            <button type="button" className={PRIMARY} onClick={() => void flow.resume(phase.attempt.attempt_id)}>
                                Retomar conexión
                            </button>
                        ) : null}
                        <button type="button" className={SECONDARY} onClick={flow.dismiss}>
                            Cerrar
                        </button>
                    </Actions>
                </Notice>
            );
        case 'failed':
            return (
                <Notice tone="danger" title="No se pudo conectar WhatsApp" live>
                    <p>{errorMessage(phase.code)}</p>
                    <Actions>{restart}</Actions>
                </Notice>
            );
        case 'canceled':
            return (
                <Notice tone="neutral" title={phase.byMeta ? 'La ventana de Meta informó un error' : 'Conexión cancelada'} live>
                    <p>{errorMessage(phase.byMeta ? 'signup_error' : 'signup_canceled')}</p>
                    <Actions>{restart}</Actions>
                </Notice>
            );
        case 'expired':
            return (
                <Notice tone="warning" title="El tiempo para conectar venció" live>
                    <p>{errorMessage('attempt_expired')}</p>
                    <Actions>{restart}</Actions>
                </Notice>
            );
        case 'incomplete':
            return (
                <Notice tone="warning" title="La conexión no se completó" live>
                    <p>{INCOMPLETE_MESSAGES[phase.reason]}</p>
                    <Actions>
                        {phase.canReopen && phase.reason !== 'missing_phone_number' ? (
                            <>
                                <button type="button" className={PRIMARY} disabled={flow.previousWindowOpen} onClick={flow.reopen}>
                                    Volver a abrir la ventana de Meta
                                </button>
                                <button type="button" className={SECONDARY} onClick={() => void flow.cancelOpen()}>
                                    Cancelar
                                </button>
                            </>
                        ) : (
                            restart
                        )}
                    </Actions>
                </Notice>
            );
        case 'request_error':
            return (
                <Notice tone={phase.code === 'http_429' ? 'warning' : 'danger'} title="No pudimos conectar WhatsApp" live>
                    <p>{errorMessage(phase.code)}</p>
                    {phase.blockers?.length ? (
                        <ul className="list-disc space-y-1 pl-5">
                            {phase.blockers.map((blocker) => <li key={blocker}>{blockerMessage(blocker)}</li>)}
                        </ul>
                    ) : null}
                    <Actions>
                        {phase.canReopen ? (
                            <button type="button" className={PRIMARY} disabled={flow.previousWindowOpen} onClick={flow.reopen}>
                                Volver a abrir la ventana de Meta
                            </button>
                        ) : null}
                        {restart}
                    </Actions>
                </Notice>
            );
    }
}

export function WhatsAppConnectionSection({ businessId }: { businessId: number }) {
    // Un negocio, una instancia: cambiar de negocio descarta todo lo anterior.
    return <WhatsAppConnectionInner key={businessId} businessId={businessId} />;
}

function WhatsAppConnectionInner({ businessId }: { businessId: number }) {
    const flow = useWhatsAppSignup(businessId);
    const disconnect = useWhatsAppDisconnect(businessId);
    const { readiness, phase, sdkState, canConnect } = flow;

    const header = (badge?: ReactNode) => (
        <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="space-y-1">
                <h2 id="whatsapp-connection-title" className="text-sm font-semibold text-slate-800">WhatsApp</h2>
                <p className="text-sm text-slate-500">El número por el que tu Recepcionista IA atiende a tus clientes.</p>
            </div>
            {badge}
        </div>
    );

    if (readiness.isLoading) {
        return (
            <section aria-labelledby="whatsapp-connection-title" aria-busy="true" className={CARD}>
                {header()}
                <p className="text-sm text-slate-500"><Spinner /> Consultando la conexión…</p>
            </section>
        );
    }

    if (readiness.isError || !readiness.data) {
        const status = readiness.error instanceof ApiError ? readiness.error.status : null;
        if (status === 404) return null; // funcionalidad apagada: el panel queda como antes
        return (
            <section aria-labelledby="whatsapp-connection-title" className={CARD}>
                {header()}
                {status === 403 ? (
                    <p className="text-sm text-slate-500">
                        Solo el dueño o un administrador del negocio, con Recepcionista IA vigente, puede conectar WhatsApp.
                    </p>
                ) : (
                    <>
                        <p className="text-sm text-slate-500">No pudimos consultar la conexión con WhatsApp. Intentá nuevamente en unos minutos.</p>
                        <button type="button" className={SECONDARY} onClick={() => void readiness.refetch()}>
                            Reintentar
                        </button>
                    </>
                )}
            </section>
        );
    }

    const data = readiness.data;
    if (!data.enabled) return null;

    const channels = data.connection?.channels ?? [];
    const pending = data.active_attempt && [...PROCESSING_STATUSES, ...RESUMABLE_STATUSES].includes(data.active_attempt.status)
        ? data.active_attempt
        : null;
    const connected = channels.some((channel) => channel.status === 'active');
    const revoked = channels.some((channel) => channel.status === 'authorization_revoked');
    const ownChannels = channels.some((channel) => channel.source === 'embedded_signup');
    const disconnection = data.disconnection ?? null;
    const flowActive = phase.kind !== 'idle';
    const blockers = (data.blockers as string[]).filter((code) => code !== 'embedded_signup_disabled');

    // El alta recién confirmada por el servidor se refleja aunque la consulta no se haya refrescado.
    const badge = connected || phase.kind === 'completed' ? (
        <Badge tone="success">Cuenta vinculada</Badge>
    ) : revoked ? (
        <Badge tone="danger">Autorización revocada</Badge>
    ) : channels.length > 0 ? (
        <Badge tone="warning">Requiere atención</Badge>
    ) : pending ? (
        <Badge tone="info">Vinculación pendiente</Badge>
    ) : (
        <Badge tone="neutral">Sin conectar</Badge>
    );

    const showConnect = channels.length === 0 && !pending && !flowActive;
    const connectLabel =
        sdkState === 'loading' ? 'Preparando…' : phase.kind === 'starting' ? 'Conectando…' : 'Conectar WhatsApp Business';

    return (
        <section aria-labelledby="whatsapp-connection-title" className={CARD}>
            {header(badge)}

            {channels.length > 0 ? (
                <ul className="space-y-2" aria-label="Números conectados">
                    {channels.map((channel) => (
                        <ChannelRow key={channel.id} channel={channel} disconnect={disconnect} canDisconnect={!flowActive} />
                    ))}
                </ul>
            ) : null}

            {channels.length > 0 && !flowActive ? (
                <p className="text-xs text-slate-500">
                    Es lo que Mi Rubro registró al vincular la cuenta, no una verificación en tiempo real con Meta.
                    {ownChannels
                        ? ' Para cambiar el número, desconectalo y conectá otro.'
                        : ' Para cambiar o quitar el número, escribile al equipo de Mi Rubro.'}
                </p>
            ) : null}

            {disconnection && !flowActive ? <DisconnectionPanel disconnection={disconnection} disconnect={disconnect} /> : null}

            <AttentionStatus businessId={businessId} />

            {flow.previousWindowOpen && phase.kind !== 'awaiting_meta' ? <PreviousWindowNotice /> : null}

            {pending && !flowActive ? <PendingAttempt attempt={pending} flow={flow} /> : null}

            <PhasePanel phase={phase} flow={flow} />

            {showConnect ? (
                <div className="space-y-3">
                    {blockers.length > 0 ? (
                        <Notice tone="warning" title="Todavía no podés conectar WhatsApp">
                            <ul className="list-disc space-y-1 pl-5">
                                {blockers.map((code) => <li key={code}>{blockerMessage(code)}</li>)}
                            </ul>
                        </Notice>
                    ) : null}
                    {canConnect ? (
                        <>
                            <p className="text-sm text-slate-600">
                                Se abre una ventana de Meta para que elijas tu cuenta de WhatsApp Business y el número. Mi
                                Rubro nunca ve tu contraseña de Facebook.
                            </p>
                            {data.coexistence_enabled ? (
                                <p className="text-xs text-slate-500">
                                    Si ya usás ese número en la app WhatsApp Business, podés conectarlo y seguir usando la app.
                                </p>
                            ) : (
                                <p className="text-xs text-slate-500">
                                    Usá un número que no esté en uso en la app WhatsApp Business.
                                </p>
                            )}
                            {sdkState === 'error' ? (
                                <Notice tone="danger" title="No pudimos preparar la conexión" live>
                                    <p>{SDK_ERROR_MESSAGE}</p>
                                    <Actions>
                                        <button type="button" className={SECONDARY} onClick={flow.retrySdk}>
                                            Reintentar
                                        </button>
                                    </Actions>
                                </Notice>
                            ) : (
                                <button
                                    type="button"
                                    className={PRIMARY}
                                    disabled={sdkState !== 'ready' || flow.previousWindowOpen}
                                    aria-busy={sdkState === 'loading'}
                                    onClick={() => void flow.connect()}
                                >
                                    {connectLabel}
                                </button>
                            )}
                        </>
                    ) : null}
                </div>
            ) : null}
        </section>
    );
}
