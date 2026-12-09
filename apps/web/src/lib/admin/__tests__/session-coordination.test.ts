import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

import {
  LOGOUT_STORE_KEY,
  MAX_NETWORK_RETRIES,
  REFRESH_LEAD_SECONDS,
  SESSION_STORE_KEY,
  createAdminSessionCoordinator,
  markAdminLoggedOut,
  startAdminSessionKeeper,
  toClock,
  withAdminSessionLock,
  type CheckOutcome,
  type CoordinatorEnv,
  type RefreshOutcome,
} from '@/lib/admin/session-coordination';

const T0 = 1_800_000_000; // segundos
const now = () => Date.now() / 1000;

function memoryStorage() {
  const map = new Map<string, string>();
  return {
    getItem: (k: string) => map.get(k) ?? null,
    setItem: (k: string, v: string) => void map.set(k, v),
    removeItem: (k: string) => void map.delete(k),
    map,
  };
}

/** Lock compartido entre "pestañas" del mismo test (serializa como Web Locks). */
function sharedLock() {
  let chain: Promise<unknown> = Promise.resolve();
  return <T,>(fn: () => Promise<T>): Promise<T> => {
    const run = chain.then(fn, fn);
    chain = run.catch(() => undefined);
    return run;
  };
}

function timing(accessIn: number, sessionIn = 3 * 3600, serverSkew = 0) {
  const server = now() + serverSkew;
  return {
    access_expires_at: Math.round(server + accessIn),
    session_expires_at: Math.round(server + sessionIn),
    server_time: Math.round(server),
  };
}

function env(overrides: Partial<CoordinatorEnv> = {}): CoordinatorEnv & {
  refresh: ReturnType<typeof vi.fn>; check: ReturnType<typeof vi.fn>;
} {
  return {
    now,
    storage: memoryStorage(),
    withLock: sharedLock(),
    refresh: vi.fn(async (): Promise<RefreshOutcome> => ({ status: 'ok', timing: timing(900) })),
    check: vi.fn(async (): Promise<CheckOutcome> => ({ status: 'ok', timing: timing(900) })),
    ...overrides,
  } as never;
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(T0 * 1000);
});
afterEach(() => {
  vi.useRealTimers();
});

describe('coordinator — expiración y renovación', () => {
  it('does not refresh while the access is far from expiring', async () => {
    const e = env();
    const c = createAdminSessionCoordinator(toClock(timing(600), now()), e);
    await expect(c.ensureFresh()).resolves.toMatchObject({ status: 'fresh' });
    expect(e.refresh).not.toHaveBeenCalled();
  });

  it('refreshes within the 2-minute lead and publishes only expiries', async () => {
    const e = env();
    const c = createAdminSessionCoordinator(toClock(timing(REFRESH_LEAD_SECONDS - 1), now()), e);
    const result = await c.ensureFresh();
    expect(result.status).toBe('refreshed');
    expect(e.refresh).toHaveBeenCalledTimes(1);
    expect(c.clock()!.accessExpiresAt).toBeCloseTo(T0 + 900, 0);
    const shared = JSON.parse((e.storage as ReturnType<typeof memoryStorage>).map.get(SESSION_STORE_KEY)!);
    expect(Object.keys(shared).sort()).toEqual(['accessExpiresAt', 'sessionExpiresAt', 'updatedAt']);
  });

  it('refreshes an already expired access (navigation / suspended tab)', async () => {
    const e = env();
    const c = createAdminSessionCoordinator(toClock(timing(-300), now()), e);
    await expect(c.ensureFresh()).resolves.toMatchObject({ status: 'refreshed' });
  });

  it('corrects browser clock skew with server_time', () => {
    const clock = toClock(timing(600, 3600, 3600), now()); // servidor 1 h adelantado
    expect(clock.accessExpiresAt).toBeCloseTo(T0 + 600, 0);
    expect(clock.sessionExpiresAt).toBeCloseTo(T0 + 3600, 0);
  });

  it('deduplicates concurrent calls in the same tab', async () => {
    const e = env();
    const c = createAdminSessionCoordinator(toClock(timing(10), now()), e);
    const [a, b] = await Promise.all([c.ensureFresh(), c.ensureFresh()]);
    expect(a).toBe(b);
    expect(e.refresh).toHaveBeenCalledTimes(1);
  });
});

describe('coordinator — límite absoluto', () => {
  it('ends the session at the absolute limit without calling refresh', async () => {
    const e = env();
    const c = createAdminSessionCoordinator(toClock(timing(-5, -1), now()), e);
    await expect(c.ensureFresh({ force: true })).resolves.toEqual({ status: 'ended', reason: 'session_expired' });
    expect(e.refresh).not.toHaveBeenCalled();
  });

  it('does not refresh in the final window (access already capped at session end)', async () => {
    const e = env();
    const c = createAdminSessionCoordinator(toClock(timing(60, 60), now()), e);
    await expect(c.ensureFresh()).resolves.toMatchObject({ status: 'fresh' });
    expect(e.refresh).not.toHaveBeenCalled();
  });

  it('maps backend session_expired to the absolute-limit end', async () => {
    const e = env({ refresh: vi.fn(async () => ({ status: 'unauthorized', code: 'session_expired' }) as RefreshOutcome) });
    const c = createAdminSessionCoordinator(toClock(timing(10), now()), e);
    await expect(c.ensureFresh()).resolves.toEqual({ status: 'ended', reason: 'session_expired' });
  });
});

describe('coordinator — múltiples pestañas y concurrencia', () => {
  it('two tabs sharing storage and lock refresh only once', async () => {
    const storage = memoryStorage();
    const lock = sharedLock();
    const refresh = vi.fn(async (): Promise<RefreshOutcome> => ({ status: 'ok', timing: timing(900) }));
    const start = toClock(timing(30), now());
    const tabA = createAdminSessionCoordinator(start, env({ storage, withLock: lock, refresh }));
    const tabB = createAdminSessionCoordinator(start, env({ storage, withLock: lock, refresh }));
    const [a, b] = await Promise.all([tabA.ensureFresh(), tabB.ensureFresh()]);
    expect(refresh).toHaveBeenCalledTimes(1);
    expect([a.status, b.status].sort()).toEqual(['fresh', 'refreshed']);
    expect(tabB.clock()!.accessExpiresAt).toBeCloseTo(tabA.clock()!.accessExpiresAt, 0);
  });

  it('a losing refresh (revoked) checks the current cookies instead of logging out', async () => {
    const e = env({
      refresh: vi.fn(async () => ({ status: 'unauthorized', code: 'revoked' }) as RefreshOutcome),
      check: vi.fn(async () => ({ status: 'ok', timing: timing(800) }) as CheckOutcome),
    });
    const c = createAdminSessionCoordinator(toClock(timing(10), now()), e);
    const result = await c.ensureFresh();
    expect(result.status).toBe('fresh');
    expect(e.check).toHaveBeenCalledTimes(1);
    expect(c.clock()!.accessExpiresAt).toBeCloseTo(T0 + 800, 0);
  });

  it('revoked + /me 401 ends the session; revoked + /me 403 is forbidden, not expiry', async () => {
    const revoked = vi.fn(async () => ({ status: 'unauthorized', code: 'revoked' }) as RefreshOutcome);
    const expired = createAdminSessionCoordinator(toClock(timing(10), now()), env({
      refresh: revoked, check: vi.fn(async () => ({ status: 'unauthorized' }) as CheckOutcome),
    }));
    await expect(expired.ensureFresh()).resolves.toEqual({ status: 'ended', reason: 'expired' });
    const forbidden = createAdminSessionCoordinator(toClock(timing(10), now()), env({
      refresh: revoked, check: vi.fn(async () => ({ status: 'forbidden' }) as CheckOutcome),
    }));
    await expect(forbidden.ensureFresh()).resolves.toEqual({ status: 'forbidden' });
  });

  it('force (recovery) skips the backend only if another tab refreshed after the request', async () => {
    const storage = memoryStorage();
    const e = env({ storage });
    // Estado compartido viejo: no alcanza para evitar la renovación forzada.
    storage.setItem(SESSION_STORE_KEY, JSON.stringify({
      accessExpiresAt: T0 + 600, sessionExpiresAt: T0 + 3600, updatedAt: T0 - 100,
    }));
    const c = createAdminSessionCoordinator(null, e);
    await expect(c.ensureFresh({ force: true })).resolves.toMatchObject({ status: 'refreshed' });
    expect(e.refresh).toHaveBeenCalledTimes(1);

    const storage2 = memoryStorage();
    const e2 = env({
      storage: storage2,
      withLock: async (fn) => {
        // Mientras esperamos el lock, otra pestaña renueva.
        storage2.setItem(SESSION_STORE_KEY, JSON.stringify({
          accessExpiresAt: now() + 900, sessionExpiresAt: now() + 3600, updatedAt: now(),
        }));
        return fn();
      },
    });
    const c2 = createAdminSessionCoordinator(null, e2);
    await expect(c2.ensureFresh({ force: true })).resolves.toMatchObject({ status: 'fresh' });
    expect(e2.refresh).not.toHaveBeenCalled();
  });
});

describe('coordinator — logout', () => {
  it('a logout after the tab started stops renewals', async () => {
    const e = env();
    const c = createAdminSessionCoordinator(toClock(timing(10), now()), e);
    vi.setSystemTime((T0 + 1) * 1000);
    markAdminLoggedOut(e.storage, now());
    await expect(c.ensureFresh()).resolves.toEqual({ status: 'ended', reason: 'logged_out' });
    expect(e.refresh).not.toHaveBeenCalled();
    expect((e.storage as ReturnType<typeof memoryStorage>).map.has(SESSION_STORE_KEY)).toBe(false);
  });

  it('a logout from a previous session does not affect a new login', async () => {
    const e = env();
    markAdminLoggedOut(e.storage, now() - 60);
    const c = createAdminSessionCoordinator(toClock(timing(10), now()), e);
    await expect(c.ensureFresh()).resolves.toMatchObject({ status: 'refreshed' });
  });

  it('logout during an in-flight refresh wins', async () => {
    const storage = memoryStorage();
    const e = env({
      storage,
      refresh: vi.fn(async () => {
        markAdminLoggedOut(storage, now() + 1);
        return { status: 'ok', timing: timing(900) } as RefreshOutcome;
      }),
    });
    const c = createAdminSessionCoordinator(toClock(timing(10), now()), e);
    await expect(c.ensureFresh()).resolves.toEqual({ status: 'ended', reason: 'logged_out' });
  });
});

describe('coordinator — red', () => {
  it('network failure is transient, never an end', async () => {
    const e = env({ refresh: vi.fn(async () => ({ status: 'network' }) as RefreshOutcome) });
    const c = createAdminSessionCoordinator(toClock(timing(10), now()), e);
    await expect(c.ensureFresh()).resolves.toEqual({ status: 'network' });
  });
});

// ── Keeper ───────────────────────────────────────────────────────────────────

function eventTarget(extra: Record<string, unknown> = {}) {
  const t = new EventTarget() as EventTarget & Record<string, unknown>;
  Object.assign(t, extra);
  return t;
}

function startKeeper(e: CoordinatorEnv, accessIn: number, sessionIn = 3 * 3600) {
  const coordinator = createAdminSessionCoordinator(toClock(timing(accessIn, sessionIn), now()), e);
  const onEnded = vi.fn();
  const onForbidden = vi.fn();
  const win = eventTarget();
  const doc = eventTarget({ visibilityState: 'visible' });
  const stop = startAdminSessionKeeper({
    coordinator, onEnded, onForbidden, windowTarget: win as never, documentTarget: doc as never,
  });
  return { coordinator, onEnded, onForbidden, win, doc, stop };
}

describe('keeper', () => {
  it('renews ~2 minutes before expiry and keeps going', async () => {
    const e = env();
    const k = startKeeper(e, 900);
    await vi.advanceTimersByTimeAsync((900 - REFRESH_LEAD_SECONDS - 5) * 1000);
    expect(e.refresh).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(6_000);
    expect(e.refresh).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync((900 - REFRESH_LEAD_SECONDS + 1) * 1000);
    expect(e.refresh).toHaveBeenCalledTimes(2);
    k.stop();
  });

  it('a suspended tab renews immediately when it becomes visible again', async () => {
    const e = env();
    const k = startKeeper(e, 900);
    // Pestaña suspendida: el reloj avanza pero los timers no corrieron.
    vi.setSystemTime((T0 + 2000) * 1000);
    k.doc.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(0);
    expect(e.refresh).toHaveBeenCalledTimes(1);
    k.stop();
  });

  it('hidden visibility events do not trigger a refresh', async () => {
    const e = env();
    const k = startKeeper(e, 30);
    (k.doc as unknown as { visibilityState: string }).visibilityState = 'hidden';
    k.doc.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(0);
    expect(e.refresh).not.toHaveBeenCalled();
    k.stop();
  });

  it('network errors retry with bounded backoff and never end the session', async () => {
    const e = env({ refresh: vi.fn(async () => ({ status: 'network' }) as RefreshOutcome) });
    const k = startKeeper(e, 30);
    await vi.advanceTimersByTimeAsync(10 * 60 * 1000);
    expect(e.refresh).toHaveBeenCalledTimes(MAX_NETWORK_RETRIES + 1);
    await vi.advanceTimersByTimeAsync(60 * 60 * 1000);
    expect(e.refresh).toHaveBeenCalledTimes(MAX_NETWORK_RETRIES + 1);
    expect(k.onEnded).not.toHaveBeenCalled();
    // Vuelve la conexión: reintenta y se recupera.
    e.refresh.mockImplementation(async () => ({ status: 'ok', timing: timing(900) }));
    k.win.dispatchEvent(new Event('online'));
    await vi.advanceTimersByTimeAsync(0);
    expect(e.refresh).toHaveBeenCalledTimes(MAX_NETWORK_RETRIES + 2);
    expect(k.onEnded).not.toHaveBeenCalled();
    k.stop();
  });

  it('ends at the absolute limit without renewing in the final window', async () => {
    const e = env();
    const k = startKeeper(e, 300, 300);
    await vi.advanceTimersByTimeAsync(299 * 1000);
    expect(k.onEnded).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(3 * 1000);
    expect(k.onEnded).toHaveBeenCalledWith('session_expired');
    expect(e.refresh).not.toHaveBeenCalled();
  });

  it('logout in another tab (storage event) stops this tab and goes to login once', async () => {
    const e = env();
    const k = startKeeper(e, 900);
    vi.setSystemTime((T0 + 1) * 1000);
    markAdminLoggedOut(e.storage, now());
    k.win.dispatchEvent(Object.assign(new Event('storage'), { key: LOGOUT_STORE_KEY }));
    k.win.dispatchEvent(Object.assign(new Event('storage'), { key: LOGOUT_STORE_KEY }));
    expect(k.onEnded).toHaveBeenCalledTimes(1);
    expect(k.onEnded).toHaveBeenCalledWith('logged_out');
    await vi.advanceTimersByTimeAsync(3600 * 1000);
    expect(e.refresh).not.toHaveBeenCalled();
  });

  it('adopts a renewal made by another tab (storage event) and reschedules', async () => {
    const e = env();
    const k = startKeeper(e, 200);
    (e.storage as ReturnType<typeof memoryStorage>).setItem(SESSION_STORE_KEY, JSON.stringify({
      accessExpiresAt: T0 + 900, sessionExpiresAt: T0 + 3 * 3600, updatedAt: T0,
    }));
    k.win.dispatchEvent(Object.assign(new Event('storage'), { key: SESSION_STORE_KEY }));
    await vi.advanceTimersByTimeAsync((200 - REFRESH_LEAD_SECONDS + 5) * 1000);
    expect(e.refresh).not.toHaveBeenCalled();
    k.stop();
  });

  it('forbidden is reported separately from expiry', async () => {
    const e = env({
      refresh: vi.fn(async () => ({ status: 'unauthorized', code: 'revoked' }) as RefreshOutcome),
      check: vi.fn(async () => ({ status: 'forbidden' }) as CheckOutcome),
    });
    const k = startKeeper(e, 30);
    await vi.advanceTimersByTimeAsync(2_000);
    expect(k.onForbidden).toHaveBeenCalledTimes(1);
    expect(k.onEnded).not.toHaveBeenCalled();
  });

  it('expired session (401) ends once and stops all timers', async () => {
    const e = env({ refresh: vi.fn(async () => ({ status: 'unauthorized', code: 'role_revoked' }) as RefreshOutcome) });
    const k = startKeeper(e, 30);
    await vi.advanceTimersByTimeAsync(2_000);
    expect(k.onEnded).toHaveBeenCalledWith('expired');
    await vi.advanceTimersByTimeAsync(3600 * 1000);
    expect(e.refresh).toHaveBeenCalledTimes(1);
  });
});

describe('withAdminSessionLock', () => {
  it('uses navigator-style locks and runs anyway after the timeout', async () => {
    const request = vi.fn((_name: string, options: { signal?: AbortSignal }, cb: () => Promise<string>) =>
      new Promise<string>((resolve, reject) => {
        if (!options.signal) return resolve(cb());
        options.signal.addEventListener('abort', () => reject(Object.assign(new Error('x'), { name: 'AbortError' })));
      }));
    const pending = withAdminSessionLock(async () => 'ran', { timeoutMs: 1000, locks: { request } as never });
    await vi.advanceTimersByTimeAsync(1000);
    await expect(pending).resolves.toBe('ran');
    await expect(withAdminSessionLock(async () => 'locked', { locks: { request } as never })).resolves.toBe('locked');
  });

  it('falls back to in-tab serialization without Web Locks', async () => {
    const order: string[] = [];
    const slow = withAdminSessionLock(async () => {
      await new Promise((r) => setTimeout(r, 100));
      order.push('a');
    }, { locks: null });
    const fast = withAdminSessionLock(async () => void order.push('b'), { locks: null });
    await vi.advanceTimersByTimeAsync(100);
    await Promise.all([slow, fast]);
    expect(order).toEqual(['a', 'b']);
  });
});
