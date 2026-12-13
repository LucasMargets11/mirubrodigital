import { ApiError, apiGet, apiPost } from '@/lib/api/client';

import type {
    AuthorizationSummary,
    DevConfirmations,
    EmissionRequestSummary,
    FiscalErrorBody,
    PrepareResponse,
    ReconciliationSummary,
    ReviewPackage,
    VoucherHistory,
    VoucherListItem,
} from './types';

const API_BASE = '/api/v1/fiscal';

/** Tiempo máximo que la pantalla espera la respuesta de la solicitud de
 *  emisión. Si se agota, la solicitud pudo haber llegado: se reintenta con la
 *  MISMA Idempotency-Key, nunca con una nueva. */
export const EMISSION_REQUEST_TIMEOUT_MS = 15_000;

export class RequestTimeoutError extends Error {
    constructor() {
        super('Sin respuesta del servidor');
        this.name = 'RequestTimeoutError';
    }
}

function withTimeout<T>(promise: Promise<T>, ms: number): Promise<T> {
    return new Promise<T>((resolve, reject) => {
        const timer = setTimeout(() => reject(new RequestTimeoutError()), ms);
        promise.then(
            (value) => {
                clearTimeout(timer);
                resolve(value);
            },
            (error) => {
                clearTimeout(timer);
                reject(error);
            },
        );
    });
}

export function fetchSaleVouchers(saleId: string) {
    return apiGet<VoucherListItem[]>(`${API_BASE}/sales/${saleId}/vouchers/`);
}

export function fetchVoucherHistory(voucherId: string) {
    return apiGet<VoucherHistory>(`${API_BASE}/vouchers/${voucherId}/`);
}

export function fetchVoucherReview(voucherId: string) {
    return apiGet<ReviewPackage>(`${API_BASE}/vouchers/${voucherId}/review/`);
}

export function prepareInvoice(saleId: string, paymentCondition: number) {
    return apiPost<PrepareResponse>(`${API_BASE}/sales/${saleId}/prepare-invoice/`, {
        payment_condition: paymentCondition,
    });
}

export function authorizeDevEmission(voucherId: string, requestSha256: string, confirmations: DevConfirmations) {
    return apiPost<AuthorizationSummary>(`${API_BASE}/vouchers/${voucherId}/dev-authorization/`, {
        request_sha256: requestSha256,
        ...confirmations,
    });
}

export function requestDevEmission(
    voucherId: string,
    authorizationId: string,
    idempotencyKey: string,
    timeoutMs: number = EMISSION_REQUEST_TIMEOUT_MS,
) {
    return withTimeout(
        apiPost<EmissionRequestSummary>(
            `${API_BASE}/vouchers/${voucherId}/dev-emission-requests/`,
            { authorization_id: authorizationId },
            { headers: { 'Idempotency-Key': idempotencyKey } },
        ),
        timeoutMs,
    );
}

export function requestReconcile(voucherId: string) {
    return apiPost<ReconciliationSummary>(`${API_BASE}/vouchers/${voucherId}/reconcile/`);
}

/** Cuerpo de error de una ruta fiscal, si lo hay. */
export function fiscalErrorBody(error: unknown): FiscalErrorBody | null {
    if (error instanceof ApiError && error.payload && typeof error.payload === 'object') {
        return error.payload as FiscalErrorBody;
    }
    return null;
}

export function fiscalErrorCodes(error: unknown): string[] {
    const body = fiscalErrorBody(error);
    if (!body) return [];
    const codes = [...(body.codes ?? [])];
    if (body.code && !codes.includes(body.code)) codes.unshift(body.code);
    return codes;
}

export function errorStatus(error: unknown): number | null {
    return error instanceof ApiError ? error.status : null;
}
