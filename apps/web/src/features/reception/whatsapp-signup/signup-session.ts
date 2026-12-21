/**
 * PROD-14 (PR 2) — Coordinación de UNA apertura de la ventana de Meta.
 *
 * Reúne el `code` del callback de `FB.login` y la información de sesión del
 * mensaje `WA_EMBEDDED_SIGNUP`, que pueden llegar en cualquier orden, y decide
 * una sola vez qué hacer:
 *
 * - `complete`: hay `code` y `FINISH` con los datos que exige el backend.
 * - `cancel`: Meta informó `CANCEL` o `ERROR`.
 * - `incomplete`: la ventana se cerró o faltan datos; no se envía nada.
 *
 * Después de decidir (o de `dispose`) ignora todo: eventos duplicados, tardíos
 * o de otra apertura no pueden mezclarse. El `code` vive solo en esta clausura
 * y se descarta al decidir.
 */
import type { ParsedSignupMessage } from './meta-events';
import type { CancelBody, CompleteBody } from './types';

export type IncompleteReason =
    /** Callback sin `code` ni evento de Meta: se cerró la ventana o el navegador la bloqueó. */
    | 'closed'
    /** Meta informó el final pero no entregó la autorización. */
    | 'no_code'
    /** Hubo autorización pero no llegó la información de sesión. */
    | 'no_session_info'
    /** El evento de Meta no trae el número (posible en Coexistence). */
    | 'missing_phone_number'
    /** Dos eventos de final con datos distintos. */
    | 'conflicting_session_info';

export type SessionDecision =
    | { kind: 'complete'; body: Omit<CompleteBody, 'attempt_token'> }
    | { kind: 'cancel'; body: Omit<CancelBody, 'attempt_token'> }
    | { kind: 'incomplete'; reason: IncompleteReason };

export type SignupSession = {
    handleMessage: (message: ParsedSignupMessage) => void;
    handleLoginResponse: (response: unknown) => void;
    dispose: () => void;
    readonly decided: boolean;
};

type Options = {
    onDecision: (decision: SessionDecision) => void;
    /** Espera del evento de sesión después del `code`. */
    sessionInfoGraceMs?: number;
    /** Espera de un `CANCEL`/`ERROR` tardío después de un callback sin `code`. */
    closeGraceMs?: number;
};

const CODE_RE = /^[\x21-\x7e]{20,2048}$/;

function codeOf(response: unknown): string | null {
    if (!response || typeof response !== 'object') return null;
    const auth = (response as { authResponse?: unknown }).authResponse;
    if (!auth || typeof auth !== 'object') return null;
    const code = (auth as { code?: unknown }).code;
    return typeof code === 'string' && CODE_RE.test(code) ? code : null;
}

export function createSignupSession({ onDecision, sessionInfoGraceMs = 10_000, closeGraceMs = 2_000 }: Options): SignupSession {
    let decided = false;
    let code: string | null = null;
    let loginSeen = false;
    let finish: Extract<ParsedSignupMessage, { type: 'finish' }> | null = null;
    let timer: ReturnType<typeof setTimeout> | null = null;

    const clearTimer = () => {
        if (timer !== null) clearTimeout(timer);
        timer = null;
    };
    const decide = (decision: SessionDecision) => {
        if (decided) return;
        decided = true;
        clearTimer();
        code = null;
        finish = null;
        onDecision(decision);
    };
    const wait = (ms: number, reason: IncompleteReason) => {
        clearTimer();
        timer = setTimeout(() => decide({ kind: 'incomplete', reason }), ms);
    };
    const tryComplete = () => {
        if (decided || !loginSeen) return;
        if (!finish) {
            if (code) wait(sessionInfoGraceMs, 'no_session_info');
            else wait(closeGraceMs, 'closed');
            return;
        }
        if (!code) {
            decide({ kind: 'incomplete', reason: 'no_code' });
            return;
        }
        if (!finish.phoneNumberId) {
            decide({ kind: 'incomplete', reason: 'missing_phone_number' });
            return;
        }
        const body: Omit<CompleteBody, 'attempt_token'> = {
            code,
            event: finish.event,
            waba_id: finish.wabaId,
            phone_number_id: finish.phoneNumberId,
        };
        if (finish.metaBusinessId) body.meta_business_id = finish.metaBusinessId;
        decide({ kind: 'complete', body });
    };

    return {
        get decided() {
            return decided;
        },
        handleMessage(message) {
            if (decided) return;
            if (message.type === 'cancel') {
                decide({ kind: 'cancel', body: { event: 'CANCEL', ...(message.currentStep ? { current_step: message.currentStep } : {}) } });
                return;
            }
            if (message.type === 'error') {
                decide({
                    kind: 'cancel',
                    body: {
                        event: 'ERROR',
                        ...(message.errorCode ? { error_code: message.errorCode } : {}),
                        ...(message.sessionId ? { meta_session_id: message.sessionId } : {}),
                    },
                });
                return;
            }
            if (finish) {
                const same = finish.event === message.event && finish.wabaId === message.wabaId
                    && finish.phoneNumberId === message.phoneNumberId;
                if (!same) decide({ kind: 'incomplete', reason: 'conflicting_session_info' });
                return; // duplicado idéntico: se ignora
            }
            finish = message;
            tryComplete();
        },
        handleLoginResponse(response) {
            if (decided || loginSeen) return;
            loginSeen = true;
            code = codeOf(response);
            tryComplete();
        },
        dispose() {
            decided = true;
            clearTimer();
            code = null;
            finish = null;
        },
    };
}
