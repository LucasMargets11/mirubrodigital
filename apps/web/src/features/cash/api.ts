import { apiGet, apiPatch, apiPost } from '@/lib/api/client';

import type {
  CashMovement,
  CashMovementFilters,
  CashMovementPayload,
  CashPayment,
  CashPaymentFilters,
  CashPaymentPayload,
  CashRegister,
  CashSession,
  CashSessionResponse,
  CloseCashSessionPayload,
  CloseCashSessionResponse,
  CollectPendingSalesResponse,
  OpenCashSessionPayload,
} from './types';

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

export function getRegisters() {
  return apiGet<CashRegister[]>('/api/v1/cash/registers/');
}

// Administración de cajas físicas (A13, `manage_settings`). Una caja es el
// puesto de cobro: no es una ubicación de stock ni cambia de dónde sale la
// mercadería.
export function createRegister(name: string) {
  return apiPost<CashRegister>('/api/v1/cash/registers/', { name });
}

export function renameRegister(id: string, name: string) {
  return apiPatch<CashRegister>(`/api/v1/cash/registers/${id}/`, { name });
}

export function deactivateRegister(id: string) {
  return apiPost<CashRegister>(`/api/v1/cash/registers/${id}/deactivate/`);
}

export function reactivateRegister(id: string) {
  return apiPost<CashRegister>(`/api/v1/cash/registers/${id}/reactivate/`);
}

export function getCurrentSession(params: { registerId?: string | null } = {}) {
  const query = buildQuery({ register_id: params.registerId ?? undefined });
  return apiGet<CashSessionResponse>(`/api/v1/cash/sessions/active/${query}`);
}

export function getCashSummary(params: { sessionId?: string } = {}) {
  const query = buildQuery({ session_id: params.sessionId });
  return apiGet<CashSessionResponse>(`/api/v1/cash/summary/${query}`);
}

export function openSession(payload: OpenCashSessionPayload) {
  return apiPost<CashSession>('/api/v1/cash/sessions/', payload);
}

export function closeSession(sessionId: string, payload: CloseCashSessionPayload) {
  return apiPost<CloseCashSessionResponse>(`/api/v1/cash/sessions/${sessionId}/close/`, payload);
}

export function createPayment(payload: CashPaymentPayload) {
  return apiPost<CashPayment>('/api/v1/cash/payments/', payload);
}

export function listPayments(filters: CashPaymentFilters = {}) {
  const query = buildQuery({
    session_id: filters.sessionId,
    sale_id: filters.saleId,
    date_from: filters.dateFrom,
    date_to: filters.dateTo,
  });
  return apiGet<CashPayment[]>(`/api/v1/cash/payments/${query}`);
}

export function createMovement(payload: CashMovementPayload) {
  return apiPost<CashMovement>('/api/v1/cash/movements/', payload);
}

export function listMovements(filters: CashMovementFilters = {}) {
  const query = buildQuery({
    session_id: filters.sessionId,
    movement_type: filters.movementType,
  });
  return apiGet<CashMovement[]>(`/api/v1/cash/movements/${query}`);
}

export function collectPendingSales(sessionId: string) {
  return apiPost<CollectPendingSalesResponse>(`/api/v1/cash/sessions/${sessionId}/collect-pending/`, {});
}
