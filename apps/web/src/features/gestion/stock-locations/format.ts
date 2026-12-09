import { ApiError } from '@/lib/api/client';

import type { StockLocation } from './types';

/** "13.00" → "13", "2.50" → "2,5", "-1.00" → "-1" (es-AR, sin ceros de más). */
export function formatStockQty(value: string | number | null | undefined): string {
    const numeric = Number(value ?? 0);
    if (!Number.isFinite(numeric)) {
        return '0';
    }
    return numeric.toLocaleString('es-AR', { maximumFractionDigits: 2 });
}

/** Ubicaciones activas: la principal primero, después por nombre. */
export function activeLocations(locations: StockLocation[] | undefined): StockLocation[] {
    return (locations ?? [])
        .filter((location) => location.is_active)
        .sort((a, b) => Number(b.is_primary) - Number(a.is_primary) || a.name.localeCompare(b.name, 'es'));
}

export function locationLabel(location: Pick<StockLocation, 'name' | 'is_primary' | 'is_active'>): string {
    if (!location.is_active) {
        return `${location.name} (desactivada)`;
    }
    return location.is_primary ? `${location.name} (principal)` : location.name;
}

/**
 * Texto del rechazo del servidor, tal como lo manda: `{error: {message}}`,
 * `{detail}` o errores por campo (`{location_id: [...]}`, `{lines: [...]}`).
 */
export function stockApiErrorText(error: unknown, fallback: string): string {
    if (!(error instanceof ApiError)) {
        return fallback;
    }
    const payload = error.payload as Record<string, unknown> | undefined;
    if (payload && typeof payload === 'object') {
        const nested = payload.error as { message?: unknown } | string | undefined;
        if (typeof nested === 'string' && nested) return nested;
        if (nested && typeof nested === 'object' && typeof nested.message === 'string') return nested.message;
        if (typeof payload.detail === 'string' && payload.detail) return payload.detail;
        const messages: string[] = [];
        const collect = (value: unknown) => {
            if (typeof value === 'string') {
                messages.push(value);
            } else if (Array.isArray(value)) {
                value.forEach(collect);
            } else if (value && typeof value === 'object') {
                Object.values(value).forEach(collect);
            }
        };
        collect(payload);
        if (messages.length > 0) {
            return messages.join(' ');
        }
    }
    if (error.status === 403) {
        return 'Tu rol no tiene permiso para esta operación.';
    }
    return fallback;
}

/** Clave nueva para una operación de traslado (reintentos usan la misma). */
export function newIdempotencyKey(): string {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
        return `transfer-${crypto.randomUUID()}`;
    }
    return `transfer-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}
