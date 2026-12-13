"use client";

import { useCallback, useEffect, useState } from 'react';
import { useQuery } from '@tanstack/react-query';

import { fetchVoucherHistory } from './api';
import type { VoucherHistory } from './types';

/** Sondeo cada 5 s, como máximo 2 minutos por sesión de seguimiento. */
export const POLL_INTERVAL_MS = 5_000;
export const TRACKING_MAX_MS = 120_000;
/** Desde cuándo una solicitud `pending` se informa como «sigue pendiente». */
export const PENDING_NOTICE_MS = 60_000;

export const voucherHistoryKey = (voucherId: string) => ['fiscal', 'voucher-history', voucherId];

/** ¿Hay algo que todavía puede cambiar solo (sin acción de una persona)? */
export function needsTracking(history: VoucherHistory | undefined): boolean {
    if (!history) return false;
    if (history.active_emission_request) return true;
    const status = history.voucher.status;
    if (status === 'sending' || status === 'queued') return true;
    if (status === 'uncertain') {
        // Sigue cambiando solo mientras haya una conciliación programada o pedida.
        return Boolean(history.reconciliation.next_at || history.reconciliation.manual_requested_at);
    }
    return false;
}

export type TrackingState = {
    history: VoucherHistory | undefined;
    isLoading: boolean;
    isError: boolean;
    error: unknown;
    /** Hay una sesión de seguimiento en curso (sondeando). */
    tracking: boolean;
    /** Se agotaron los 2 minutos sin resultado final. No es un rechazo. */
    paused: boolean;
    /** Empieza (o reanuda) una sesión de seguimiento y consulta ya. */
    startTracking: () => void;
    /** Consulta una vez, sin abrir una sesión nueva. */
    refresh: () => Promise<unknown>;
};

export function useVoucherTracking(voucherId: string | null, now: () => number = Date.now): TrackingState {
    // Sesión de seguimiento: cuándo empezó y si ya se cumplieron los 2 minutos.
    const [session, setSession] = useState<{ startedAt: number; expired: boolean } | null>(null);
    // Comprobante para el que ya se decidió el seguimiento inicial (tras cargar).
    const [initialFor, setInitialFor] = useState<string | null>(null);
    const startedAt = session && !session.expired ? session.startedAt : null;

    const query = useQuery({
        queryKey: voucherHistoryKey(voucherId ?? 'none'),
        queryFn: () => fetchVoucherHistory(voucherId as string),
        enabled: Boolean(voucherId),
        refetchOnWindowFocus: false,
        refetchInterval: (q) => {
            if (startedAt === null) return false;
            if (!needsTracking(q.state.data as VoucherHistory | undefined)) return false;
            if (now() - startedAt >= TRACKING_MAX_MS) return false;
            return POLL_INTERVAL_MS;
        },
    });
    const history = query.data;
    const active = needsTracking(history);

    // Ajustes de estado durante el render (sin efectos):
    // - tras recargar la página, si hay una solicitud o un resultado en curso, se
    //   retoma el seguimiento (una vez por comprobante) en vez de ofrecer otra emisión;
    // - con un resultado estable, la sesión termina.
    if (voucherId && history && initialFor !== voucherId) {
        setInitialFor(voucherId);
        setSession(needsTracking(history) ? { startedAt: now(), expired: false } : null);
    } else if (session && history && !active) {
        setSession(null);
    }

    // A los 2 minutos la sesión queda «pausada» (el cambio llega desde el temporizador).
    useEffect(() => {
        if (startedAt === null) return;
        const remaining = Math.max(0, TRACKING_MAX_MS - (now() - startedAt));
        const timer = setTimeout(() => {
            setSession((current) => (current && current.startedAt === startedAt ? { ...current, expired: true } : current));
        }, remaining);
        return () => clearTimeout(timer);
    }, [startedAt, now]);

    const { refetch } = query;
    const startTracking = useCallback(() => {
        setSession({ startedAt: now(), expired: false });
        void refetch();
    }, [now, refetch]);

    return {
        history,
        isLoading: query.isLoading,
        isError: query.isError,
        error: query.error,
        tracking: startedAt !== null && active,
        paused: Boolean(session?.expired) && active,
        startTracking,
        refresh: refetch,
    };
}
