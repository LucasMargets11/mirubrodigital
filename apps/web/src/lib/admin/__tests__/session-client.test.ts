import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';

import { getAdminSessionStatus, postAdminSessionRefresh, adminLogout } from '@/lib/admin/client';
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
