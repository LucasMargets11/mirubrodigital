'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { Loader2, WifiOff } from 'lucide-react';

import {
  RECOVERY_LOOP_WINDOW_SECONDS,
  RECOVERY_STORE_KEY,
  createAdminSessionCoordinator,
  nowSeconds,
} from '@/lib/admin/session-coordination';

import { ADMIN_LOGIN_PATH, browserCoordinatorEnv } from './admin-session-keeper';

function sessionStore(): Storage | null {
  try {
    return window.sessionStorage;
  } catch {
    return null;
  }
}

/**
 * ADMIN-AUTH-01F — el layout no encontró una sesión de admin válida (401) pero
 * hay cookie de refresh: recarga, pestaña suspendida o navegación con el
 * access vencido. Intenta una renovación silenciosa antes de ir al login.
 *
 *  - Renovada → recarga la página (una sola vez: si vuelve a fallar dentro de
 *    RECOVERY_LOOP_WINDOW_SECONDS, va al login en lugar de repetir).
 *  - Sesión vencida/revocada → login.
 *  - Fallo de red → no cierra nada: muestra el aviso y reintenta al volver la
 *    conexión o a pedido.
 */
export function AdminSessionRecovery() {
  const [state, setState] = useState<'checking' | 'offline'>('checking');
  const started = useRef(false);

  /** Navega (login / recarga) o devuelve 'offline'; no toca el estado. */
  const attempt = useCallback(async (): Promise<'offline' | 'navigated'> => {
    const store = sessionStore();
    const last = Number(store?.getItem(RECOVERY_STORE_KEY) ?? 0);
    if (last && nowSeconds() - last < RECOVERY_LOOP_WINDOW_SECONDS) {
      store?.removeItem(RECOVERY_STORE_KEY);
      window.location.assign(ADMIN_LOGIN_PATH);
      return 'navigated';
    }
    const coordinator = createAdminSessionCoordinator(null, browserCoordinatorEnv());
    const result = await coordinator.ensureFresh({ force: true });
    if (result.status === 'network') return 'offline';
    if (result.status === 'ended') {
      window.location.assign(ADMIN_LOGIN_PATH);
      return 'navigated';
    }
    // refreshed / fresh / forbidden: el layout vuelve a decidir con las cookies
    // actuales (forbidden → pantalla de acceso restringido, no login).
    store?.setItem(RECOVERY_STORE_KEY, String(nowSeconds()));
    window.location.reload();
    return 'navigated';
  }, []);

  const run = useCallback(() => {
    void attempt().then((outcome) => {
      if (outcome === 'offline') setState('offline');
    });
  }, [attempt]);

  useEffect(() => {
    if (started.current) return;
    started.current = true;
    run();
  }, [run]);

  const retry = useCallback(() => {
    setState('checking');
    run();
  }, [run]);

  useEffect(() => {
    if (state !== 'offline') return;
    const onOnline = () => retry();
    window.addEventListener('online', onOnline);
    return () => window.removeEventListener('online', onOnline);
  }, [state, retry]);

  return (
    <div className="flex min-h-screen items-center justify-center bg-slate-50 px-4">
      {state === 'checking' ? (
        <div role="status" className="flex items-center gap-3 text-sm text-slate-500">
          <Loader2 className="h-5 w-5 animate-spin" />
          Restaurando la sesión…
        </div>
      ) : (
        <div role="alert" className="w-full max-w-md space-y-4 text-center">
          <WifiOff className="mx-auto h-8 w-8 text-slate-400" />
          <p className="text-sm text-slate-600">
            No pudimos conectar con el servidor. Tu sesión no se cerró.
          </p>
          <div className="flex items-center justify-center gap-3">
            <button
              type="button"
              onClick={retry}
              className="rounded-lg bg-brand-600 px-5 py-2.5 text-sm font-medium text-white hover:bg-brand-700"
            >
              Reintentar
            </button>
            <a href={ADMIN_LOGIN_PATH} className="text-sm text-slate-500 underline">
              Ir al inicio de sesión
            </a>
          </div>
        </div>
      )}
    </div>
  );
}
