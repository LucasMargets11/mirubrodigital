/**
 * ADMIN-AUTH-01F — Renovación automática de la sesión de Platform Admin.
 *
 * Los tokens viven solo en cookies HttpOnly: aquí nunca se leen ni se guardan.
 * Lo único compartido entre pestañas (localStorage) son VENCIMIENTOS y la
 * marca de logout, para coordinar:
 *
 *  - Lock (`navigator.locks`, fallback en la pestaña): una sola renovación a
 *    la vez por navegador. Dentro del lock se relee el estado compartido: si
 *    otra pestaña ya renovó, se adopta su vencimiento (las cookies son las
 *    mismas) y no se vuelve a llamar al backend.
 *  - Renovación ~2 min antes del vencimiento del access, nunca más allá del
 *    tope absoluto (4 h): en la última ventana (access = fin de sesión) no se
 *    renueva y, al llegar al tope, la sesión termina.
 *  - 401 `revoked` del refresh = otra pestaña rotó primero (o el logout ganó):
 *    se consulta /platform-admin/me/ con las cookies actuales antes de decidir.
 *  - 403 (sin identidad de admin) nunca se confunde con vencimiento.
 *  - Errores de red/timeout/5xx: reintentos con backoff acotado; jamás logout.
 *  - Logout: marca compartida → las demás pestañas dejan de renovar y van al
 *    login; el logout espera el lock para no pisar un refresh en curso.
 */

export const REFRESH_LEAD_SECONDS = 120;
export const SESSION_STORE_KEY = 'mirubro.admin.session.v1';
export const LOGOUT_STORE_KEY = 'mirubro.admin.logout.v1';
export const RECOVERY_STORE_KEY = 'mirubro.admin.recovery.v1';
export const LOCK_NAME = 'mirubro-admin-session';
export const LOGOUT_LOCK_TIMEOUT_MS = 5_000;
export const RETRY_BACKOFF_MS = [5_000, 15_000, 30_000, 60_000];
export const MAX_NETWORK_RETRIES = 6;
/** Ventana en la que una recuperación exitosa que vuelve a dar 401 se
 *  considera un bucle: se va al login en vez de reintentar. */
export const RECOVERY_LOOP_WINDOW_SECONDS = 30;

/** Vencimientos en segundos del reloj LOCAL (corregido el desfase). */
export type SessionClock = { accessExpiresAt: number; sessionExpiresAt: number };

export type SessionTimingInput = {
  access_expires_at: number;
  session_expires_at: number;
  server_time: number;
};

export type EndReason = 'expired' | 'session_expired' | 'logged_out';

export type EnsureResult =
  | { status: 'fresh'; clock: SessionClock | null }
  | { status: 'refreshed'; clock: SessionClock }
  | { status: 'ended'; reason: EndReason }
  | { status: 'forbidden' }
  | { status: 'network' };

export type RefreshOutcome =
  | { status: 'ok'; timing: SessionTimingInput }
  | { status: 'unauthorized'; code: string }
  | { status: 'network' };

export type CheckOutcome =
  | { status: 'ok'; timing: SessionTimingInput | null }
  | { status: 'unauthorized' }
  | { status: 'forbidden' }
  | { status: 'network' };

type KeyValueStore = Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>;

export type CoordinatorEnv = {
  /** Segundos (float) del reloj local. */
  now: () => number;
  storage: KeyValueStore | null;
  withLock: <T>(fn: () => Promise<T>) => Promise<T>;
  refresh: () => Promise<RefreshOutcome>;
  check: () => Promise<CheckOutcome>;
};

export const nowSeconds = () => Date.now() / 1000;

export function toClock(timing: SessionTimingInput, now: number): SessionClock {
  const skew = timing.server_time - now;
  return {
    accessExpiresAt: timing.access_expires_at - skew,
    sessionExpiresAt: timing.session_expires_at - skew,
  };
}

// ── Estado compartido entre pestañas (solo vencimientos, nunca tokens) ──────

type SharedSession = SessionClock & { updatedAt: number };

function readJson<T>(storage: KeyValueStore | null, key: string): T | null {
  if (!storage) return null;
  try {
    const raw = storage.getItem(key);
    return raw ? (JSON.parse(raw) as T) : null;
  } catch {
    return null;
  }
}

function writeJson(storage: KeyValueStore | null, key: string, value: unknown) {
  if (!storage) return;
  try {
    storage.setItem(key, JSON.stringify(value));
  } catch {
    // Storage lleno o bloqueado: la coordinación degrada al lock + backend.
  }
}

function readShared(storage: KeyValueStore | null): SharedSession | null {
  const v = readJson<SharedSession>(storage, SESSION_STORE_KEY);
  if (!v || typeof v.accessExpiresAt !== 'number' || typeof v.sessionExpiresAt !== 'number') return null;
  return v;
}

export function readLogoutAt(storage: KeyValueStore | null): number | null {
  const v = readJson<{ at?: number }>(storage, LOGOUT_STORE_KEY);
  return typeof v?.at === 'number' ? v.at : null;
}

export function browserLocalStorage(): KeyValueStore | null {
  try {
    return typeof window !== 'undefined' ? window.localStorage : null;
  } catch {
    return null;
  }
}

/** Avisa a todas las pestañas que la sesión se cerró (evento `storage`). */
export function markAdminLoggedOut(storage: KeyValueStore | null = browserLocalStorage(), now = nowSeconds()) {
  writeJson(storage, LOGOUT_STORE_KEY, { at: now });
  try {
    storage?.removeItem(SESSION_STORE_KEY);
  } catch {
    // ignore
  }
}

// ── Lock entre pestañas ─────────────────────────────────────────────────────

let inTabChain: Promise<unknown> = Promise.resolve();

function inTabLock<T>(fn: () => Promise<T>): Promise<T> {
  const run = inTabChain.then(fn, fn);
  inTabChain = run.catch(() => undefined);
  return run;
}

type LockManagerLike = {
  request: <T>(name: string, options: { signal?: AbortSignal }, cb: () => Promise<T>) => Promise<T>;
};

/**
 * Ejecuta `fn` con el lock de sesión de admin de este navegador. Sin Web
 * Locks, serializa dentro de la pestaña (el backend igual resuelve la carrera
 * entre pestañas: el perdedor recibe `revoked` y se verifica con /me/).
 * Con `timeoutMs`, si el lock no llega a tiempo se ejecuta igual.
 */
export async function withAdminSessionLock<T>(
  fn: () => Promise<T>,
  options: { timeoutMs?: number; locks?: LockManagerLike | null } = {},
): Promise<T> {
  const locks = options.locks !== undefined
    ? options.locks
    : (typeof navigator !== 'undefined'
      ? ((navigator as Navigator & { locks?: LockManagerLike }).locks ?? null)
      : null);
  if (!locks?.request) return inTabLock(fn);
  if (!options.timeoutMs) return locks.request(LOCK_NAME, {}, fn);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), options.timeoutMs);
  try {
    return await locks.request(LOCK_NAME, { signal: controller.signal }, fn);
  } catch (error) {
    if ((error as { name?: string })?.name === 'AbortError') return fn();
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

// ── Coordinador ─────────────────────────────────────────────────────────────

export type AdminSessionCoordinator = {
  ensureFresh: (options?: { force?: boolean }) => Promise<EnsureResult>;
  clock: () => SessionClock | null;
  /** Adopta el vencimiento que otra pestaña dejó en el estado compartido. */
  adoptShared: () => void;
  loggedOut: () => boolean;
};

export function createAdminSessionCoordinator(
  initial: SessionClock | null,
  env: CoordinatorEnv,
): AdminSessionCoordinator {
  let clock = initial;
  const startedAt = env.now();
  let inflight: Promise<EnsureResult> | null = null;

  const loggedOut = () => {
    const at = readLogoutAt(env.storage);
    return at !== null && at >= startedAt;
  };

  const adopt = (candidate: SessionClock | null) => {
    if (candidate && (!clock || candidate.accessExpiresAt > clock.accessExpiresAt)) {
      clock = { accessExpiresAt: candidate.accessExpiresAt, sessionExpiresAt: candidate.sessionExpiresAt };
    }
  };

  const publish = (c: SessionClock) => {
    writeJson(env.storage, SESSION_STORE_KEY, { ...c, updatedAt: env.now() });
  };

  /** null = no hace falta renovar; si no, el motivo para intentarlo. */
  const freshness = (t: number): EnsureResult | null => {
    if (!clock) return null;
    if (t >= clock.sessionExpiresAt) return { status: 'ended', reason: 'session_expired' };
    // Última ventana: el access ya llega al tope absoluto; renovar no extiende.
    if (clock.accessExpiresAt >= clock.sessionExpiresAt - 1) return { status: 'fresh', clock };
    if (clock.accessExpiresAt - t > REFRESH_LEAD_SECONDS) return { status: 'fresh', clock };
    return null;
  };

  const run = async (force: boolean): Promise<EnsureResult> => {
    const requestedAt = env.now();
    if (loggedOut()) return { status: 'ended', reason: 'logged_out' };
    adopt(readShared(env.storage));
    const quick = freshness(env.now());
    if (quick && (quick.status === 'ended' || !force)) return quick;

    return env.withLock(async (): Promise<EnsureResult> => {
      if (loggedOut()) return { status: 'ended', reason: 'logged_out' };
      const shared = readShared(env.storage);
      adopt(shared);
      const inLock = freshness(env.now());
      if (inLock?.status === 'ended') return inLock;
      // Otra pestaña renovó mientras esperábamos: sus cookies ya son las nuestras.
      if (inLock && (!force || (shared && shared.updatedAt >= requestedAt))) return inLock;

      const outcome = await env.refresh();
      if (outcome.status === 'ok') {
        clock = toClock(outcome.timing, env.now());
        publish(clock);
        if (loggedOut()) return { status: 'ended', reason: 'logged_out' };
        return { status: 'refreshed', clock };
      }
      if (outcome.status === 'network') return { status: 'network' };
      if (outcome.code === 'revoked') {
        // Rotado por otra pestaña (o revocado por un logout): decidir con las
        // cookies actuales, nunca a ciegas.
        if (loggedOut()) return { status: 'ended', reason: 'logged_out' };
        const check = await env.check();
        if (check.status === 'ok') {
          if (check.timing) adopt(toClock(check.timing, env.now()));
          return { status: 'fresh', clock };
        }
        if (check.status === 'forbidden') return { status: 'forbidden' };
        if (check.status === 'network') return { status: 'network' };
        return { status: 'ended', reason: 'expired' };
      }
      return {
        status: 'ended',
        reason: outcome.code === 'session_expired' ? 'session_expired' : 'expired',
      };
    });
  };

  return {
    ensureFresh: ({ force = false } = {}) => {
      if (!inflight) {
        inflight = run(force).finally(() => {
          inflight = null;
        });
      }
      return inflight;
    },
    clock: () => clock,
    adoptShared: () => adopt(readShared(env.storage)),
    loggedOut,
  };
}

// ── Keeper: programación, despertares y eventos entre pestañas ─────────────

type Listener = (event: Event) => void;
type EventSource = {
  addEventListener: (type: string, listener: Listener) => void;
  removeEventListener: (type: string, listener: Listener) => void;
};

export type KeeperOptions = {
  coordinator: AdminSessionCoordinator;
  now?: () => number;
  onEnded: (reason: EndReason) => void;
  onForbidden: () => void;
  windowTarget?: EventSource | null;
  documentTarget?: (EventSource & { visibilityState?: string }) | null;
};

/**
 * Programa la renovación (~2 min antes del vencimiento), la revalida al
 * volver de una suspensión (visibilitychange/focus/pageshow/online) y
 * reacciona al logout o renovación de otras pestañas. Devuelve `stop`.
 */
export function startAdminSessionKeeper(options: KeeperOptions): () => void {
  const now = options.now ?? nowSeconds;
  const win = options.windowTarget === undefined
    ? (typeof window !== 'undefined' ? (window as unknown as EventSource) : null)
    : options.windowTarget;
  const doc = options.documentTarget === undefined
    ? (typeof document !== 'undefined' ? (document as unknown as EventSource & { visibilityState?: string }) : null)
    : options.documentTarget;

  let timer: ReturnType<typeof setTimeout> | null = null;
  let stopped = false;
  let failures = 0;

  const clearTimer = () => {
    if (timer !== null) clearTimeout(timer);
    timer = null;
  };

  const end = (reason: EndReason) => {
    if (stopped) return;
    stop();
    options.onEnded(reason);
  };

  const schedule = () => {
    clearTimer();
    if (stopped) return;
    const clock = options.coordinator.clock();
    if (!clock) return;
    const finalWindow = clock.accessExpiresAt >= clock.sessionExpiresAt - 1;
    const at = finalWindow ? clock.sessionExpiresAt + 1 : clock.accessExpiresAt - REFRESH_LEAD_SECONDS;
    // Mínimo 1 s: nunca un bucle apretado aunque el reloj se mueva.
    const delay = Math.max(1_000, Math.round((at - now()) * 1000));
    timer = setTimeout(tick, delay);
  };

  const handle = (result: EnsureResult) => {
    if (stopped) return;
    switch (result.status) {
      case 'fresh':
      case 'refreshed':
        failures = 0;
        schedule();
        return;
      case 'ended':
        end(result.reason);
        return;
      case 'forbidden':
        stop();
        options.onForbidden();
        return;
      case 'network': {
        failures += 1;
        clearTimer();
        if (failures > MAX_NETWORK_RETRIES) return; // espera online/visibilidad
        const backoff = RETRY_BACKOFF_MS[Math.min(failures - 1, RETRY_BACKOFF_MS.length - 1)];
        timer = setTimeout(tick, backoff);
      }
    }
  };

  async function tick() {
    if (stopped) return;
    handle(await options.coordinator.ensureFresh());
  }

  const onWake = () => {
    if (doc?.visibilityState && doc.visibilityState !== 'visible') return;
    void tick();
  };
  const onOnline = () => {
    failures = 0;
    void tick();
  };
  const onStorage = (event: Event) => {
    const key = (event as StorageEvent).key;
    if (key === LOGOUT_STORE_KEY) {
      if (options.coordinator.loggedOut()) end('logged_out');
      return;
    }
    if (key === SESSION_STORE_KEY) {
      options.coordinator.adoptShared();
      failures = 0;
      schedule();
    }
  };

  win?.addEventListener('focus', onWake);
  win?.addEventListener('pageshow', onWake);
  win?.addEventListener('online', onOnline);
  win?.addEventListener('storage', onStorage);
  doc?.addEventListener('visibilitychange', onWake);

  function stop() {
    stopped = true;
    clearTimer();
    win?.removeEventListener('focus', onWake);
    win?.removeEventListener('pageshow', onWake);
    win?.removeEventListener('online', onOnline);
    win?.removeEventListener('storage', onStorage);
    doc?.removeEventListener('visibilitychange', onWake);
  }

  if (options.coordinator.clock()) schedule();
  else void tick();

  return stop;
}
