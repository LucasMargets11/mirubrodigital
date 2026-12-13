"use client";

// Emisión simulada (API DEV) en el detalle de la venta.
//
// Preparar → revisar datos e importes → confirmar → solicitar emisión DEV.
// La pantalla no decide nada que el servidor no vuelva a comprobar: permisos,
// autorización de un solo uso, hash del pedido, bloqueos por venta y PDV. No
// carga ni muestra credenciales. La emisión la hace un proceso aparte.

import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import {
    authorizeDevEmission,
    errorStatus,
    fetchSaleVouchers,
    fetchVoucherReview,
    fiscalErrorBody,
    fiscalErrorCodes,
    prepareInvoice,
    requestDevEmission,
    requestReconcile,
    RequestTimeoutError,
} from '@/features/fiscal/api';
import { clearIntent, getOrCreateIntentKey } from '@/features/fiscal/intent';
import { PENDING_NOTICE_MS, POLL_INTERVAL_MS, TRACKING_MAX_MS, useVoucherTracking, voucherHistoryKey } from '@/features/fiscal/tracking';
import type { DevConfirmations, FiscalIssue, ReviewPackage } from '@/features/fiscal/types';
import {
    activeRequest,
    buildTimeline,
    currentVoucher,
    formatDateTime,
    formatMoney,
    latestRequest,
    messageForCodes,
    PAYMENT_CONDITIONS,
    REQUEST_STATUS,
    shortHash,
    SIMULATED_NOTICE,
    VOUCHER_STATUS,
} from '@/features/fiscal/view-models';

type Props = {
    saleId: string;
    /** Permiso efectivo `issue_invoices` (preparar, revisar, conciliar). */
    canIssue: boolean;
    /** Permisos efectivos `issue_invoices` y `emit_dev_invoices` (autorizar y solicitar). */
    canEmitDev: boolean;
    /** Reloj inyectable para pruebas. */
    now?: () => number;
};

const EMPTY_CONFIRMATIONS: DevConfirmations = {
    plan_api_dev_confirmed: false,
    arca_not_linked_confirmed: false,
    responsable_inscripto_confirmed: false,
    billing_scope_confirmed: false,
};

const CONFIRMATION_LABELS: Array<{ key: keyof DevConfirmations; label: string }> = [
    { key: 'plan_api_dev_confirmed', label: 'El espacio del proveedor tiene el plan API DEV activo.' },
    { key: 'arca_not_linked_confirmed', label: 'El espacio de prueba NO está enlazado con ARCA.' },
    { key: 'responsable_inscripto_confirmed', label: 'El emisor de prueba figura como Responsable Inscripto.' },
    { key: 'billing_scope_confirmed', label: 'El alcance del punto de venta (productos / servicios) coincide con el panel.' },
];

const btnPrimary =
    'rounded-full border border-slate-900 bg-slate-900 px-5 py-2 text-sm font-semibold text-white transition disabled:cursor-not-allowed disabled:border-slate-200 disabled:bg-slate-200';
const btnSecondary =
    'rounded-full border border-slate-200 px-4 py-2 text-sm font-semibold text-slate-600 transition hover:border-slate-900 hover:text-slate-900 disabled:cursor-not-allowed disabled:border-slate-100 disabled:text-slate-300';

function useTicker(active: boolean, now: () => number, everyMs = 5_000) {
    const [tick, setTick] = useState(now);
    useEffect(() => {
        if (!active) return;
        // Las actualizaciones llegan desde los temporizadores, no del efecto.
        const first = setTimeout(() => setTick(now()), 0);
        const timer = setInterval(() => setTick(now()), everyMs);
        return () => {
            clearTimeout(first);
            clearInterval(timer);
        };
    }, [active, now, everyMs]);
    return tick;
}

function Notice({ tone, children, testId }: { tone: 'info' | 'warn' | 'bad' | 'good'; children: ReactNode; testId?: string }) {
    const styles = {
        info: 'border-sky-200 bg-sky-50 text-sky-800',
        warn: 'border-amber-200 bg-amber-50 text-amber-800',
        bad: 'border-rose-200 bg-rose-50 text-rose-700',
        good: 'border-emerald-200 bg-emerald-50 text-emerald-700',
    }[tone];
    return (
        <div role={tone === 'bad' ? 'alert' : 'status'} data-testid={testId} className={`rounded-2xl border px-4 py-3 text-sm ${styles}`}>
            {children}
        </div>
    );
}

function IssueList({ issues }: { issues: FiscalIssue[] }) {
    if (!issues.length) return null;
    return (
        <ul className="mt-1 list-disc space-y-1 pl-5">
            {issues.map((issue) => (
                <li key={issue.code}>{issue.message || issue.code}</li>
            ))}
        </ul>
    );
}

export function FiscalDevEmissionPanel({ saleId, canIssue, canEmitDev, now = Date.now }: Props) {
    const queryClient = useQueryClient();
    const vouchersKey = ['fiscal', 'sale-vouchers', saleId];
    const vouchersQuery = useQuery({ queryKey: vouchersKey, queryFn: () => fetchSaleVouchers(saleId), refetchOnWindowFocus: false });
    const current = currentVoucher(vouchersQuery.data);
    const tracking = useVoucherTracking(current?.id ?? null, now);
    const history = tracking.history && current && tracking.history.voucher.id === current.id ? tracking.history : undefined;

    const status = history?.voucher.status;
    const auth = history?.authorization ?? null;
    const active = activeRequest(history);
    const latest = latestRequest(history);
    const isDraft = status === 'draft';
    const authConsumed = Boolean(auth?.consumed_at);
    const draftEditable = isDraft && !active && !authConsumed && !history?.emission_requests.some((r) => r.status !== 'blocked');

    // Una solicitud bloqueada (sin envío) cierra esa intención: el próximo
    // intento con la misma autorización es una intención nueva, con otra clave.
    useEffect(() => {
        if (current && latest && latest.status === 'blocked' && auth && latest.authorization === auth.id) {
            clearIntent(current.id);
        }
    }, [current, latest, auth]);

    // ------------------------------------------------------------ revisión
    const reviewQuery = useQuery({
        queryKey: ['fiscal', 'voucher-review', current?.id ?? 'none'],
        queryFn: () => fetchVoucherReview(current!.id),
        enabled: Boolean(canIssue && current && draftEditable),
        refetchOnWindowFocus: false,
    });
    const review: ReviewPackage | undefined = reviewQuery.data && reviewQuery.data.voucher.id === current?.id ? reviewQuery.data : undefined;
    const reviewKey = review ? `${review.voucher.id}:${review.request_sha256}` : null;

    // Las confirmaciones valen solo para el borrador y el hash que se vieron.
    const [confirm, setConfirm] = useState<{ key: string | null; checks: DevConfirmations }>({ key: null, checks: EMPTY_CONFIRMATIONS });
    const checks = confirm.key === reviewKey ? confirm.checks : EMPTY_CONFIRMATIONS;
    const allChecked = Object.values(checks).every(Boolean);
    const [reviewChanged, setReviewChanged] = useState(false);
    // Última revisión vista. Si cambia el borrador o su hash, se avisa (ajuste
    // durante el render). Las confirmaciones ya quedan vacías porque están
    // atadas a `reviewKey`.
    const [seenReviewKey, setSeenReviewKey] = useState<string | null>(null);
    if (reviewKey && reviewKey !== seenReviewKey) {
        if (seenReviewKey) setReviewChanged(true);
        setSeenReviewKey(reviewKey);
    }

    const nowMs = useTicker(Boolean(active) || Boolean(auth && !authConsumed), now);
    const authExpired = Boolean(auth?.expires_at && new Date(auth.expires_at).getTime() <= nowMs);
    const authMatches = Boolean(auth && !authConsumed && !authExpired && review && auth.request_sha256 === review.request_sha256);
    const authStale = Boolean(auth && !authConsumed && review && !authMatches);

    // ------------------------------------------------------------ acciones
    const [message, setMessage] = useState<{ tone: 'info' | 'warn' | 'bad' | 'good'; text: string; issues?: FiscalIssue[] } | null>(null);
    const [paymentCondition, setPaymentCondition] = useState<number>(201);

    const refreshAll = async () => {
        await queryClient.invalidateQueries({ queryKey: vouchersKey });
        if (current) {
            await queryClient.invalidateQueries({ queryKey: voucherHistoryKey(current.id) });
            await queryClient.invalidateQueries({ queryKey: ['fiscal', 'voucher-review', current.id] });
        }
    };

    const prepareMutation = useMutation({
        mutationFn: () => prepareInvoice(saleId, paymentCondition),
        onSuccess: async () => {
            setMessage(null);
            setReviewChanged(false);
            setSeenReviewKey(null);
            setConfirm({ key: null, checks: EMPTY_CONFIRMATIONS });
            await refreshAll();
        },
        onError: (error) => {
            const body = fiscalErrorBody(error);
            const blocking = body?.blocking ?? [];
            setMessage({
                tone: 'bad',
                text: blocking.length ? 'No se pudo preparar el comprobante:' : messageForCodes(fiscalErrorCodes(error), 'No se pudo preparar el comprobante.'),
                issues: blocking,
            });
            if (blocking.some((b) => b.code === 'emission_request_in_progress')) void refreshAll();
        },
    });

    const authorizeMutation = useMutation({
        mutationFn: () => authorizeDevEmission(review!.voucher.id, review!.request_sha256, checks),
        onSuccess: async () => {
            setMessage({ tone: 'good', text: 'Emisión de prueba autorizada. Ya podés solicitarla.' });
            await queryClient.invalidateQueries({ queryKey: voucherHistoryKey(current!.id) });
        },
        onError: async (error) => {
            const codes = fiscalErrorCodes(error);
            const body = fiscalErrorBody(error);
            if (codes.includes('request_changed')) {
                setConfirm({ key: null, checks: EMPTY_CONFIRMATIONS });
                setReviewChanged(true);
                await queryClient.invalidateQueries({ queryKey: ['fiscal', 'voucher-review', current!.id] });
            }
            setMessage({ tone: 'bad', text: messageForCodes(codes, body?.message || 'No se pudo autorizar.') });
        },
    });

    // Doble clic: la clave es la misma (una por intención) y además no se
    // dispara un segundo POST mientras el primero no terminó.
    const emitInFlight = useRef(false);
    const [emitRetryable, setEmitRetryable] = useState(false);
    const emitMutation = useMutation({
        mutationFn: () => {
            const key = getOrCreateIntentKey(current!.id, auth!.id);
            return requestDevEmission(current!.id, auth!.id, key);
        },
        onSuccess: async () => {
            setEmitRetryable(false);
            setMessage({ tone: 'info', text: 'Emisión solicitada. La procesa un proceso aparte; seguimos su estado.' });
            await queryClient.invalidateQueries({ queryKey: voucherHistoryKey(current!.id) });
            tracking.startTracking();
        },
        onError: async (error) => {
            const codes = fiscalErrorCodes(error);
            const body = fiscalErrorBody(error);
            const noAnswer = error instanceof RequestTimeoutError || error instanceof TypeError || errorStatus(error) === null || (errorStatus(error) ?? 0) >= 500;
            if (noAnswer) {
                // La solicitud pudo haberse registrado: se reintenta con la misma clave.
                setEmitRetryable(true);
                setMessage({
                    tone: 'warn',
                    text: 'Sin respuesta del servidor. La solicitud pudo haberse registrado: reintentá y usaremos la misma solicitud, sin duplicarla.',
                });
            } else if (codes.includes('emission_already_requested')) {
                setEmitRetryable(false);
                setMessage({ tone: 'info', text: messageForCodes(codes) });
            } else {
                setEmitRetryable(false);
                setMessage({ tone: 'bad', text: messageForCodes(codes, body?.message || 'No se pudo solicitar la emisión.') });
            }
            await queryClient.invalidateQueries({ queryKey: voucherHistoryKey(current!.id) });
            tracking.startTracking();
        },
        onSettled: () => {
            emitInFlight.current = false;
        },
    });
    const emit = () => {
        if (emitInFlight.current) return;
        emitInFlight.current = true;
        emitMutation.mutate();
    };

    const reconcileMutation = useMutation({
        mutationFn: () => requestReconcile(current!.id),
        onSuccess: async () => {
            setMessage({ tone: 'info', text: 'Conciliación pedida. La hace el proceso aparte; no se reenvía nada.' });
            await queryClient.invalidateQueries({ queryKey: voucherHistoryKey(current!.id) });
            tracking.startTracking();
        },
        onError: (error) => {
            const body = fiscalErrorBody(error);
            const codes = fiscalErrorCodes(error);
            setMessage({
                tone: errorStatus(error) === 429 ? 'warn' : 'bad',
                text: messageForCodes(codes, body?.message || 'No se pudo pedir la conciliación.'),
            });
        },
    });

    // ------------------------------------------------------------ derivados
    const timeline = useMemo(() => (history ? buildTimeline(history) : []), [history]);
    const pendingTooLong = Boolean(
        active && active.status === 'pending' && active.created_at && nowMs - new Date(active.created_at).getTime() >= PENDING_NOTICE_MS,
    );
    const lastEnqueue = history ? [...history.attempts].reverse().find((a) => a.operation === 'encolar') : undefined;
    const canPrepareNew = canIssue && (!current || status === 'rejected' || status === 'not_issued');
    const canReprepareDraft = canIssue && isDraft && draftEditable;
    const reconciliation = history?.reconciliation;
    const manualBlockedUntil = reconciliation?.manual_available_at ? new Date(reconciliation.manual_available_at).getTime() : null;
    const reconcileDisabled =
        !reconciliation?.reconcilable ||
        Boolean(reconciliation?.manual_requested_at) ||
        (manualBlockedUntil !== null && manualBlockedUntil > nowMs) ||
        reconcileMutation.isPending;

    // ------------------------------------------------------------ vista
    return (
        <section className="rounded-3xl border border-slate-200 bg-white p-5 shadow-sm" aria-labelledby="fiscal-dev-title" data-testid="fiscal-dev-panel">
            <div className="flex flex-col gap-2 md:flex-row md:items-center md:justify-between">
                <div>
                    <p className="text-xs uppercase tracking-[0.2em] text-slate-400">Factura electrónica · ambiente de prueba</p>
                    <h2 id="fiscal-dev-title" className="text-lg font-semibold text-slate-900">Emisión simulada</h2>
                </div>
                <span className="self-start rounded-full border border-amber-200 bg-amber-50 px-3 py-1 text-xs font-semibold text-amber-800" data-testid="simulated-notice">
                    {SIMULATED_NOTICE}
                </span>
            </div>

            <div className="mt-4 space-y-4">
                {vouchersQuery.isLoading ? <p className="text-sm text-slate-500">Cargando comprobantes…</p> : null}
                {vouchersQuery.isError ? (
                    <Notice tone="bad">
                        {errorStatus(vouchersQuery.error) === 403
                            ? 'Tu usuario no puede ver los comprobantes electrónicos.'
                            : 'No pudimos cargar los comprobantes electrónicos de esta venta.'}
                    </Notice>
                ) : null}

                {message ? (
                    <Notice tone={message.tone} testId="panel-message">
                        <p>{message.text}</p>
                        {message.issues ? <IssueList issues={message.issues} /> : null}
                    </Notice>
                ) : null}

                {/* Estado del comprobante y de la solicitud, por separado */}
                {history ? (
                    <div className="grid gap-3 md:grid-cols-2">
                        <div className="rounded-2xl border border-slate-100 bg-slate-50 p-4" data-testid="voucher-status">
                            <p className="text-xs uppercase tracking-wide text-slate-400">Comprobante</p>
                            <div className="mt-1 flex items-center gap-2">
                                <span className={`rounded-full px-3 py-1 text-xs font-semibold ${VOUCHER_STATUS[history.voucher.status]?.tone ?? 'bg-slate-100 text-slate-700'}`}>
                                    {VOUCHER_STATUS[history.voucher.status]?.label ?? history.voucher.status_label}
                                </span>
                                <span className="text-sm text-slate-500">
                                    {history.voucher.voucher_type}
                                    {history.voucher.point_of_sale_number ? ` · PV ${history.voucher.point_of_sale_number}` : ''}
                                    {history.voucher.number ? ` · N.º ${history.voucher.number}` : ''}
                                </span>
                            </div>
                            <p className="mt-2 text-sm text-slate-600">{VOUCHER_STATUS[history.voucher.status]?.hint}</p>
                            <p className="mt-1 text-sm font-semibold text-slate-900">{formatMoney(history.voucher.total)}</p>
                        </div>
                        <div className="rounded-2xl border border-slate-100 bg-slate-50 p-4" data-testid="request-status">
                            <p className="text-xs uppercase tracking-wide text-slate-400">Solicitud de emisión</p>
                            {latest ? (
                                <>
                                    <div className="mt-1">
                                        <span className={`rounded-full px-3 py-1 text-xs font-semibold ${REQUEST_STATUS[latest.status]?.tone ?? ''}`}>
                                            {REQUEST_STATUS[latest.status]?.label ?? latest.status_label}
                                        </span>
                                    </div>
                                    <p className="mt-2 text-sm text-slate-600">
                                        Pedida {formatDateTime(latest.created_at)}
                                        {latest.requested_by ? ` por ${latest.requested_by}` : ''}.
                                    </p>
                                    {latest.status === 'completed' ? (
                                        <p className="mt-1 text-xs text-slate-500">
                                            Terminada significa que el proceso aparte hizo su parte. El resultado es el estado del comprobante.
                                        </p>
                                    ) : null}
                                    {latest.result_codes.length && latest.status === 'blocked' ? (
                                        <p className="mt-1 text-xs text-rose-700">{messageForCodes(latest.result_codes, latest.result_codes.join(', '))}</p>
                                    ) : null}
                                </>
                            ) : (
                                <p className="mt-1 text-sm text-slate-500">Sin solicitudes.</p>
                            )}
                        </div>
                    </div>
                ) : null}

                {/* Seguimiento */}
                {history && tracking.tracking ? (
                    <p className="text-xs text-slate-500" data-testid="tracking-on">
                        Actualizando el estado cada {POLL_INTERVAL_MS / 1000} s (hasta {TRACKING_MAX_MS / 60000} minutos).
                    </p>
                ) : null}
                {pendingTooLong ? (
                    <Notice tone="warn" testId="pending-notice">
                        La solicitud sigue pendiente de procesamiento (pedida el {formatDateTime(active?.created_at)}): todavía no la tomó el proceso aparte.
                    </Notice>
                ) : null}
                {history && tracking.paused ? (
                    <Notice tone="info" testId="tracking-paused">
                        <p className="font-semibold">Seguimiento pausado</p>
                        <p className="mt-1">El resultado todavía no es final. No significa que se haya rechazado.</p>
                        <button type="button" className={`${btnSecondary} mt-2`} onClick={() => tracking.startTracking()}>
                            Actualizar estado
                        </button>
                    </Notice>
                ) : null}

                {/* Resultado incierto o en revisión: sin reenvío, solo conciliar */}
                {history && (status === 'uncertain' || status === 'review') ? (
                    <Notice tone="warn" testId="manual-review">
                        <p className="font-semibold">{status === 'review' ? 'Requiere revisión manual' : 'Resultado incierto'}</p>
                        <p className="mt-1">
                            No se vuelve a emitir este comprobante. Conciliamos con el proveedor por su referencia
                            {reconciliation ? ` (consultas automáticas: ${reconciliation.auto_count} de ${reconciliation.auto_max})` : ''}.
                        </p>
                        {history.voucher.review_reason ? <p className="mt-1 text-xs">Motivo: {history.voucher.review_reason}</p> : null}
                        {canIssue ? (
                            <button
                                type="button"
                                className={`${btnSecondary} mt-2`}
                                disabled={reconcileDisabled}
                                onClick={() => reconcileMutation.mutate()}
                            >
                                {reconcileMutation.isPending ? 'Pidiendo…' : reconciliation?.manual_requested_at ? 'Conciliación pedida' : 'Conciliar'}
                            </button>
                        ) : null}
                    </Notice>
                ) : null}

                {/* Rechazo: errores del proveedor y otro comprobante (no reenvío) */}
                {history && status === 'rejected' ? (
                    <Notice tone="bad" testId="rejected">
                        <p className="font-semibold">El proveedor rechazó el comprobante</p>
                        {lastEnqueue?.provider?.errors?.length ? (
                            <ul className="mt-1 list-disc pl-5">
                                {lastEnqueue.provider.errors.map((e) => (
                                    <li key={e}>{e}</li>
                                ))}
                            </ul>
                        ) : null}
                        <p className="mt-1">Este comprobante no se reenvía. Si corregiste la causa, prepará otro.</p>
                    </Notice>
                ) : null}

                {history && status === 'issued' ? (
                    <Notice tone="good" testId="issued">
                        Comprobante emitido en el ambiente de prueba{history.voucher.number ? `, N.º ${history.voucher.number}` : ''}. {SIMULATED_NOTICE}.
                    </Notice>
                ) : null}

                {/* Preparar */}
                {canPrepareNew || canReprepareDraft ? (
                    <div className="flex flex-col gap-3 rounded-2xl border border-slate-100 p-4 md:flex-row md:items-end md:justify-between">
                        <label className="block text-sm font-semibold text-slate-700">
                            Condición de pago
                            <select
                                value={paymentCondition}
                                onChange={(event) => setPaymentCondition(Number(event.target.value))}
                                className="mt-1 w-full rounded-2xl border border-slate-200 px-4 py-2 text-sm text-slate-600 focus:border-slate-900 focus:outline-none md:w-64"
                            >
                                {PAYMENT_CONDITIONS.map((option) => (
                                    <option key={option.value} value={option.value}>
                                        {option.label}
                                    </option>
                                ))}
                            </select>
                        </label>
                        <button type="button" className={canReprepareDraft ? btnSecondary : btnPrimary} disabled={prepareMutation.isPending} onClick={() => prepareMutation.mutate()}>
                            {prepareMutation.isPending
                                ? 'Preparando…'
                                : canReprepareDraft
                                    ? 'Preparar de nuevo'
                                    : current
                                        ? 'Preparar otro comprobante'
                                        : 'Preparar comprobante'}
                        </button>
                    </div>
                ) : null}
                {!canIssue && !current && !vouchersQuery.isLoading ? (
                    <p className="text-sm text-slate-500">Todavía no hay comprobante electrónico para esta venta.</p>
                ) : null}

                {/* Revisión */}
                {draftEditable && canIssue ? (
                    <div className="space-y-4 rounded-2xl border border-slate-200 p-4" data-testid="review">
                        <div className="flex items-center justify-between">
                            <h3 className="text-sm font-semibold text-slate-900">Revisá los datos e importes</h3>
                            <span className="font-mono text-xs text-slate-400" title="Huella del pedido revisado">
                                Pedido {shortHash(review?.request_sha256)}
                            </span>
                        </div>
                        {reviewQuery.isLoading ? <p className="text-sm text-slate-500">Cargando revisión…</p> : null}
                        {reviewChanged ? (
                            <Notice tone="warn" testId="review-changed">
                                El borrador cambió desde la última revisión. Las confirmaciones anteriores se borraron: revisá de nuevo.
                            </Notice>
                        ) : null}
                        {review ? <ReviewDetails review={review} /> : null}

                        {review && review.presend_issues.length ? (
                            <Notice tone="bad">
                                <p>Antes de emitir hay que resolver:</p>
                                <IssueList issues={review.presend_issues} />
                            </Notice>
                        ) : null}

                        {review && !review.dev_emission_available ? (
                            <Notice tone="info">La emisión de prueba está apagada en este ambiente.</Notice>
                        ) : null}

                        {review && review.dev_emission_available && !canEmitDev ? (
                            <Notice tone="info" testId="no-emit-permission">
                                Tu usuario puede preparar y revisar, pero no autorizar ni solicitar emisiones de prueba.
                            </Notice>
                        ) : null}

                        {authStale ? (
                            <Notice tone="warn" testId="auth-stale">
                                La autorización existente ya no corresponde al borrador actual{authExpired ? ' (venció)' : ''}. Prepará de nuevo para volver a confirmar.
                            </Notice>
                        ) : null}

                        {/* Confirmar (autorización de un solo uso) */}
                        {review && review.dev_emission_available && canEmitDev && !auth && !review.presend_issues.length ? (
                            <fieldset className="space-y-2" data-testid="confirmations">
                                <legend className="text-sm font-semibold text-slate-900">Confirmá en el panel del proveedor</legend>
                                {CONFIRMATION_LABELS.map(({ key, label }) => (
                                    <label key={key} className="flex items-start gap-2 text-sm text-slate-700">
                                        <input
                                            type="checkbox"
                                            className="mt-1"
                                            checked={checks[key]}
                                            onChange={(event) =>
                                                setConfirm({ key: reviewKey, checks: { ...checks, [key]: event.target.checked } })
                                            }
                                        />
                                        <span>{label}</span>
                                    </label>
                                ))}
                                <div className="flex justify-end">
                                    <button
                                        type="button"
                                        className={btnPrimary}
                                        disabled={!allChecked || authorizeMutation.isPending}
                                        onClick={() => {
                                            setReviewChanged(false);
                                            authorizeMutation.mutate();
                                        }}
                                    >
                                        {authorizeMutation.isPending ? 'Confirmando…' : 'Confirmar'}
                                    </button>
                                </div>
                            </fieldset>
                        ) : null}

                        {/* Solicitar emisión DEV */}
                        {authMatches && canEmitDev && review?.dev_emission_available ? (
                            <div className="flex flex-col gap-2 rounded-2xl bg-slate-50 p-4 md:flex-row md:items-center md:justify-between" data-testid="emit">
                                <p className="text-sm text-slate-600">
                                    Autorizado por {auth?.authorized_by || '—'} · vence {formatDateTime(auth?.expires_at)} · un solo uso.
                                </p>
                                <button type="button" className={btnPrimary} disabled={emitMutation.isPending} onClick={emit}>
                                    {emitMutation.isPending ? 'Solicitando…' : emitRetryable ? 'Reintentar solicitud' : 'Solicitar emisión DEV'}
                                </button>
                            </div>
                        ) : null}
                    </div>
                ) : null}

                {/* Historial */}
                {history && timeline.length ? (
                    <details className="rounded-2xl border border-slate-100 p-4" open data-testid="timeline">
                        <summary className="cursor-pointer text-sm font-semibold text-slate-900">Historial</summary>
                        <ol className="mt-3 space-y-2">
                            {timeline.map((entry) => (
                                <li key={entry.id} className="flex gap-3 text-sm">
                                    <span className="w-36 shrink-0 font-mono text-xs text-slate-400">{formatDateTime(entry.at)}</span>
                                    <span>
                                        <span
                                            className={
                                                entry.tone === 'bad'
                                                    ? 'font-semibold text-rose-700'
                                                    : entry.tone === 'warn'
                                                        ? 'font-semibold text-amber-800'
                                                        : entry.tone === 'good'
                                                            ? 'font-semibold text-emerald-700'
                                                            : 'font-semibold text-slate-800'
                                            }
                                        >
                                            {entry.title}
                                        </span>
                                        {entry.detail ? <span className="block text-xs text-slate-500">{entry.detail}</span> : null}
                                    </span>
                                </li>
                            ))}
                        </ol>
                        {reconciliation?.next_at ? (
                            <p className="mt-3 text-xs text-slate-500">Próxima conciliación automática: {formatDateTime(reconciliation.next_at)}.</p>
                        ) : null}
                        {history.supersedes.length ? (
                            <p className="mt-1 text-xs text-slate-500">Reemplaza a {history.supersedes.length} borrador(es) anterior(es), conservados como descartados.</p>
                        ) : null}
                    </details>
                ) : null}
            </div>
        </section>
    );
}

function ReviewDetails({ review }: { review: ReviewPackage }) {
    const cliente = review.request.cliente ?? {};
    const comp = review.request.comprobante ?? {};
    const calc = review.calculation ?? {};
    return (
        <div className="space-y-3 text-sm text-slate-600">
            <dl className="grid gap-3 sm:grid-cols-3">
                <div>
                    <dt className="text-xs uppercase tracking-wide text-slate-400">Comprobante</dt>
                    <dd className="font-semibold text-slate-900">{comp.tipo ?? review.voucher.voucher_type}</dd>
                    <p className="text-xs">PV {comp.punto_venta ?? review.voucher.point_of_sale_number ?? '—'} · fecha {comp.fecha ?? '—'}</p>
                </div>
                <div>
                    <dt className="text-xs uppercase tracking-wide text-slate-400">Receptor</dt>
                    <dd className="font-semibold text-slate-900">{cliente.razon_social || 'Consumidor final'}</dd>
                    <p className="text-xs">
                        {cliente.documento_tipo ?? ''} {cliente.documento_nro ?? ''} · {cliente.condicion_iva ?? ''}
                    </p>
                </div>
                <div>
                    <dt className="text-xs uppercase tracking-wide text-slate-400">Reglas</dt>
                    <dd className="text-xs">Vencimiento de pago: {comp.vencimiento ?? '—'}</dd>
                    {comp.periodo_facturado_desde ? (
                        <dd className="text-xs">
                            Período: {comp.periodo_facturado_desde} a {comp.periodo_facturado_hasta}
                        </dd>
                    ) : null}
                </div>
            </dl>
            <table className="min-w-full divide-y divide-slate-100 text-sm">
                <thead>
                    <tr className="text-left text-xs uppercase tracking-wide text-slate-500">
                        <th className="px-2 py-1">Detalle</th>
                        <th className="px-2 py-1">Cant.</th>
                        <th className="px-2 py-1">Unitario sin IVA</th>
                        <th className="px-2 py-1 text-right">IVA</th>
                    </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                    {(comp.detalle ?? []).map((row, index) => (
                        <tr key={index}>
                            <td className="px-2 py-1 text-slate-900">{row.producto?.descripcion ?? '—'}</td>
                            <td className="px-2 py-1">{String(row.cantidad ?? '')}</td>
                            <td className="px-2 py-1">{formatMoney(row.producto?.precio_unitario_sin_iva)}</td>
                            <td className="px-2 py-1 text-right">{String(row.producto?.alicuota ?? '')}%</td>
                        </tr>
                    ))}
                </tbody>
            </table>
            <div className="text-right">
                {comp.bonificacion ? <p>Bonificación {formatMoney(comp.bonificacion)}</p> : null}
                <p>Neto {formatMoney(calc.net_total ?? review.voucher.net_total)}</p>
                <p>IVA {formatMoney(calc.vat_total ?? review.voucher.vat_total)}</p>
                <p className="text-base font-semibold text-slate-900" data-testid="review-total">
                    Total {formatMoney(comp.total ?? review.voucher.total)}
                </p>
                {review.voucher.sale_total && review.voucher.sale_total !== review.voucher.total ? (
                    <p className="text-xs text-amber-700">Total de la venta: {formatMoney(review.voucher.sale_total)}</p>
                ) : null}
            </div>
        </div>
    );
}

