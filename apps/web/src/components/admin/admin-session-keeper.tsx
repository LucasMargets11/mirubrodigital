'use client';

import { useEffect } from 'react';

import { getAdminSessionStatus, postAdminSessionRefresh } from '@/lib/admin/client';
import {
  RECOVERY_STORE_KEY,
  browserLocalStorage,
  createAdminSessionCoordinator,
  nowSeconds,
  startAdminSessionKeeper,
  toClock,
  withAdminSessionLock,
  type CoordinatorEnv,
} from '@/lib/admin/session-coordination';
import type { AdminSessionTiming } from '@/lib/admin/types';

export const ADMIN_LOGIN_PATH = '/admin/login';

/** Entorno real del coordinador: endpoints de admin, Web Locks, localStorage. */
export function browserCoordinatorEnv(): CoordinatorEnv {
  return {
    now: nowSeconds,
    storage: browserLocalStorage(),
    withLock: (fn) => withAdminSessionLock(fn),
    refresh: postAdminSessionRefresh,
    check: getAdminSessionStatus,
  };
}

/**
 * ADMIN-AUTH-01F — mantiene viva la sesión de admin mientras el panel está
 * abierto (ver lib/admin/session-coordination). Sin UI.
 */
export function AdminSessionKeeper({ timing }: { timing?: AdminSessionTiming | null }) {
  const accessExpiresAt = timing?.access_expires_at ?? null;
  const sessionExpiresAt = timing?.session_expires_at ?? null;
  const serverTime = timing?.server_time ?? null;

  useEffect(() => {
    // El panel cargó con sesión válida: termina cualquier recuperación previa.
    try {
      window.sessionStorage.removeItem(RECOVERY_STORE_KEY);
    } catch {
      // ignore
    }
    const initial = accessExpiresAt !== null && sessionExpiresAt !== null && serverTime !== null
      ? toClock(
        { access_expires_at: accessExpiresAt, session_expires_at: sessionExpiresAt, server_time: serverTime },
        nowSeconds(),
      )
      : null;
    const coordinator = createAdminSessionCoordinator(initial, browserCoordinatorEnv());
    return startAdminSessionKeeper({
      coordinator,
      onEnded: () => window.location.assign(ADMIN_LOGIN_PATH),
      // 403: la sesión existe pero ya no es de admin → el layout muestra el
      // acceso restringido (no es un vencimiento, no va al login).
      onForbidden: () => window.location.reload(),
    });
  }, [accessExpiresAt, sessionExpiresAt, serverTime]);

  return null;
}
