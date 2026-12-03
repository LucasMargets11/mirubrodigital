import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';

import {
  adminChangePassword, getAdminSessionStatus, postAdminSessionRefresh, adminLogout,
} from '@/lib/admin/client';
import { LOGOUT_STORE_KEY, SESSION_STORE_KEY } from '@/lib/admin/session-coordination';

function jsonResponse(status: number, body: unknown) {
  return { ok: status >= 200 && status < 300, status, json: () => Promise.resolve(body) };
}

const TIMING = { access_expires_at: 2000, session_expires_at: 9000, server_time: 1000 };

describe('ADMIN-AUTH-01F — admin session client', () => {
  beforeEach(() => window.localStorage.clear());
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('refresh posts to the admin endpoint with credentials and returns only timings', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(200, { status: 'refreshed', ...TIMING }));
    vi.stubGlobal('fetch', fetchMock);
    await expect(postAdminSessionRefresh()).resolves.toEqual({ status: 'ok', timing: TIMING });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toMatch(/\/api\/v1\/platform-admin\/auth\/refresh\/$/);
    expect(init).toMatchObject({ method: 'POST', credentials: 'include' });
    expect(String(url)).not.toContain('/api/v1/auth/');
  });

  it('refresh 401 carries the backend code; 429/5xx and network are transient', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(401, { code: 'revoked' })));
    await expect(postAdminSessionRefresh()).resolves.toEqual({ status: 'unauthorized', code: 'revoked' });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(503, {})));
    await expect(postAdminSessionRefresh()).resolves.toEqual({ status: 'network' });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(429, {})));
    await expect(postAdminSessionRefresh()).resolves.toEqual({ status: 'network' });
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')));
    await expect(postAdminSessionRefresh()).resolves.toEqual({ status: 'network' });
  });

  it('status distinguishes 401 from 403', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(200, { auth: TIMING })));
    await expect(getAdminSessionStatus()).resolves.toEqual({ status: 'ok', timing: TIMING });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(401, {})));
    await expect(getAdminSessionStatus()).resolves.toEqual({ status: 'unauthorized' });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(403, {})));
    await expect(getAdminSessionStatus()).resolves.toEqual({ status: 'forbidden' });
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('offline')));
    await expect(getAdminSessionStatus()).resolves.toEqual({ status: 'network' });
  });

  it('logout signals other tabs, revokes via the admin endpoint and goes to login', async () => {
    window.localStorage.setItem(SESSION_STORE_KEY, JSON.stringify({ accessExpiresAt: 1 }));
    const assign = vi.fn();
    vi.stubGlobal('location', { ...window.location, assign });
    const fetchMock = vi.fn().mockImplementation(async () => {
      // La marca ya está puesta cuando sale el request.
      expect(window.localStorage.getItem(LOGOUT_STORE_KEY)).not.toBeNull();
      return jsonResponse(200, { status: 'logged_out' });
    });
    vi.stubGlobal('fetch', fetchMock);
    await adminLogout();
    expect(fetchMock.mock.calls[0][0]).toMatch(/\/api\/v1\/platform-admin\/auth\/logout\/$/);
    expect(window.localStorage.getItem(SESSION_STORE_KEY)).toBeNull();
    expect(assign).toHaveBeenCalledWith('/admin/login');
  });

  it('logout still navigates to login on network failure', async () => {
    const assign = vi.fn();
    vi.stubGlobal('location', { ...window.location, assign });
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('offline')));
    await expect(adminLogout()).rejects.toThrow('offline');
    expect(assign).toHaveBeenCalledWith('/admin/login');
  });

  it('never stores tokens in web storage', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(200, { status: 'refreshed', ...TIMING })));
    await postAdminSessionRefresh();
    const dump = JSON.stringify({ ...window.localStorage }) + JSON.stringify({ ...window.sessionStorage });
    expect(dump).not.toMatch(/eyJ|access_token|refresh_token/);
  });
});

const CHANGE_INPUT = {
  current_password: 'Actual-Clave-1',
  new_password: 'Nueva-Clave-2026',
  new_password_confirm: 'Nueva-Clave-2026',
  otp_code: '123456',
};

function withHeaders(response: ReturnType<typeof jsonResponse>, headers: Record<string, string> = {}) {
  return { ...response, headers: { get: (name: string) => headers[name] ?? null } };
}

describe('ADMIN-AUTH-01F.1 — admin change password client', () => {
  beforeEach(() => window.localStorage.clear());
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('posts to the admin endpoint and signals every tab to leave on success', async () => {
    window.localStorage.setItem(SESSION_STORE_KEY, JSON.stringify({ accessExpiresAt: 1 }));
    const fetchMock = vi.fn().mockResolvedValue(withHeaders(jsonResponse(200, { status: 'ok' })));
    vi.stubGlobal('fetch', fetchMock);
    await expect(adminChangePassword(CHANGE_INPUT)).resolves.toEqual({ status: 'ok' });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toMatch(/\/api\/v1\/platform-admin\/auth\/change-password\/$/);
    expect(init).toMatchObject({ method: 'POST', credentials: 'include' });
    expect(JSON.parse(init.body)).toEqual(CHANGE_INPUT);
    expect(window.localStorage.getItem(LOGOUT_STORE_KEY)).not.toBeNull();
    expect(window.localStorage.getItem(SESSION_STORE_KEY)).toBeNull();
    const dump = JSON.stringify({ ...window.localStorage }) + JSON.stringify({ ...window.sessionStorage });
    expect(dump).not.toContain('Clave');
  });

  it('a revoked session ends every tab; other failures keep the session', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(withHeaders(jsonResponse(401, { code: 'session_revoked' }))));
    await expect(adminChangePassword(CHANGE_INPUT)).resolves.toEqual({ status: 'session_ended' });
    expect(window.localStorage.getItem(LOGOUT_STORE_KEY)).not.toBeNull();

    window.localStorage.clear();
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(withHeaders(jsonResponse(400, { code: 'invalid_credentials' }))));
    await expect(adminChangePassword(CHANGE_INPUT)).resolves.toEqual({
      status: 'error', code: 'invalid_credentials', errors: undefined,
    });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(withHeaders(jsonResponse(400, {
      code: 'weak_password', errors: ['Muy común.', 3],
    }))));
    await expect(adminChangePassword(CHANGE_INPUT)).resolves.toEqual({
      status: 'error', code: 'weak_password', errors: ['Muy común.'],
    });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
      withHeaders(jsonResponse(429, { code: 'too_many_attempts' }), { 'Retry-After': '900' }),
    ));
    await expect(adminChangePassword(CHANGE_INPUT)).resolves.toEqual({
      status: 'error', code: 'too_many_attempts', retryAfter: 900,
    });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(withHeaders(jsonResponse(403, {}))));
    await expect(adminChangePassword(CHANGE_INPUT)).resolves.toEqual({ status: 'error', code: 'unauthorized' });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(withHeaders(jsonResponse(503, {}))));
    await expect(adminChangePassword(CHANGE_INPUT)).resolves.toEqual({ status: 'error', code: 'unavailable' });
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('offline')));
    await expect(adminChangePassword(CHANGE_INPUT)).resolves.toEqual({ status: 'error', code: 'network' });
    expect(window.localStorage.getItem(LOGOUT_STORE_KEY)).toBeNull();
  });
});
