import type {
    EmissionRequestStatus,
    EmissionRequestSummary,
    VoucherHistory,
    VoucherListItem,
    VoucherStatus,
} from './types';

export const SIMULATED_NOTICE = 'Simulado (API DEV): sin validez fiscal';

export const PAYMENT_CONDITIONS: Array<{ value: number; label: string }> = [
    { value: 201, label: 'Contado' },
    { value: 210, label: 'Transferencia bancaria' },
    { value: 211, label: 'Tarjeta de crédito' },
    { value: 212, label: 'Tarjeta de débito' },
    { value: 216, label: 'MercadoPago' },
    { value: 215, label: 'Otros medios de pago electrónico' },
    { value: 202, label: '30 días' },
    { value: 205, label: 'Cuenta corriente' },
];

export const VOUCHER_STATUS: Record<VoucherStatus, { label: string; tone: string; hint: string }> = {
    draft: { label: 'Preparado', tone: 'bg-slate-100 text-slate-700', hint: 'Borrador sin enviar.' },
    discarded: { label: 'Descartado', tone: 'bg-slate-100 text-slate-500', hint: 'Reemplazado o descartado.' },
    sending: { label: 'Enviando', tone: 'bg-sky-100 text-sky-700', hint: 'El proceso aparte lo está enviando.' },
    queued: {
        label: 'En cola del proveedor',
        tone: 'bg-sky-100 text-sky-700',
        hint: 'El proveedor lo recibió. Falta confirmar el resultado.',
    },
    issued: { label: 'Emitido (simulado)', tone: 'bg-emerald-100 text-emerald-700', hint: SIMULATED_NOTICE },
    rejected: {
        label: 'Rechazado',
        tone: 'bg-rose-100 text-rose-700',
        hint: 'El proveedor lo rechazó. No se reenvía: se prepara otro comprobante.',
    },
    uncertain: {
        label: 'Resultado incierto',
        tone: 'bg-amber-100 text-amber-800',
        hint: 'No sabemos si llegó al proveedor. Se concilia; no se reenvía.',
    },
    review: {
        label: 'En revisión manual',
        tone: 'bg-amber-100 text-amber-800',
        hint: 'No se pudo resolver solo. Requiere revisión; no se reenvía.',
    },
    not_issued: {
        label: 'No emitido (confirmado)',
        tone: 'bg-slate-100 text-slate-700',
        hint: 'Se confirmó que no se emitió.',
    },
};

export const REQUEST_STATUS: Record<EmissionRequestStatus, { label: string; tone: string }> = {
    pending: { label: 'Pendiente de procesamiento', tone: 'bg-slate-100 text-slate-700' },
    processing: { label: 'En proceso', tone: 'bg-sky-100 text-sky-700' },
    completed: { label: 'Terminada', tone: 'bg-emerald-50 text-emerald-700' },
    blocked: { label: 'Bloqueada (sin envío)', tone: 'bg-rose-100 text-rose-700' },
    interrupted: { label: 'Interrumpida (resultado a conciliar)', tone: 'bg-amber-100 text-amber-800' },
};

const ERROR_MESSAGES: Record<string, string> = {
    request_changed: 'El borrador cambió desde la revisión. Revisá los datos y confirmá de nuevo.',
    authorization_exists: 'Este borrador ya tiene una autorización. Prepará otro comprobante para volver a confirmar.',
    dev_emission_unavailable: 'La emisión de prueba no está disponible en este ambiente.',
    emission_blocked: 'El comprobante no puede emitirse en este momento.',
    emission_already_requested: 'Ya hay una solicitud de emisión para este comprobante. Mostramos su estado.',
    idempotency_key_reused: 'La solicitud no coincide con una anterior. Recargá la página.',
    idempotency_key_invalid: 'No se pudo identificar la solicitud. Recargá la página.',
    reconcile_too_soon: 'Hay una conciliación reciente o en curso. Esperá un momento antes de volver a pedirla.',
    not_reconcilable: 'Este comprobante no se concilia en su estado actual.',
    environment_not_dev: 'Solo se concilian envíos del ambiente de prueba.',
    authorization_missing: 'Falta la autorización.',
    authorization_consumed: 'La autorización ya se usó.',
    authorization_expired: 'La autorización venció. Prepará otro comprobante.',
    authorization_request_changed: 'El borrador cambió después de autorizar. Prepará otro comprobante.',
    authorization_not_dev: 'La autorización no corresponde al ambiente de prueba.',
    dev_emission_switch_off: 'La emisión de prueba está apagada.',
    voucher_not_sendable: 'El comprobante ya no está en condiciones de enviarse.',
    point_of_sale_busy: 'El punto de venta tiene otro comprobante en curso. Esperá su resultado.',
    panel_not_attested: 'Faltan confirmaciones del panel.',
    emission_request_in_progress: 'El borrador tiene una emisión pedida en curso: esperá su resultado.',
    invoice_already_in_progress: 'La venta ya tiene una factura enviada, emitida o sin resolver.',
};

export function messageForCodes(codes: string[], fallback = 'No se pudo completar la acción.'): string {
    for (const code of codes) {
        if (ERROR_MESSAGES[code]) return ERROR_MESSAGES[code];
    }
    return fallback;
}

/** El comprobante «actual» de la venta: el más reciente no descartado. */
export function currentVoucher(vouchers: VoucherListItem[] | undefined): VoucherListItem | null {
    if (!vouchers?.length) return null;
    const live = vouchers.filter((v) => v.status !== 'discarded');
    const pool = live.length ? live : [];
    return [...pool].sort((a, b) => b.created_at.localeCompare(a.created_at))[0] ?? null;
}

export function activeRequest(history: VoucherHistory | undefined): EmissionRequestSummary | null {
    if (!history?.active_emission_request) return null;
    return history.emission_requests.find((r) => r.id === history.active_emission_request) ?? null;
}

export function latestRequest(history: VoucherHistory | undefined): EmissionRequestSummary | null {
    const list = history?.emission_requests ?? [];
    return list.length ? list[list.length - 1] : null;
}

export function shortHash(hash: string | undefined | null): string {
    if (!hash) return '—';
    return `${hash.slice(0, 8)}…${hash.slice(-4)}`;
}

export function formatMoney(value: string | number | undefined | null): string {
    const numeric = typeof value === 'number' ? value : Number(value ?? 0);
    return new Intl.NumberFormat('es-AR', {
        style: 'currency',
        currency: 'ARS',
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    }).format(Number.isNaN(numeric) ? 0 : numeric);
}

export function formatDateTime(value: string | null | undefined): string {
    if (!value) return '—';
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return '—';
    return date.toLocaleString('es-AR', {
        dateStyle: 'short',
        timeStyle: 'medium',
        timeZone: 'America/Argentina/Buenos_Aires',
    });
}

const OPERATION_LABELS: Record<string, string> = {
    encolar: 'Envío al proveedor',
    conciliar: 'Conciliación',
    numeracion: 'Consulta de numeración',
};

const OUTCOME_LABELS: Record<string, string> = {
    ok: 'respuesta correcta',
    provider_error: 'error informado por el proveedor',
    unverified: 'sin respuesta verificable',
    not_found: 'sin coincidencias',
};

const WEBHOOK_LABELS: Record<string, string> = {
    encolado: 'Aviso del proveedor: en cola',
    emitido: 'Aviso del proveedor: emitido',
    error: 'Aviso del proveedor: error',
};

export type TimelineEntry = {
    id: string;
    at: string;
    kind: 'authorization' | 'request' | 'attempt' | 'webhook' | 'reconcile' | 'voucher';
    title: string;
    detail?: string;
    tone?: 'neutral' | 'good' | 'bad' | 'warn';
};

/** Historial legible: solicitudes, intentos, eventos y conciliaciones, por hora. */
export function buildTimeline(history: VoucherHistory): TimelineEntry[] {
    const entries: TimelineEntry[] = [];
    const v = history.voucher;
    if (v.created_at) {
        entries.push({ id: `v-${v.id}`, at: v.created_at, kind: 'voucher', title: 'Comprobante preparado', detail: `${v.voucher_type} · ${formatMoney(v.total)}` });
    }
    const auth = history.authorization;
    if (auth?.authorized_at) {
        entries.push({
            id: `a-${auth.id}`,
            at: auth.authorized_at,
            kind: 'authorization',
            title: 'Emisión de prueba autorizada',
            detail: `${auth.authorized_by || 'Sin usuario'} · pedido ${shortHash(auth.request_sha256)}`,
        });
    }
    if (auth?.consumed_at) {
        entries.push({ id: `ac-${auth.id}`, at: auth.consumed_at, kind: 'authorization', title: 'Autorización usada (un solo uso)' });
    }
    for (const r of history.emission_requests) {
        if (r.created_at) {
            entries.push({ id: `r-${r.id}`, at: r.created_at, kind: 'request', title: 'Emisión solicitada', detail: r.requested_by || undefined });
        }
        if (r.claimed_at) {
            entries.push({ id: `rc-${r.id}`, at: r.claimed_at, kind: 'request', title: 'Solicitud tomada por el proceso aparte' });
        }
        if (r.finished_at) {
            const tone = r.status === 'completed' ? 'neutral' : r.status === 'blocked' ? 'bad' : 'warn';
            const codes = r.result_codes.length ? ` · ${r.result_codes.join(', ')}` : '';
            entries.push({
                id: `rf-${r.id}`,
                at: r.finished_at,
                kind: 'request',
                title: `Solicitud ${REQUEST_STATUS[r.status]?.label.toLowerCase() ?? r.status}`,
                detail: `${r.result_status ? `comprobante: ${VOUCHER_STATUS[r.result_status as VoucherStatus]?.label ?? r.result_status}` : ''}${codes}` || undefined,
                tone,
            });
        }
    }
    for (const a of history.attempts) {
        if (!a.created_at) continue;
        const errors = a.provider?.errors?.length ? ` · ${a.provider.errors.join(' / ')}` : '';
        const http = a.http_status ? `HTTP ${a.http_status}` : 'sin HTTP';
        const tone = a.outcome === 'ok' ? 'good' : a.outcome === 'provider_error' ? 'bad' : 'warn';
        entries.push({
            id: `t-${a.id}`,
            at: a.created_at,
            kind: a.operation === 'conciliar' ? 'reconcile' : 'attempt',
            title: `${OPERATION_LABELS[a.operation] ?? a.operation}: ${OUTCOME_LABELS[a.outcome] ?? a.outcome}`,
            detail: `${http}${a.duration_ms != null ? ` · ${a.duration_ms} ms` : ''}${errors}${a.error_detail ? ` · ${a.error_detail}` : ''}${a.reconcile_request && a.requested_by ? ` · pedida por ${a.requested_by}` : ''}`,
            tone,
        });
    }
    for (const m of history.reconcile_requests ?? []) {
        if (m.requested_at) {
            entries.push({ id: `m-${m.id}`, at: m.requested_at, kind: 'reconcile', title: 'Conciliación manual pedida', detail: m.requested_by || undefined });
        }
        if (m.finished_at && m.status === 'not_run') {
            entries.push({
                id: `mf-${m.id}`,
                at: m.finished_at,
                kind: 'reconcile',
                title: 'Conciliación manual sin consulta',
                detail: m.result_codes.join(', ') || undefined,
                tone: 'warn',
            });
        }
    }
    for (const w of history.webhook_events) {
        if (!w.received_at) continue;
        entries.push({
            id: `w-${w.event}-${w.received_at}`,
            at: w.received_at,
            kind: 'webhook',
            title: WEBHOOK_LABELS[w.event] ?? `Aviso del proveedor: ${w.event}`,
            detail: w.deliveries > 1 ? `recibido ${w.deliveries} veces (duplicados ignorados)` : undefined,
        });
    }
    return entries.sort((x, y) => x.at.localeCompare(y.at));
}
