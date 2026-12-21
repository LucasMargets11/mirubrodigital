"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';

import { attemptFromError, embeddedSignupApi, errorBodyOf } from './api';
import { parseSignupMessage } from './meta-events';
import { isFromPopup, loadFacebookSdk, loginCapturingPopup, type FacebookSdk } from './meta-sdk';
import { createSignupSession, type IncompleteReason, type SessionDecision, type SignupSession } from './signup-session';
import {
    PROCESSING_STATUSES,
    RESUMABLE_STATUSES,
    type EmbeddedSignupAttempt,
    type EmbeddedSignupMetaConfig,
    type EmbeddedSignupReadiness,
} from './types';

/**
 * PROD-14 (PR 2) — Orquestación de Embedded Signup en el panel.
 *
 * start (servidor) → FB.login (ventana de Meta) → code + WA_EMBEDDED_SIGNUP
 * → complete (servidor) → estado confirmado por el servidor.
 *
 * - El intento nace en el servidor ANTES de abrir la ventana.
 * - El token de intento y el `code` viven solo en memoria (refs/clausuras),
 *   nunca en estado de React, storage, URL ni consola, y se descartan al
 *   usarlos, al cerrar o al desmontar.
 * - Una operación a la vez: los clics repetidos se ignoran.
 * - Todo resultado asíncrono se descarta si cambió la "generación" (otra
 *   apertura, otro negocio, desmontaje): no se mezclan intentos ni ventanas.
 * - Solo `completed` del servidor es éxito; `FINISH` de Meta no prueba nada.
 *
 * Correlación de los mensajes `WA_EMBEDDED_SIGNUP` con una apertura. El
 * mensaje no trae nada que lo ate a una ventana o a un intento (Embedded
 * Signup no acepta `state`), así que la generación local NO prueba de qué
 * ventana vino. Se combinan dos reglas:
 *  1. Nunca hay dos ventanas de Meta a la vez: no se abre otra (ni con el
 *     mismo intento ni con uno nuevo) hasta que la anterior terminó (llegó su
 *     callback, se vio cerrada o pasaron 15 minutos). Así un evento de una
 *     ventana anterior no puede llegar mientras otra está abierta, salvo el
 *     instante en vuelo que cubre la espera de la sesión.
 *  2. Si el SDK abre la ventana con `window.open` dentro de `FB.login`, se
 *     guarda la referencia y solo se aceptan mensajes cuyo `event.source` sea
 *     esa ventana (o un frame suyo). Es un supuesto sobre el SDK, pendiente de
 *     validar; si no se cumple queda solo la regla 1.
 * El callback de `FB.login` sí queda atado a su apertura por clausura, así
 * que un `code` de una ventana nunca se usa en otra. El backend, además,
 * verifica en Meta que el token del `code` cubra la WABA y el número
 * declarados: una mezcla igual fallaría ahí.
 */

export type SdkState = 'idle' | 'loading' | 'ready' | 'error';

export type FlowPhase =
    | { kind: 'idle' }
    | { kind: 'starting' }
    | { kind: 'awaiting_meta' }
    | { kind: 'verifying' }
    | { kind: 'processing'; attemptId: string; stalled?: boolean }
    | { kind: 'completed'; attempt: EmbeddedSignupAttempt }
    | { kind: 'action_required'; attempt: EmbeddedSignupAttempt; retryable: boolean }
    | { kind: 'failed'; code: string; attempt?: EmbeddedSignupAttempt }
    | { kind: 'canceled'; byMeta: boolean }
    | { kind: 'expired' }
    /** La ventana se cerró o faltaron datos; el intento sigue abierto y puede reabrirse. */
    | { kind: 'incomplete'; reason: IncompleteReason; canReopen: boolean }
    | { kind: 'request_error'; code: string; blockers?: string[]; canReopen: boolean };

type OpenAttempt = { id: string; token: string; expiresAt: number; meta: EmbeddedSignupMetaConfig };

const POLL_INTERVAL_MS = 3_000;
const POLL_MAX = 20;
const WINDOW_MAX_MS = 15 * 60_000;

function loginOptions(meta: EmbeddedSignupMetaConfig) {
    return {
        config_id: meta.config_id as string,
        response_type: 'code' as const,
        override_default_response_type: true as const,
        extras: { setup: {}, ...meta.extras },
    };
}

function metaUsable(meta: EmbeddedSignupMetaConfig | null | undefined): meta is EmbeddedSignupMetaConfig {
    return Boolean(meta && meta.app_id && meta.config_id && meta.graph_version);
}

export function useWhatsAppSignup(businessId: number) {
    const api = useMemo(() => embeddedSignupApi(businessId), [businessId]);
    const queryClient = useQueryClient();
    const readiness = useQuery<EmbeddedSignupReadiness>({
        queryKey: api.key,
        queryFn: api.readiness,
        retry: false,
        refetchOnWindowFocus: true,
        // Un alta procesándose del lado del servidor se vuelve a consultar sola.
        refetchInterval: (query) => {
            const status = query.state.data?.active_attempt?.status;
            if (status && PROCESSING_STATUSES.includes(status)) return 5_000;
            // PR 3: la limpieza remota de una desconexión la hace el servidor
            // (reintentos propios): se consulta sola mientras sigue abierta.
            const disconnection = query.state.data?.disconnection?.status;
            if (disconnection === 'in_progress') return 5_000;
            if (disconnection === 'action_required') return 60_000;
            return false;
        },
    });

    const [phase, setPhase] = useState<FlowPhase>({ kind: 'idle' });
    const [sdkState, setSdkState] = useState<SdkState>('idle');

    const alive = useRef(true);
    const generation = useRef(0);
    const busy = useRef(false);
    const attemptRef = useRef<OpenAttempt | null>(null);
    const sessionRef = useRef<SignupSession | null>(null);
    const listenerRef = useRef<((event: MessageEvent) => void) | null>(null);
    const timers = useRef(new Set<ReturnType<typeof setTimeout>>());
    const sdkRef = useRef<FacebookSdk | null>(null);
    /** Ventana de Meta abierta (de cualquier apertura) hasta que termina. */
    const windowRef = useRef<{ popup: Window | null; release: () => void } | null>(null);
    const [previousWindowOpen, setPreviousWindowOpen] = useState(false);

    const later = (fn: () => void, ms: number) => {
        const id = setTimeout(() => {
            timers.current.delete(id);
            fn();
        }, ms);
        timers.current.add(id);
    };

    /** Cierra la apertura actual: listener, sesión y temporizadores. */
    const closeWindowSession = useCallback(() => {
        sessionRef.current?.dispose();
        sessionRef.current = null;
        if (listenerRef.current) window.removeEventListener('message', listenerRef.current);
        listenerRef.current = null;
    }, []);

    const forgetAttempt = useCallback(() => {
        attemptRef.current = null;
    }, []);

    const resetAll = useCallback(() => {
        generation.current += 1;
        closeWindowSession();
        forgetAttempt();
        timers.current.forEach(clearTimeout);
        timers.current.clear();
        busy.current = false;
    }, [closeWindowSession, forgetAttempt]);

    useEffect(() => {
        alive.current = true;
        return () => {
            alive.current = false;
            resetAll();
            // Al salir o cambiar de negocio se cierra la ventana de Meta que se abrió desde acá.
            const open = windowRef.current;
            open?.release();
            try {
                open?.popup?.close();
            } catch {
                /* ventana ajena o ya cerrada */
            }
        };
    }, [resetAll]);

    const refresh = useCallback(() => queryClient.invalidateQueries({ queryKey: api.key }), [api.key, queryClient]);

    // SDK: se carga solo con la funcionalidad disponible y el comercio habilitado.
    const meta = readiness.data?.meta ?? null;
    const canConnect = readiness.data?.can_connect === true && metaUsable(meta);
    const appId = meta?.app_id ?? null;
    const graphVersion = meta?.graph_version ?? null;
    useEffect(() => {
        if (!canConnect || sdkState !== 'idle') return;
        setSdkState('loading');
        loadFacebookSdk(appId, graphVersion).then(
            (sdk) => {
                sdkRef.current = sdk;
                if (alive.current) setSdkState('ready');
            },
            () => {
                if (alive.current) setSdkState('error');
            },
        );
    }, [canConnect, sdkState, appId, graphVersion]);

    const retrySdk = useCallback(() => setSdkState('idle'), []);

    // ── Resultado del servidor ─────────────────────────────────────────────

    const applyAttempt = useCallback(
        (attempt: EmbeddedSignupAttempt, gen: number) => {
            if (!alive.current || gen !== generation.current) return;
            if (attempt.status === 'completed') {
                forgetAttempt();
                setPhase({ kind: 'completed', attempt });
            } else if (PROCESSING_STATUSES.includes(attempt.status)) {
                setPhase({ kind: 'processing', attemptId: attempt.attempt_id });
                poll(attempt.attempt_id, gen, 0);
                return;
            } else if (RESUMABLE_STATUSES.includes(attempt.status)) {
                forgetAttempt();
                setPhase({ kind: 'action_required', attempt, retryable: attempt.error?.retryable === true });
            } else if (attempt.status === 'expired') {
                forgetAttempt();
                setPhase(attempt.error?.code === 'resume_window_expired'
                    ? { kind: 'failed', code: 'resume_window_expired', attempt }
                    : { kind: 'expired' });
            } else if (attempt.status === 'canceled') {
                forgetAttempt();
                setPhase({ kind: 'canceled', byMeta: attempt.error?.code === 'signup_error' });
            } else if (attempt.status === 'failed') {
                forgetAttempt();
                setPhase({ kind: 'failed', code: attempt.error?.code ?? 'unknown', attempt });
            } else {
                // `started`: el servidor no recibió nada; se deja reabrir si sigue vigente.
                const open = attemptRef.current;
                setPhase({ kind: 'incomplete', reason: 'closed', canReopen: Boolean(open && open.expiresAt > Date.now()) });
            }
            busy.current = false;
            void refresh();
        },
        // poll se declara abajo y es estable por refs.
        // eslint-disable-next-line react-hooks/exhaustive-deps
        [forgetAttempt, refresh],
    );

    const poll = useCallback(
        (attemptId: string, gen: number, count: number) => {
            if (count >= POLL_MAX) {
                if (alive.current && gen === generation.current) {
                    busy.current = false;
                    setPhase({ kind: 'processing', attemptId, stalled: true });
                }
                return;
            }
            later(async () => {
                if (!alive.current || gen !== generation.current) return;
                try {
                    const attempt = await api.status(attemptId);
                    if (PROCESSING_STATUSES.includes(attempt.status)) poll(attemptId, gen, count + 1);
                    else applyAttempt(attempt, gen);
                } catch {
                    poll(attemptId, gen, count + 1);
                }
            }, POLL_INTERVAL_MS);
        },
        [api, applyAttempt],
    );

    const applyRequestError = useCallback(
        async (error: unknown, gen: number, attemptId?: string) => {
            if (!alive.current || gen !== generation.current) return;
            const asAttempt = attemptFromError(error);
            if (asAttempt) {
                applyAttempt(asAttempt, gen);
                return;
            }
            const body = errorBodyOf(error);
            const code = body?.code ?? 'network_error';
            // Ya se procesó (reenvío, doble pestaña): se consulta el estado real.
            if (attemptId && (code === 'attempt_already_used' || code === 'code_already_used' || code === 'signup_in_progress' || !body)) {
                try {
                    applyAttempt(await api.status(attemptId), gen);
                    return;
                } catch {
                    /* sigue abajo */
                }
            }
            if (!alive.current || gen !== generation.current) return;
            busy.current = false;
            if (code === 'attempt_expired') {
                forgetAttempt();
                setPhase({ kind: 'expired' });
                return;
            }
            const open = attemptRef.current;
            const canReopen = code === 'embedded_signup_not_ready' && Boolean(open && open.expiresAt > Date.now());
            if (!canReopen) forgetAttempt();
            setPhase({ kind: 'request_error', code, blockers: body?.blockers, canReopen });
            void refresh();
        },
        [api, applyAttempt, forgetAttempt, refresh],
    );

    // ── Ventana de Meta ────────────────────────────────────────────────────

    const handleDecision = useCallback(
        async (decision: SessionDecision, gen: number) => {
            closeWindowSession();
            const open = attemptRef.current;
            if (!alive.current || gen !== generation.current || !open) return;
            if (decision.kind === 'incomplete') {
                busy.current = false;
                setPhase({ kind: 'incomplete', reason: decision.reason, canReopen: open.expiresAt > Date.now() });
                return;
            }
            if (decision.kind === 'cancel') {
                const token = open.token;
                forgetAttempt();
                try {
                    await api.cancel(open.id, { ...decision.body, attempt_token: token });
                } catch {
                    /* el intento vence solo en 15 minutos */
                }
                if (!alive.current || gen !== generation.current) return;
                busy.current = false;
                setPhase({ kind: 'canceled', byMeta: decision.body.event === 'ERROR' });
                return;
            }
            if (open.expiresAt <= Date.now()) {
                forgetAttempt();
                busy.current = false;
                setPhase({ kind: 'expired' });
                return;
            }
            setPhase({ kind: 'verifying' });
            const body = { ...decision.body, attempt_token: open.token };
            try {
                const attempt = await api.complete(open.id, body);
                applyAttempt(attempt, gen);
            } catch (error) {
                await applyRequestError(error, gen, open.id);
            }
        },
        [api, applyAttempt, applyRequestError, closeWindowSession, forgetAttempt],
    );

    /** Registra la ventana abierta; se libera con su callback, al verla cerrada o a los 15 minutos. */
    const trackWindow = useCallback(() => {
        const state: { popup: Window | null; release: () => void } = { popup: null, release: () => undefined };
        const poll = setInterval(() => {
            if (state.popup && state.popup.closed) state.release();
        }, 1_000);
        const cap = setTimeout(() => state.release(), WINDOW_MAX_MS);
        state.release = () => {
            clearInterval(poll);
            clearTimeout(cap);
            if (windowRef.current !== state) return;
            windowRef.current = null;
            if (alive.current) setPreviousWindowOpen(false);
        };
        windowRef.current = state;
        setPreviousWindowOpen(true);
        return state;
    }, []);

    const openMeta = useCallback(
        (gen: number) => {
            const open = attemptRef.current;
            const sdk = sdkRef.current;
            if (!open || !sdk) return;
            if (windowRef.current) {
                // Regla 1: otra ventana de Meta sigue abierta.
                busy.current = false;
                return;
            }
            closeWindowSession();
            const session = createSignupSession({ onDecision: (decision) => void handleDecision(decision, gen) });
            sessionRef.current = session;
            const tracked = trackWindow();
            const listener = (event: MessageEvent) => {
                if (sessionRef.current !== session) return;
                // Regla 2: con la ventana identificada, solo sus mensajes.
                if (tracked.popup && !isFromPopup(event.source, tracked.popup)) return;
                const parsed = parseSignupMessage(event.origin, event.data);
                if (parsed) session.handleMessage(parsed);
            };
            listenerRef.current = listener;
            window.addEventListener('message', listener);
            setPhase({ kind: 'awaiting_meta' });
            // Vencimiento del intento mientras la ventana sigue abierta.
            later(() => {
                if (sessionRef.current !== session || gen !== generation.current) return;
                closeWindowSession();
                forgetAttempt();
                busy.current = false;
                setPhase({ kind: 'expired' });
            }, Math.max(0, open.expiresAt - Date.now()));
            try {
                tracked.popup = loginCapturingPopup(sdk, (response) => {
                    // El callback de cualquier apertura libera la ventana; solo el de ésta cuenta.
                    tracked.release();
                    if (sessionRef.current === session) session.handleLoginResponse(response);
                }, loginOptions(open.meta));
            } catch {
                tracked.release();
                closeWindowSession();
                busy.current = false;
                setPhase({ kind: 'incomplete', reason: 'closed', canReopen: true });
            }
        },
        [closeWindowSession, forgetAttempt, handleDecision, trackWindow],
    );

    /** Inicia el intento en el servidor y abre la ventana de Meta. */
    const connect = useCallback(async () => {
        if (busy.current || windowRef.current || !canConnect || sdkState !== 'ready' || !sdkRef.current) return;
        busy.current = true;
        resetAll();
        busy.current = true;
        const gen = generation.current;
        setPhase({ kind: 'starting' });
        try {
            const started = await api.start();
            if (!alive.current || gen !== generation.current) return;
            const startedMeta = metaUsable(started.meta) ? started.meta : meta;
            const expiresAt = started.expires_at ? Date.parse(started.expires_at) : NaN;
            if (!metaUsable(startedMeta) || !started.attempt_token || Number.isNaN(expiresAt)) {
                busy.current = false;
                setPhase({ kind: 'request_error', code: 'invalid_start', canReopen: false });
                return;
            }
            attemptRef.current = { id: started.attempt_id, token: started.attempt_token, expiresAt, meta: startedMeta };
            openMeta(gen);
        } catch (error) {
            await applyRequestError(error, gen);
        }
    }, [api, applyRequestError, canConnect, meta, openMeta, resetAll, sdkState]);

    /** Reabre la ventana con el MISMO intento (no se pidió ningún code todavía o no se usó). */
    const reopen = useCallback(() => {
        const open = attemptRef.current;
        if (windowRef.current) return;
        if (busy.current && phase.kind !== 'incomplete' && phase.kind !== 'request_error') return;
        if (!open || open.expiresAt <= Date.now()) {
            forgetAttempt();
            setPhase({ kind: 'expired' });
            return;
        }
        busy.current = true;
        openMeta(generation.current);
    }, [forgetAttempt, openMeta, phase.kind]);

    /** Cancela un intento abierto que no llegó a completarse. */
    const cancelOpen = useCallback(async () => {
        const open = attemptRef.current;
        const gen = ++generation.current;
        try {
            // Si se identificó la ventana, se cierra (su callback la libera).
            windowRef.current?.popup?.close();
        } catch {
            /* ya cerrada */
        }
        closeWindowSession();
        forgetAttempt();
        busy.current = false;
        if (open) {
            try {
                await api.cancel(open.id, { attempt_token: open.token, event: 'CANCEL' });
            } catch {
                /* vence solo */
            }
        }
        if (alive.current && gen === generation.current) setPhase({ kind: 'canceled', byMeta: false });
    }, [api, closeWindowSession, forgetAttempt]);

    /** Retoma un alta parcial desde el último paso confirmado por el servidor. */
    const resume = useCallback(
        async (attemptId: string) => {
            if (busy.current) return;
            resetAll();
            busy.current = true;
            const gen = generation.current;
            setPhase({ kind: 'verifying' });
            try {
                applyAttempt(await api.resume(attemptId), gen);
            } catch (error) {
                await applyRequestError(error, gen, attemptId);
            }
        },
        [api, applyAttempt, applyRequestError, resetAll],
    );

    const checkStatus = useCallback(
        async (attemptId: string) => {
            if (busy.current) return;
            busy.current = true;
            const gen = generation.current;
            try {
                applyAttempt(await api.status(attemptId), gen);
            } catch (error) {
                await applyRequestError(error, gen, attemptId);
            }
        },
        [api, applyAttempt, applyRequestError],
    );

    const dismiss = useCallback(() => {
        resetAll();
        setPhase({ kind: 'idle' });
        void refresh();
    }, [refresh, resetAll]);

    return { readiness, phase, sdkState, canConnect, previousWindowOpen, connect, reopen, cancelOpen, resume, checkStatus, dismiss, retrySdk };
}
