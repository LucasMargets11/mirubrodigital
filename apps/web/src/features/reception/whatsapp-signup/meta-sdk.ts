/**
 * PROD-14 (PR 2) — Carga del SDK de JavaScript de Meta, solo cuando el panel
 * de conexión de WhatsApp lo necesita.
 *
 * - Una sola carga y una sola `FB.init` por página, aunque el componente se
 *   monte varias veces (StrictMode, navegación): la promesa es del módulo.
 * - App ID y versión de Graph llegan del backend (valores públicos); nada se
 *   fija en el frontend. Pedir otra app con el SDK ya iniciado es un error.
 * - Si falla la carga (bloqueador, red, tiempo agotado) se quita el script y
 *   se puede reintentar.
 */

export const FACEBOOK_SDK_SRC = 'https://connect.facebook.net/es_LA/sdk.js';
export const FACEBOOK_SDK_SCRIPT_ID = 'facebook-jssdk';
const LOAD_TIMEOUT_MS = 15_000;

export type FacebookLoginResponse = {
    status?: string;
    authResponse?: { code?: unknown } | null;
};

export type FacebookLoginOptions = {
    config_id: string;
    response_type: 'code';
    override_default_response_type: true;
    extras: Record<string, unknown>;
};

export type FacebookSdk = {
    init: (params: { appId: string; autoLogAppEvents: boolean; xfbml: boolean; version: string }) => void;
    login: (callback: (response: FacebookLoginResponse) => void, options: FacebookLoginOptions) => void;
};

declare global {
    interface Window {
        FB?: FacebookSdk;
        fbAsyncInit?: () => void;
    }
}

export class FacebookSdkError extends Error {
    constructor(public reason: 'invalid_config' | 'load_failed' | 'timeout' | 'app_mismatch') {
        super(reason);
    }
}

const APP_ID_RE = /^[0-9]{1,32}$/;
const GRAPH_VERSION_RE = /^v[0-9]{1,3}\.[0-9]{1,2}$/;

let loading: Promise<FacebookSdk> | null = null;
let initializedAppId: string | null = null;

export function isValidSdkConfig(appId: unknown, version: unknown): appId is string {
    return typeof appId === 'string' && APP_ID_RE.test(appId) && typeof version === 'string' && GRAPH_VERSION_RE.test(version);
}

function initOnce(sdk: FacebookSdk, appId: string, version: string): FacebookSdk {
    if (initializedAppId === null) {
        // xfbml desactivado: el panel no usa plugins sociales.
        sdk.init({ appId, autoLogAppEvents: false, xfbml: false, version });
        initializedAppId = appId;
    } else if (initializedAppId !== appId) {
        throw new FacebookSdkError('app_mismatch');
    }
    return sdk;
}

export function loadFacebookSdk(appId: string | null, version: string | null): Promise<FacebookSdk> {
    if (!isValidSdkConfig(appId, version)) return Promise.reject(new FacebookSdkError('invalid_config'));
    const graphVersion = version as string;
    if (loading) return loading.then((sdk) => initOnce(sdk, appId, graphVersion));
    if (typeof window === 'undefined') return Promise.reject(new FacebookSdkError('load_failed'));

    loading = new Promise<FacebookSdk>((resolve, reject) => {
        if (window.FB) {
            resolve(window.FB);
            return;
        }
        let settled = false;
        const fail = (reason: 'load_failed' | 'timeout') => {
            if (settled) return;
            settled = true;
            window.clearTimeout(timer);
            document.getElementById(FACEBOOK_SDK_SCRIPT_ID)?.remove();
            loading = null;
            reject(new FacebookSdkError(reason));
        };
        const timer = window.setTimeout(() => fail('timeout'), LOAD_TIMEOUT_MS);
        window.fbAsyncInit = () => {
            if (settled) return;
            if (!window.FB) {
                fail('load_failed');
                return;
            }
            settled = true;
            window.clearTimeout(timer);
            resolve(window.FB);
        };
        if (!document.getElementById(FACEBOOK_SDK_SCRIPT_ID)) {
            const script = document.createElement('script');
            script.id = FACEBOOK_SDK_SCRIPT_ID;
            script.src = FACEBOOK_SDK_SRC;
            script.async = true;
            script.defer = true;
            script.crossOrigin = 'anonymous';
            script.onerror = () => fail('load_failed');
            document.body.appendChild(script);
        }
    });
    return loading.then((sdk) => initOnce(sdk, appId, graphVersion));
}

/**
 * Llama a `FB.login` y, si el SDK abre la ventana con `window.open` dentro de
 * esa misma llamada, devuelve la referencia a esa ventana (o `null`).
 *
 * El SDK no expone la ventana. Que la abra de forma síncrona con
 * `window.open` es un SUPUESTO sobre su implementación, pendiente de validar
 * contra Meta: si no ocurre, se devuelve `null` y la correlación cae en la
 * regla de una sola ventana a la vez (ver `use-whatsapp-signup.ts`).
 */
export function loginCapturingPopup(
    sdk: FacebookSdk,
    callback: (response: FacebookLoginResponse) => void,
    options: FacebookLoginOptions,
): Window | null {
    const original = window.open;
    const descriptor = Object.getOwnPropertyDescriptor(window, 'open');
    let popup: Window | null = null;
    const capture = function capture(...args: Parameters<typeof window.open>) {
        const opened = original.apply(window, args);
        if (popup === null && opened) popup = opened;
        return opened;
    } as typeof window.open;
    try {
        Object.defineProperty(window, 'open', { configurable: true, writable: true, value: capture });
    } catch {
        // No se puede interceptar: se abre igual, sin referencia a la ventana.
        sdk.login(callback, options);
        return null;
    }
    try {
        sdk.login(callback, options);
    } finally {
        if (descriptor) Object.defineProperty(window, 'open', descriptor);
        else delete (window as { open?: unknown }).open;
    }
    return popup;
}

/**
 * ¿El mensaje viene de esa ventana (o de un frame dentro de ella)? `top` es
 * accesible entre orígenes en un WindowProxy. No es una prueba criptográfica:
 * solo descarta mensajes de OTRAS ventanas del navegador.
 */
export function isFromPopup(source: MessageEventSource | null, popup: Window): boolean {
    if (!source) return false;
    if (source === popup) return true;
    try {
        return (source as Window).top === popup;
    } catch {
        return false;
    }
}

/** Solo pruebas. */
export function __resetFacebookSdkForTests() {
    loading = null;
    initializedAppId = null;
    if (typeof window !== 'undefined') {
        delete window.FB;
        delete window.fbAsyncInit;
        document.getElementById(FACEBOOK_SDK_SCRIPT_ID)?.remove();
    }
}
