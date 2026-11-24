import { apiGet, apiPatch, apiPost } from '@/lib/api/client';

import type {
    LocatedMovementPayload,
    LocatedStockMovement,
    StockByLocationParams,
    StockByLocationResponse,
    StockLocation,
    StockTransfer,
    StockTransferPayload,
} from './types';

const BASE = '/api/v1/inventory';

function buildQuery(params: Record<string, string | undefined>) {
    const searchParams = new URLSearchParams();
    Object.entries(params).forEach(([key, value]) => {
        if (value !== undefined && value !== '') {
            searchParams.append(key, value);
        }
    });
    const serialized = searchParams.toString();
    return serialized ? `?${serialized}` : '';
}

export function fetchStockByLocation(params: StockByLocationParams = {}) {
    const query = buildQuery({
        search: params.search,
        category: params.category === null ? 'null' : params.category,
        status: params.status,
        location_id: params.locationId,
        product_ids: params.productIds && params.productIds.length > 0 ? params.productIds.join(',') : undefined,
        ordering: params.ordering && params.ordering !== 'name' ? params.ordering : undefined,
        limit: params.limit !== undefined ? String(params.limit) : undefined,
        offset: params.offset ? String(params.offset) : undefined,
    });
    return apiGet<StockByLocationResponse>(`${BASE}/stock/by-location/${query}`);
}

export function fetchStockLocations(params: { isActive?: boolean } = {}) {
    const query = buildQuery({
        is_active: params.isActive === undefined ? undefined : String(params.isActive),
    });
    return apiGet<StockLocation[]>(`${BASE}/locations/${query}`);
}

export function createStockLocation(name: string) {
    return apiPost<StockLocation>(`${BASE}/locations/`, { name });
}

export function renameStockLocation(id: string, name: string) {
    return apiPatch<StockLocation>(`${BASE}/locations/${id}/`, { name });
}

export function deactivateStockLocation(id: string) {
    return apiPost<StockLocation>(`${BASE}/locations/${id}/deactivate/`);
}

export function reactivateStockLocation(id: string) {
    return apiPost<StockLocation>(`${BASE}/locations/${id}/reactivate/`);
}

export function fetchStockTransfers(params: { locationId?: string; limit?: number } = {}) {
    const query = buildQuery({
        location_id: params.locationId,
        limit: params.limit ? String(params.limit) : undefined,
    });
    return apiGet<StockTransfer[]>(`${BASE}/transfers/${query}`);
}

export function fetchStockTransfer(id: string) {
    return apiGet<StockTransfer>(`${BASE}/transfers/${id}/`);
}

export function createStockTransfer(payload: StockTransferPayload) {
    return apiPost<StockTransfer>(`${BASE}/transfers/`, payload);
}

export function fetchLocatedMovements(params: { productId?: string; locationId?: string; limit?: number } = {}) {
    const query = buildQuery({
        product_id: params.productId,
        location_id: params.locationId,
        limit: params.limit ? String(params.limit) : undefined,
    });
    return apiGet<LocatedStockMovement[]>(`${BASE}/movements/${query}`);
}

export function createLocatedMovement(payload: LocatedMovementPayload) {
    return apiPost<LocatedStockMovement>(`${BASE}/movements/`, payload);
}
