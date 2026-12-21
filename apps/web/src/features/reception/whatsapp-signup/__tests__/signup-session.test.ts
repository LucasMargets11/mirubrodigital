import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { ParsedSignupMessage } from '../meta-events';
import { createSignupSession, type SessionDecision } from '../signup-session';

const CODE = 'AQD-fake-code-NOT-REAL-' + 'x'.repeat(30);
const finish: ParsedSignupMessage = { type: 'finish', event: 'FINISH', wabaId: '111', phoneNumberId: '222', metaBusinessId: '333' };

function setup() {
    const decisions: SessionDecision[] = [];
    const session = createSignupSession({ onDecision: (d) => decisions.push(d), sessionInfoGraceMs: 1000, closeGraceMs: 500 });
    return { session, decisions };
}

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

describe('sesión de una apertura de Meta', () => {
    const expected = { kind: 'complete', body: { code: CODE, event: 'FINISH', waba_id: '111', phone_number_id: '222', meta_business_id: '333' } };

    it('callback antes que el evento', () => {
        const { session, decisions } = setup();
        session.handleLoginResponse({ authResponse: { code: CODE } });
        expect(decisions).toEqual([]);
        session.handleMessage(finish);
        expect(decisions).toEqual([expected]);
    });

    it('evento antes que el callback', () => {
        const { session, decisions } = setup();
        session.handleMessage(finish);
        expect(decisions).toEqual([]);
        session.handleLoginResponse({ authResponse: { code: CODE } });
        expect(decisions).toEqual([expected]);
    });

    it('decide una sola vez: duplicados y tardíos se ignoran', () => {
        const { session, decisions } = setup();
        session.handleMessage(finish);
        session.handleMessage(finish);
        session.handleLoginResponse({ authResponse: { code: CODE } });
        session.handleLoginResponse({ authResponse: { code: CODE } });
        session.handleMessage({ type: 'cancel', currentStep: null });
        vi.advanceTimersByTime(5000);
        expect(decisions).toHaveLength(1);
        expect(session.decided).toBe(true);
    });

    it('dos FINISH distintos no se mezclan', () => {
        const { session, decisions } = setup();
        session.handleMessage(finish);
        session.handleMessage({ ...finish, wabaId: '999' } as ParsedSignupMessage);
        expect(decisions).toEqual([{ kind: 'incomplete', reason: 'conflicting_session_info' }]);
    });

    it('code sin evento de sesión: espera y luego queda incompleto', () => {
        const { session, decisions } = setup();
        session.handleLoginResponse({ authResponse: { code: CODE } });
        vi.advanceTimersByTime(999);
        expect(decisions).toEqual([]);
        vi.advanceTimersByTime(1);
        expect(decisions).toEqual([{ kind: 'incomplete', reason: 'no_session_info' }]);
    });

    it('ventana cerrada sin code ni evento (o bloqueada)', () => {
        const { session, decisions } = setup();
        session.handleLoginResponse({ status: 'unknown', authResponse: null });
        vi.advanceTimersByTime(500);
        expect(decisions).toEqual([{ kind: 'incomplete', reason: 'closed' }]);
    });

    it('CANCEL tardío dentro de la espera gana sobre "cerrada"', () => {
        const { session, decisions } = setup();
        session.handleLoginResponse({});
        session.handleMessage({ type: 'cancel', currentStep: 'WABA_SETUP' });
        vi.advanceTimersByTime(5000);
        expect(decisions).toEqual([{ kind: 'cancel', body: { event: 'CANCEL', current_step: 'WABA_SETUP' } }]);
    });

    it('ERROR de Meta', () => {
        const { session, decisions } = setup();
        session.handleMessage({ type: 'error', errorCode: '1', sessionId: 's' });
        expect(decisions).toEqual([{ kind: 'cancel', body: { event: 'ERROR', error_code: '1', meta_session_id: 's' } }]);
    });

    it('FINISH sin code no completa', () => {
        const { session, decisions } = setup();
        session.handleMessage(finish);
        session.handleLoginResponse({ authResponse: {} });
        expect(decisions).toEqual([{ kind: 'incomplete', reason: 'no_code' }]);
    });

    it('code mal formado cuenta como ausente', () => {
        const { session, decisions } = setup();
        session.handleMessage(finish);
        session.handleLoginResponse({ authResponse: { code: 'corto' } });
        expect(decisions).toEqual([{ kind: 'incomplete', reason: 'no_code' }]);
    });

    it('Coexistence sin número: no completa con datos faltantes', () => {
        const { session, decisions } = setup();
        session.handleMessage({ ...finish, event: 'FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING', phoneNumberId: null } as ParsedSignupMessage);
        session.handleLoginResponse({ authResponse: { code: CODE } });
        expect(decisions).toEqual([{ kind: 'incomplete', reason: 'missing_phone_number' }]);
    });

    it('dispose ignora todo lo que llegue después', () => {
        const { session, decisions } = setup();
        session.handleLoginResponse({ authResponse: { code: CODE } });
        session.dispose();
        session.handleMessage(finish);
        vi.advanceTimersByTime(5000);
        expect(decisions).toEqual([]);
    });
});
