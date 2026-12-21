import { describe, expect, it } from 'vitest';

import { isTrustedMetaOrigin, parseSignupMessage } from '../meta-events';

const FB = 'https://www.facebook.com';

function msg(event: string, data: Record<string, unknown> = {}) {
    return JSON.stringify({ type: 'WA_EMBEDDED_SIGNUP', event, data });
}

describe('origen de los mensajes de Meta', () => {
    it.each([
        'https://www.facebook.com',
        'https://facebook.com',
        'https://web.facebook.com',
        'https://business.facebook.com',
    ])('acepta %s', (origin) => expect(isTrustedMetaOrigin(origin)).toBe(true));

    it.each([
        'http://www.facebook.com',
        'https://evilfacebook.com',
        'https://facebook.com.evil.test',
        'https://www.facebook.com:8443',
        'https://www.facebook.com/',
        'null',
        '',
        'https://mirubro.com',
        undefined,
    ])('rechaza %s', (origin) => expect(isTrustedMetaOrigin(origin)).toBe(false));
});

describe('estructura de WA_EMBEDDED_SIGNUP', () => {
    it('FINISH con ids numéricos', () => {
        expect(parseSignupMessage(FB, msg('FINISH', { waba_id: '102030', phone_number_id: '405060', business_id: '7' }))).toEqual({
            type: 'finish', event: 'FINISH', wabaId: '102030', phoneNumberId: '405060', metaBusinessId: '7',
        });
    });

    it('acepta el objeto ya parseado', () => {
        const parsed = parseSignupMessage(FB, { type: 'WA_EMBEDDED_SIGNUP', event: 'CANCEL', data: { current_step: 'PHONE_NUMBER_SETUP' } });
        expect(parsed).toEqual({ type: 'cancel', currentStep: 'PHONE_NUMBER_SETUP' });
    });

    it('Coexistence sin phone_number_id se conserva como faltante (no se inventa)', () => {
        expect(parseSignupMessage(FB, msg('FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING', { waba_id: '9' }))).toEqual({
            type: 'finish', event: 'FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING', wabaId: '9', phoneNumberId: null, metaBusinessId: null,
        });
    });

    it('ERROR toma error_code y session_id saneados', () => {
        expect(parseSignupMessage(FB, msg('ERROR', { error_code: 524126, session_id: 'abc', error_message: 'x' }))).toEqual({
            type: 'error', errorCode: '524126', sessionId: 'abc',
        });
    });

    it.each([
        ['otro origen', 'https://evil.test', msg('FINISH', { waba_id: '1', phone_number_id: '2' })],
        ['JSON inválido', FB, '{nope'],
        ['otro type', FB, JSON.stringify({ type: 'OTHER', event: 'FINISH', data: { waba_id: '1' } })],
        ['evento desconocido', FB, msg('FINISH_ONLY_WABA', { waba_id: '1' })],
        ['sin waba_id', FB, msg('FINISH', { phone_number_id: '2' })],
        ['waba_id no numérico', FB, msg('FINISH', { waba_id: '1a', phone_number_id: '2' })],
        ['phone_number_id mal formado', FB, msg('FINISH', { waba_id: '1', phone_number_id: 'x' })],
        ['array', FB, '[]'],
        ['número suelto', FB, 42],
        ['enorme', FB, 'x'.repeat(9000)],
    ])('ignora: %s', (_label, origin, data) => {
        expect(parseSignupMessage(origin, data)).toBeNull();
    });

    it('descarta textos no imprimibles o largos en CANCEL', () => {
        expect(parseSignupMessage(FB, msg('CANCEL', { current_step: 'a\nb' }))).toEqual({ type: 'cancel', currentStep: null });
        expect(parseSignupMessage(FB, msg('CANCEL', { current_step: 'x'.repeat(65) }))).toEqual({ type: 'cancel', currentStep: null });
    });
});
