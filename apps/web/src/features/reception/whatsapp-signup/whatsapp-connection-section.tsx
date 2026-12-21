"use client";

import type { ReactNode } from 'react';

import { ApiError } from '@/lib/api/client';

import { ATTENTION_LABELS, CARD, PRIMARY, SECONDARY, attentionStateOf, useReceptionistConfig } from '../receptionist-config-form';
import { INCOMPLETE_MESSAGES, MODE_LABELS, SDK_ERROR_MESSAGE, blockerMessage, errorMessage } from './messages';
import { PROCESSING_STATUSES, RESUMABLE_STATUSES, type ConnectedChannel, type EmbeddedSignupAttempt } from './types';
import { useWhatsAppSignup, type FlowPhase } from './use-whatsapp-signup';

/**
 * PROD-14 (PR 2) — Conexión de WhatsApp Business por Embedded Signup, dentro
 * de «Mi agente». El backend decide disponibilidad, permisos, elegibilidad y
 * estado; esta sección solo los muestra. Con la funcionalidad apagada (404) no
 * se renderiza nada y no se carga el SDK de Meta.
 *
 * Fuera de alcance (PR 3): desconectar o revocar un número.
 */

type Tone = 'neutral' | 'success' | 'warning' | 'danger' | 'info';

const BADGE: Record<Tone, string> = {
    neutral: 'bg-slate-100 text-slate-600',
    success: 'bg-emerald-50 text-emerald-700',
    warning: 'bg-amber-100 text-amber-800',
    danger: 'bg-rose-50 text-rose-700',
    info: 'bg-sky-50 text-sky-700',
};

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

function ChannelRow({ channel }: { channel: ConnectedChannel }) {
    const coexistence = channel.onboarding_mode === 'coexistence';
    return (
        <li className="space-y-2 rounded-xl border border-slate-200 p-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="min-w-0">
                    <p className="truncate text-sm font-semibold text-slate-900">{phoneLabel(channel)}</p>
                    {channel.verified_name ? <p className="truncate text-xs text-slate-500">{channel.verified_name}</p> : null}
                </div>
                <div className="flex flex-wrap gap-1.5">
                    {channel.status === 'active' ? <Badge tone="success">Cuenta vinculada</Badge> : <Badge tone="warning">Requiere atención</Badge>}
                    {channel.onboarding_mode ? <Badge tone="neutral">{MODE_LABELS[channel.onboarding_mode]}</Badge> : null}
                </div>
            </div>
            {channel.status !== 'active' ? (
                <p className="text-xs text-amber-800">
                    Mi Rubro no puede usar este número en este momento. El equipo de Mi Rubro lo va a revisar con vos.
                </p>
            ) : null}
            {coexistence ? (
                <p className="text-xs text-slate-600">
                    Este número también se usa desde la app WhatsApp Business. Por ahora la atención automática no está
                    disponible para números compartidos con la app: los mensajes quedan en tu bandeja para responderlos vos.
                </p>
            ) : null}
        </li>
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
    const flowActive = phase.kind !== 'idle';
    const blockers = (data.blockers as string[]).filter((code) => code !== 'embedded_signup_disabled');

    // El alta recién confirmada por el servidor se refleja aunque la consulta no se haya refrescado.
    const badge = connected || phase.kind === 'completed' ? (
        <Badge tone="success">Cuenta vinculada</Badge>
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
                    {channels.map((channel) => <ChannelRow key={channel.id} channel={channel} />)}
                </ul>
            ) : null}

            {channels.length > 0 && !flowActive ? (
                <p className="text-xs text-slate-500">
                    Es lo que Mi Rubro registró al vincular la cuenta, no una verificación en tiempo real con Meta.
                    Para cambiar o quitar el número, escribile al equipo de Mi Rubro.
                </p>
            ) : null}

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
