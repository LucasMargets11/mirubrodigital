'use client';

import { getClientApiBaseUrl } from '../api-url';
import {
  LOGOUT_LOCK_TIMEOUT_MS,
  markAdminLoggedOut,
  withAdminSessionLock,
} from './session-coordination';
import type {
  AdminSessionTiming,
  AdminClientProvisioningOptions,
  AdminClientProvisioningInput,
  AdminClientProvisioningResult,
  AdminClientProvisioningError,
  AdminClientServiceAdditionInput,
  AdminClientServiceAdditionResult,
} from './types';

const API_URL = getClientApiBaseUrl();

export type AdminLoginResult =
  | { status: 'ok'; mfa_required: false; mfa_enrolled: boolean }
  | { status: 'mfa_required'; mfa_required: true; mfa_token: string }
  | { status: 'error'; message: string; retry_after?: number };

export type AdminMFAResult =
  | { status: 'ok'; recovery_codes_remaining?: number }
  | { status: 'error'; message: string; retry_after?: number };

export type AdminMFAEnrollResult =
  | { status: 'ok'; secret: string; provisioning_uri: string; recovery_codes: string[] }
  | { status: 'error'; message: string };

async function request(path: string, body?: Record<string, unknown>, init?: RequestInit): Promise<Response> {
  return fetch(`${API_URL}${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    credentials: 'include',
    body: body ? JSON.stringify(body) : undefined,
    ...init,
  });
}

export async function adminLogin(email: string, password: string): Promise<AdminLoginResult> {
  try {
    const response = await request('/api/v1/platform-admin/auth/login/', { email, password });

    if (response.status === 429) {
      const retryAfter = response.headers.get('Retry-After');
      return {
        status: 'error',
        message: 'Demasiados intentos. Esperá un momento antes de reintentar.',
        retry_after: retryAfter ? parseInt(retryAfter, 10) : undefined,
      };
    }

    const data = await response.json().catch(() => ({}));

    if (!response.ok) {
      return {
        status: 'error',
        message: data?.detail ?? 'Credenciales inválidas o acceso temporalmente restringido.',
      };
    }

    if (data.mfa_required) {
      return {
        status: 'mfa_required',
        mfa_required: true,
        mfa_token: data.mfa_token,
      };
    }

    return {
      status: 'ok',
      mfa_required: false,
      mfa_enrolled: data.mfa_enrolled ?? false,
    };
  } catch {
    return { status: 'error', message: 'Error de red al iniciar sesión.' };
  }
}

export async function adminMFAVerify(mfaToken: string, otpCode: string): Promise<AdminMFAResult> {
  try {
    const response = await request('/api/v1/platform-admin/auth/mfa-verify/', {
      mfa_token: mfaToken,
      otp_code: otpCode,
    });

    if (response.status === 429) {
      const retryAfter = response.headers.get('Retry-After');
      return {
        status: 'error',
        message: 'Demasiados intentos de verificación.',
        retry_after: retryAfter ? parseInt(retryAfter, 10) : undefined,
      };
    }

    const data = await response.json().catch(() => ({}));

    if (!response.ok) {
      return { status: 'error', message: data?.detail ?? 'Código incorrecto.' };
    }

    return { status: 'ok' };
  } catch {
    return { status: 'error', message: 'Error de red.' };
  }
}

export async function adminMFARecovery(mfaToken: string, recoveryCode: string): Promise<AdminMFAResult> {
  try {
    const response = await request('/api/v1/platform-admin/auth/mfa-recovery/', {
      mfa_token: mfaToken,
      recovery_code: recoveryCode,
    });

    const data = await response.json().catch(() => ({}));

    if (!response.ok) {
      return { status: 'error', message: data?.detail ?? 'Código de recuperación inválido.' };
    }

    return { status: 'ok', recovery_codes_remaining: data.recovery_codes_remaining };
  } catch {
    return { status: 'error', message: 'Error de red.' };
  }
}

export async function adminMFAEnroll(): Promise<AdminMFAEnrollResult> {
  try {
    const response = await request('/api/v1/platform-admin/auth/mfa-enroll/');
    const data = await response.json().catch(() => ({}));

    if (!response.ok) {
      return { status: 'error', message: data?.detail ?? 'Error al iniciar enrollment MFA.' };
    }

    return {
      status: 'ok',
      secret: data.secret,
      provisioning_uri: data.provisioning_uri,
      recovery_codes: data.recovery_codes,
    };
  } catch {
    return { status: 'error', message: 'Error de red.' };
  }
}

export async function adminMFAConfirm(otpCode: string): Promise<AdminMFAResult> {
  try {
    const response = await request('/api/v1/platform-admin/auth/mfa-confirm/', {
      otp_code: otpCode,
    });

    const data = await response.json().catch(() => ({}));

    if (!response.ok) {
      return { status: 'error', message: data?.detail ?? 'Código OTP incorrecto.' };
    }

    return { status: 'ok' };
  } catch {
    return { status: 'error', message: 'Error de red.' };
  }
}

/**
 * ADMIN-AUTH-01D/01F — cierra la sesión de admin. Avisa primero a las demás
 * pestañas (dejan de renovar y van al login) y espera el lock de renovación
 * de este navegador, así el logout nunca se superpone con un refresh en curso
 * (el backend igual revoca la sesión entera si ocurre).
 */
export async function adminLogout(): Promise<void> {
  try {
    markAdminLoggedOut();
    await withAdminSessionLock(
      () => request('/api/v1/platform-admin/auth/logout/'),
      { timeoutMs: LOGOUT_LOCK_TIMEOUT_MS },
    );
  } finally {
    window.location.assign('/admin/login');
  }
}

// ── ADMIN-AUTH-01F.1: cambio de contraseña propia ──────────────────────────

export type AdminChangePasswordInput = {
  current_password: string;
  new_password: string;
  new_password_confirm: string;
  otp_code: string;
};

export type AdminChangePasswordResult =
  /** Contraseña cambiada: el backend revocó todas las sesiones y limpió cookies. */
  | { status: 'ok' }
  /** La sesión ya no es válida (p. ej. otro cambio concurrente): ir al login. */
  | { status: 'session_ended' }
  | { status: 'error'; code: string; errors?: string[]; retryAfter?: number };

/**
 * POST /api/v1/platform-admin/auth/change-password/ — con el lock de sesión
 * de este navegador (nunca en paralelo con una renovación). En éxito o sesión
 * terminada avisa a las demás pestañas (`markAdminLoggedOut`): todas vuelven
 * al login. Los valores nunca se guardan ni se registran.
 */
export async function adminChangePassword(input: AdminChangePasswordInput): Promise<AdminChangePasswordResult> {
  try {
    const response = await withAdminSessionLock(
      () => request('/api/v1/platform-admin/auth/change-password/', input),
      { timeoutMs: LOGOUT_LOCK_TIMEOUT_MS },
    );
    const data = await response.json().catch(() => ({}));
    const code = typeof data?.code === 'string' ? data.code : '';
    if (response.ok) {
      markAdminLoggedOut();
      return { status: 'ok' };
    }
    if (response.status === 401 && code === 'session_revoked') {
      markAdminLoggedOut();
      return { status: 'session_ended' };
    }
    if (response.status === 429) {
      const retryAfter = parseInt(response.headers?.get?.('Retry-After') ?? '', 10);
      return {
        status: 'error',
        code: 'too_many_attempts',
        retryAfter: Number.isFinite(retryAfter) ? retryAfter : undefined,
      };
    }
    if (response.status === 401 || response.status === 403) return { status: 'error', code: 'unauthorized' };
    if (response.status >= 500) return { status: 'error', code: 'unavailable' };
    const errors = Array.isArray(data?.errors)
      ? data.errors.filter((e: unknown): e is string => typeof e === 'string')
      : undefined;
    return { status: 'error', code: code || 'unknown', errors };
  } catch {
    return { status: 'error', code: 'network' };
  }
}

// ── ADMIN-AUTH-01F: renovación de la sesión de admin ────────────────────────

const SESSION_REQUEST_TIMEOUT_MS = 15_000;

export type AdminRefreshOutcome =
  | { status: 'ok'; timing: AdminSessionTiming }
  | { status: 'unauthorized'; code: string }
  | { status: 'network' };

export type AdminSessionCheckOutcome =
  | { status: 'ok'; timing: AdminSessionTiming | null }
  | { status: 'unauthorized' }
  | { status: 'forbidden' }
  | { status: 'network' };

function parseTiming(data: unknown): AdminSessionTiming | null {
  const t = data as Partial<AdminSessionTiming> | null | undefined;
  if (
    t && typeof t.access_expires_at === 'number' && typeof t.session_expires_at === 'number'
    && typeof t.server_time === 'number'
  ) {
    return {
      access_expires_at: t.access_expires_at,
      session_expires_at: t.session_expires_at,
      server_time: t.server_time,
    };
  }
  return null;
}

async function withTimeout(run: (signal: AbortSignal) => Promise<Response>): Promise<Response> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), SESSION_REQUEST_TIMEOUT_MS);
  try {
    return await run(controller.signal);
  } finally {
    clearTimeout(timer);
  }
}

/**
 * POST /api/v1/platform-admin/auth/refresh/ — rota las cookies HttpOnly.
 * 401 = la sesión no se puede renovar (con `code`); red, timeout, 429 o 5xx
 * = fallo transitorio (`network`), nunca un cierre de sesión.
 */
export async function postAdminSessionRefresh(): Promise<AdminRefreshOutcome> {
  try {
    const response = await withTimeout((signal) =>
      request('/api/v1/platform-admin/auth/refresh/', undefined, { signal }),
    );
    const data = await response.json().catch(() => ({}));
    if (response.ok) {
      const timing = parseTiming(data);
      return timing ? { status: 'ok', timing } : { status: 'network' };
    }
    if (response.status === 401) {
      return { status: 'unauthorized', code: typeof data?.code === 'string' ? data.code : 'unknown' };
    }
    return { status: 'network' };
  } catch {
    return { status: 'network' };
  }
}

/**
 * GET /api/v1/platform-admin/me/ — estado de la sesión con las cookies
 * actuales. 401 (sin sesión) y 403 (sin identidad de admin) son distintos.
 */
export async function getAdminSessionStatus(): Promise<AdminSessionCheckOutcome> {
  try {
    const response = await withTimeout((signal) =>
      fetch(`${API_URL}/api/v1/platform-admin/me/`, {
        method: 'GET', credentials: 'include', cache: 'no-store', signal,
      }),
    );
    if (response.status === 401) return { status: 'unauthorized' };
    if (response.status === 403) return { status: 'forbidden' };
    if (!response.ok) return { status: 'network' };
    const data = await response.json().catch(() => ({}));
    return { status: 'ok', timing: parseTiming(data?.auth) };
  } catch {
    return { status: 'network' };
  }
}

// ── ADMIN-CLIENTES 03C: Client provisioning (client-safe, browser fetch) ──

export type AdminClientProvisioningOptionsResult =
  | { status: 'ok'; data: AdminClientProvisioningOptions }
  | { status: 'session_expired' }
  | { status: 'error'; message: string };

/**
 * GET /api/v1/platform-admin/clients/provisioning-options/
 * Used by the "Nuevo cliente" form to load services/plans, with retry.
 */
export async function getAdminClientProvisioningOptions(): Promise<AdminClientProvisioningOptionsResult> {
  try {
    const response = await fetch(`${API_URL}/api/v1/platform-admin/clients/provisioning-options/`, {
      method: 'GET',
      credentials: 'include',
      cache: 'no-store',
    });

    if (response.status === 401) {
      return { status: 'session_expired' };
    }

    if (!response.ok) {
      return { status: 'error', message: 'No pudimos cargar los servicios y planes disponibles.' };
    }

    const data = (await response.json()) as AdminClientProvisioningOptions;
    return { status: 'ok', data };
  } catch {
    return { status: 'error', message: 'Error de red al cargar las opciones de alta.' };
  }
}

type ProvisioningResponse<T> =
  | { status: 'ok'; data: T }
  | { status: 'session_expired' }
  | { status: 'forbidden' }
  | {
      status: 'domain_error';
      httpStatus: number;
      error: AdminClientProvisioningError;
    }
  | {
      status: 'field_errors';
      httpStatus: number;
      fieldErrors: Record<string, string>;
    }
  | { status: 'server_error'; httpStatus: number };

export type AdminClientProvisioningResponse = ProvisioningResponse<AdminClientProvisioningResult>;
export type AdminClientServiceAdditionResponse = ProvisioningResponse<AdminClientServiceAdditionResult>;

/**
 * POST /api/v1/platform-admin/clients/ — sends exactly the ten allowed
 * provisioning fields. Distinguishes DRF structural 400s (field -> [msgs])
 * from the domain error envelope ({code, detail, field}) so the caller can
 * map either shape onto the right form control.
 */
export async function provisionAdminClient(
  input: AdminClientProvisioningInput,
): Promise<AdminClientProvisioningResponse> {
  const payload: AdminClientProvisioningInput = {
    business_name: input.business_name,
    business_slug: input.business_slug,
    service_type: input.service_type,
    country: input.country,
    currency: input.currency,
    owner_email: input.owner_email,
    plan_code: input.plan_code,
    complimentary_start: input.complimentary_start,
    complimentary_end: input.complimentary_end,
    grant_reason: input.grant_reason,
    // Only tier-priced plans (Turnos IA, Recepcionista) carry it; omitted otherwise.
    ...(input.usage_tier ? { usage_tier: input.usage_tier } : {}),
    // Only Recepcionista Custom carries it (PROD-02F3); omitted otherwise.
    ...(input.custom_included_sessions !== undefined
      ? { custom_included_sessions: input.custom_included_sessions }
      : {}),
    // Only an explicit reuse confirmation carries them (PROD-02F4); both or none.
    ...(input.attach_existing_owner && input.owner_confirmation_token
      ? { attach_existing_owner: true, owner_confirmation_token: input.owner_confirmation_token }
      : {}),
  };

  // Includes the 04E access-delivery fields. In particular, login_url is
  // consumed verbatim by the confirmation UI and is never rebuilt here.
  return postProvisioning<AdminClientProvisioningResult>('/api/v1/platform-admin/clients/', payload);
}

/**
 * Shared by client provisioning and PROD-02F5 add-service: same envelopes
 * (201, 401, 403, domain `{code, detail, field}`, DRF `{field: [msgs]}`).
 * A network failure is `server_error` with `httpStatus: 0`.
 */
async function postProvisioning<T>(path: string, payload: unknown): Promise<ProvisioningResponse<T>> {
  let response: Response;
  try {
    response = await fetch(`${API_URL}${path}`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
  } catch {
    return { status: 'server_error', httpStatus: 0 };
  }

  if (response.status === 201) {
    const data = (await response.json()) as T;
    return { status: 'ok', data };
  }

  if (response.status === 401) {
    return { status: 'session_expired' };
  }

  if (response.status === 403) {
    return { status: 'forbidden' };
  }

  const data = await response.json().catch(() => ({}));

  // Domain envelope: {code, detail, field}.
  if (data && typeof data === 'object' && 'code' in data && 'detail' in data) {
    return {
      status: 'domain_error',
      httpStatus: response.status,
      error: data as AdminClientProvisioningError,
    };
  }

  // DRF structural validation errors: { field: [msg, ...] }.
  if (data && typeof data === 'object') {
    const fieldErrors: Record<string, string> = {};
    for (const [key, value] of Object.entries(data as Record<string, unknown>)) {
      fieldErrors[key] = Array.isArray(value) ? value.join(' ') : String(value);
    }
    if (Object.keys(fieldErrors).length > 0) {
      return { status: 'field_errors', httpStatus: response.status, fieldErrors };
    }
  }

  return { status: 'server_error', httpStatus: response.status };
}

/**
 * PROD-09E — POST /api/v1/platform-admin/clients/{business_id}/services/
 * (PROD-02F5, superadmin). Sends exactly the add-service fields: the client's
 * identity, owner and commercial data are never sent (the serializer rejects
 * them). Same tier rules as the alta.
 */
export async function addServiceToAdminClient(
  businessId: number,
  input: AdminClientServiceAdditionInput,
): Promise<AdminClientServiceAdditionResponse> {
  const payload: AdminClientServiceAdditionInput = {
    service_type: input.service_type,
    plan_code: input.plan_code,
    complimentary_start: input.complimentary_start,
    complimentary_end: input.complimentary_end,
    grant_reason: input.grant_reason,
    ...(input.usage_tier ? { usage_tier: input.usage_tier } : {}),
    ...(input.custom_included_sessions !== undefined
      ? { custom_included_sessions: input.custom_included_sessions }
      : {}),
  };
  return postProvisioning<AdminClientServiceAdditionResult>(
    `/api/v1/platform-admin/clients/${businessId}/services/`,
    payload,
  );
}
