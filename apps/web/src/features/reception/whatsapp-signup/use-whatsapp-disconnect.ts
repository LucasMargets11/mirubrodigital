"use client";

import { useQueryClient } from '@tanstack/react-query';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { embeddedSignupApi, errorBodyOf } from './api';

/**
 * PROD-14 (PR 3) — Desconexión voluntaria de un número. El backend es la
 * fuente de verdad: el resultado se muestra desde `readiness.disconnection`
 * (que se refresca solo); acá solo vive la confirmación, el pedido en curso
 * y el error del pedido. Un pedido a la vez; repetirlo es idempotente.
 */
export type DisconnectState =
    | { kind: 'idle' }
    | { kind: 'confirming'; channelId: string }
    | { kind: 'disconnecting'; channelId: string }
    | { kind: 'error'; channelId: string; code: string };

export function useWhatsAppDisconnect(businessId: number) {
    const api = useMemo(() => embeddedSignupApi(businessId), [businessId]);
    const queryClient = useQueryClient();
    const [state, setState] = useState<DisconnectState>({ kind: 'idle' });
    const busy = useRef(false);
    const alive = useRef(true);

    useEffect(() => {
        alive.current = true;
        return () => {
            alive.current = false;
        };
    }, []);

    const refresh = useCallback(() => queryClient.invalidateQueries({ queryKey: api.key }), [api.key, queryClient]);

    const ask = useCallback((channelId: string) => {
        if (!busy.current) setState({ kind: 'confirming', channelId });
    }, []);

    const dismiss = useCallback(() => {
        if (!busy.current) setState({ kind: 'idle' });
    }, []);

    const run = useCallback(
        async (channelId: string) => {
            if (busy.current) return;
            busy.current = true;
            setState({ kind: 'disconnecting', channelId });
            try {
                await api.disconnect(channelId);
                await refresh();
                if (alive.current) setState({ kind: 'idle' });
            } catch (error) {
                const body = errorBodyOf(error);
                const code = body?.code ?? 'unknown';
                // Lo que ya cambió del lado del servidor se refleja igual.
                await refresh();
                if (alive.current) setState({ kind: 'error', channelId, code });
            } finally {
                busy.current = false;
            }
        },
        [api, refresh],
    );

    return { state, ask, dismiss, confirm: run, retry: run };
}
