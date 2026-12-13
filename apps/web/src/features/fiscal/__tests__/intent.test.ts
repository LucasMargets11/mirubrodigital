import { beforeEach, describe, expect, it, vi } from 'vitest';

import { clearIntent, getOrCreateIntentKey, peekIntentKey } from '../intent';

describe('clave de idempotencia por intención', () => {
    beforeEach(() => {
        window.localStorage.clear();
    });

    it('es la misma en reintentos y doble clic de la misma intención', () => {
        const first = getOrCreateIntentKey('v1', 'a1');
        const second = getOrCreateIntentKey('v1', 'a1');
        expect(second).toBe(first);
        expect(first).toMatch(/^[A-Za-z0-9_-]{8,128}$/);
    });

    it('sobrevive a una recarga (queda en localStorage)', () => {
        const key = getOrCreateIntentKey('v1', 'a1');
        const raw = window.localStorage.getItem('mirubro.fiscal-dev.intent.v1');
        expect(raw).toContain(key);
        expect(peekIntentKey('v1', 'a1')).toBe(key);
    });

    it('una autorización nueva es otra intención, con otra clave', () => {
        const first = getOrCreateIntentKey('v1', 'a1');
        const other = getOrCreateIntentKey('v1', 'a2');
        expect(other).not.toBe(first);
        expect(peekIntentKey('v1', 'a1')).toBeNull();
    });

    it('cada comprobante tiene su propia intención', () => {
        expect(getOrCreateIntentKey('v1', 'a1')).not.toBe(getOrCreateIntentKey('v2', 'a1'));
    });

    it('clearIntent cierra la intención', () => {
        const first = getOrCreateIntentKey('v1', 'a1');
        clearIntent('v1');
        expect(getOrCreateIntentKey('v1', 'a1')).not.toBe(first);
    });

    it('no guarda nada que parezca una credencial', () => {
        getOrCreateIntentKey('v1', 'a1');
        const raw = window.localStorage.getItem('mirubro.fiscal-dev.intent.v1') ?? '';
        expect(raw).not.toMatch(/token|apikey|password|secret/i);
    });
});

describe('sin localStorage utilizable', () => {
    it('conserva la clave en memoria si la escritura falla', () => {
        window.localStorage.clear();
        const spy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
            throw new Error('QuotaExceededError');
        });
        try {
            const first = getOrCreateIntentKey('v9', 'a9');
            expect(getOrCreateIntentKey('v9', 'a9')).toBe(first);
        } finally {
            spy.mockRestore();
        }
    });
});
