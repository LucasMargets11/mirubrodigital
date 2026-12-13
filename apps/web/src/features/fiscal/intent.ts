// Clave de idempotencia por INTENCIÓN de emitir.
//
// Una intención es «emitir este comprobante con esta autorización». La clave se
// genera una sola vez por intención y se guarda en localStorage, así se
// conserva ante doble clic, timeout, reintento o recarga de la página. Una
// autorización nueva (otro borrador u otro pedido) es otra intención y lleva
// otra clave. La clave no es un secreto: solo identifica la solicitud.

const PREFIX = 'mirubro.fiscal-dev.intent.';

type StoredIntent = { authorizationId: string; key: string; createdAt: string };

function storage(): Storage | null {
    try {
        return typeof window !== 'undefined' ? window.localStorage : null;
    } catch {
        return null;
    }
}

// Respaldo en memoria si localStorage no está disponible (modo privado).
const memory = new Map<string, StoredIntent>();
// Si alguna escritura falló (cuota, bloqueo), la fuente fiable es la memoria.
let storeFailed = false;

function newKey(): string {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
        return `dev-${crypto.randomUUID()}`;
    }
    const random = Array.from({ length: 4 }, () => Math.random().toString(36).slice(2, 10)).join('');
    return `dev-${random}`.slice(0, 64);
}

function read(voucherId: string): StoredIntent | null {
    const id = PREFIX + voucherId;
    const store = storage();
    if (store) {
        try {
            const raw = store.getItem(id);
            if (raw) {
                const parsed = JSON.parse(raw) as StoredIntent;
                if (parsed && typeof parsed.key === 'string' && typeof parsed.authorizationId === 'string') {
                    return parsed;
                }
            }
        } catch {
            // valor corrupto o almacenamiento bloqueado: se usa el respaldo
            return memory.get(id) ?? null;
        }
        return storeFailed ? memory.get(id) ?? null : null;
    }
    return memory.get(id) ?? null;
}

function write(voucherId: string, intent: StoredIntent) {
    const id = PREFIX + voucherId;
    memory.set(id, intent);
    const store = storage();
    if (store) {
        try {
            store.setItem(id, JSON.stringify(intent));
        } catch {
            // sin espacio o bloqueado: queda el respaldo en memoria
            storeFailed = true;
        }
    }
}

/** Devuelve la clave de la intención (voucher, autorización); la crea si no existe. */
export function getOrCreateIntentKey(voucherId: string, authorizationId: string): string {
    const current = read(voucherId);
    if (current && current.authorizationId === authorizationId) {
        return current.key;
    }
    const intent = { authorizationId, key: newKey(), createdAt: new Date().toISOString() };
    write(voucherId, intent);
    return intent.key;
}

/** La clave guardada para esa intención, sin crear una. */
export function peekIntentKey(voucherId: string, authorizationId: string): string | null {
    const current = read(voucherId);
    return current && current.authorizationId === authorizationId ? current.key : null;
}

export function clearIntent(voucherId: string) {
    const id = PREFIX + voucherId;
    memory.delete(id);
    try {
        storage()?.removeItem(id);
    } catch {
        // nada
    }
}
