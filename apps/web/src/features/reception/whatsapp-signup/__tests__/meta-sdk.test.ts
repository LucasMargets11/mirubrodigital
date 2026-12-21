import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
    FACEBOOK_SDK_SCRIPT_ID,
    FACEBOOK_SDK_SRC,
    FacebookSdkError,
    __resetFacebookSdkForTests,
    loadFacebookSdk,
    type FacebookSdk,
} from '../meta-sdk';

function fakeSdk(): FacebookSdk {
    return { init: vi.fn(), login: vi.fn() };
}

function script() {
    return document.getElementById(FACEBOOK_SDK_SCRIPT_ID) as HTMLScriptElement | null;
}

beforeEach(() => __resetFacebookSdkForTests());
afterEach(() => {
    vi.useRealTimers();
    __resetFacebookSdkForTests();
});

describe('carga del SDK de Meta', () => {
    it('inserta un solo script asíncrono y hace una sola FB.init', async () => {
        const first = loadFacebookSdk('2388667031614146', 'v21.0');
        const second = loadFacebookSdk('2388667031614146', 'v21.0');
        expect(document.querySelectorAll(`#${FACEBOOK_SDK_SCRIPT_ID}`)).toHaveLength(1);
        expect(script()?.src).toBe(FACEBOOK_SDK_SRC);
        expect(script()?.async).toBe(true);
        const sdk = fakeSdk();
        window.FB = sdk;
        window.fbAsyncInit?.();
        await expect(first).resolves.toBe(sdk);
        await expect(second).resolves.toBe(sdk);
        await loadFacebookSdk('2388667031614146', 'v21.0');
        expect(sdk.init).toHaveBeenCalledTimes(1);
        expect(sdk.init).toHaveBeenCalledWith({ appId: '2388667031614146', autoLogAppEvents: false, xfbml: false, version: 'v21.0' });
    });

    it('error de carga: quita el script y permite reintentar', async () => {
        const failed = loadFacebookSdk('1', 'v21.0');
        script()?.onerror?.(new Event('error'));
        await expect(failed).rejects.toEqual(new FacebookSdkError('load_failed'));
        expect(script()).toBeNull();
        const retry = loadFacebookSdk('1', 'v21.0');
        expect(script()).not.toBeNull();
        window.FB = fakeSdk();
        window.fbAsyncInit?.();
        await expect(retry).resolves.toBe(window.FB);
    });

    it('tiempo agotado', async () => {
        vi.useFakeTimers();
        const pending = loadFacebookSdk('1', 'v21.0');
        vi.advanceTimersByTime(15_000);
        await expect(pending).rejects.toEqual(new FacebookSdkError('timeout'));
    });

    it.each([
        [null, 'v21.0'],
        ['abc', 'v21.0'],
        ['1', null],
        ['1', '21.0'],
        ['1', 'v21.0; alert(1)'],
    ])('configuración inválida (%s, %s) no carga nada', async (appId, version) => {
        await expect(loadFacebookSdk(appId, version)).rejects.toEqual(new FacebookSdkError('invalid_config'));
        expect(script()).toBeNull();
    });

    it('otra app con el SDK ya iniciado es un error', async () => {
        window.FB = fakeSdk();
        await loadFacebookSdk('1', 'v21.0');
        await expect(loadFacebookSdk('2', 'v21.0')).rejects.toEqual(new FacebookSdkError('app_mismatch'));
    });
});

describe('referencia a la ventana de Meta', () => {
    it('captura la ventana que abre FB.login y restaura window.open', async () => {
        const { loginCapturingPopup, isFromPopup } = await import('../meta-sdk');
        const original = window.open;
        const fakePopup = document.createElement('iframe');
        document.body.appendChild(fakePopup);
        const popup = fakePopup.contentWindow as Window;
        const opener = vi.fn(() => popup);
        Object.defineProperty(window, 'open', { configurable: true, writable: true, value: opener });
        const sdk = { init: vi.fn(), login: vi.fn(() => window.open('https://www.facebook.com/dialog')) } as unknown as FacebookSdk;
        expect(loginCapturingPopup(sdk, vi.fn(), { config_id: '1', response_type: 'code', override_default_response_type: true, extras: {} })).toBe(popup);
        expect(window.open).toBe(opener);
        expect(isFromPopup(popup, popup)).toBe(true);
        expect(isFromPopup(window, popup)).toBe(false);
        expect(isFromPopup(null, popup)).toBe(false);
        Object.defineProperty(window, 'open', { configurable: true, writable: true, value: original });
        fakePopup.remove();
    });

    it('si el SDK no usa window.open, no hay referencia', async () => {
        const { loginCapturingPopup } = await import('../meta-sdk');
        const sdk = { init: vi.fn(), login: vi.fn() } as unknown as FacebookSdk;
        expect(loginCapturingPopup(sdk, vi.fn(), { config_id: '1', response_type: 'code', override_default_response_type: true, extras: {} })).toBeNull();
        expect(sdk.login).toHaveBeenCalledTimes(1);
    });
});
