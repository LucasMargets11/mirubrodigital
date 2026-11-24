'use client';

/**
 * TanStack Query hooks for the offline POS sale sync engine (PR-OFF-05).
 *
 * - usePosOfflineSync()        → manual "Sincronizar ahora" mutation + auto-sync
 *                                on reconnect. Reads the employee token and
 *                                online state, then drains the IndexedDB queue.
 * - usePosOfflineSaleCounts()  → derived pending/failed/synced/conflict counts.
 *
 * The mutation submits each queued sale to POST /api/v1/pos/sales/ using
 * `client_order_id` for idempotency (no duplicates on retry).
 */

import { useEffect, useMemo, useRef } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';

import { useEmployeeSession } from '../context';
import { useNetworkStatus } from '@/hooks/use-network-status';
import { posCreateSaleFromOffline } from '@/lib/api/pos';
import {
  classifyOfflineSalePayment,
  clearSyncedOfflineSales,
  getOfflineSalesStorage,
  isClearableHistorySale,
  resetRetryableFailedOfflineSales,
} from './offline-sales-store';
import { requiresPaymentClassification } from './offline-payment-classification';
import {
  isAbandonedSyncing,
  isSyncableSale,
  SYNC_LEASE_MS,
  syncOfflineSales,
  type SyncRunResult,
} from './offline-sales-sync';
import { posOfflineSalesKeys, usePosOfflineSales } from './offline-sales-hooks';
import type { CardPaymentClassification, OfflineSaleQueueItem } from './offline-sales-types';

export interface OfflineSaleCounts {
  total: number;
  pending: number;
  syncing: number;
  synced: number;
  failed: number;
  conflict: number;
  /** Sales eligible for a sync run (pending + retryable failed). */
  syncable: number;
  /** `failed` sales still marked retryable (clearable via "Reintentar errores"). */
  retryableFailed: number;
  /** Sales removable by «Limpiar sincronizadas»: only `synced` (TJ.2). */
  clearable: number;
  /** Bloque TJ: pendientes antiguos `card` que esperan débito o crédito. */
  needsClassification: number;
  /** Bloque TJ.1: ventas `syncing` cuya toma venció (envío abandonado). */
  abandoned: number;
  /** Bloque TJ.1: próximo vencimiento (ms epoch) de una toma viva, o null. */
  nextLeaseExpiryMs: number | null;
  /** ISO timestamp of the most recent successful sync, or null if none. */
  lastSyncedAt: string | null;
}

/** Derives status counts from the queued offline sales. */
export function usePosOfflineSaleCounts(): OfflineSaleCounts {
  const { data } = usePosOfflineSales();
  return useMemo(() => countOfflineSales(data ?? []), [data]);
}

export function countOfflineSales(sales: OfflineSaleQueueItem[]): OfflineSaleCounts {
  const counts: OfflineSaleCounts = {
    total: sales.length,
    pending: 0,
    syncing: 0,
    synced: 0,
    failed: 0,
    conflict: 0,
    syncable: 0,
    retryableFailed: 0,
    clearable: 0,
    needsClassification: 0,
    abandoned: 0,
    nextLeaseExpiryMs: null,
    lastSyncedAt: null,
  };
  for (const sale of sales) {
    if (sale.status === 'pending') counts.pending += 1;
    else if (sale.status === 'syncing') counts.syncing += 1;
    else if (sale.status === 'synced') counts.synced += 1;
    else if (sale.status === 'failed') {
      counts.failed += 1;
      if (sale.retryable !== false) counts.retryableFailed += 1;
    } else if (sale.status === 'conflict') counts.conflict += 1;
    if (isClearableHistorySale(sale)) counts.clearable += 1;
    if (requiresPaymentClassification(sale)) counts.needsClassification += 1;
    if (sale.status === 'syncing') {
      if (isAbandonedSyncing(sale)) {
        counts.abandoned += 1;
      } else {
        const until = sale.sync_lease
          ? Date.parse(sale.sync_lease.until)
          : Date.parse(sale.updated_at) + SYNC_LEASE_MS;
        if (
          Number.isFinite(until) &&
          (counts.nextLeaseExpiryMs === null || until < counts.nextLeaseExpiryMs)
        ) {
          counts.nextLeaseExpiryMs = until;
        }
      }
    }
    if (isSyncableSale(sale)) counts.syncable += 1;
    if (
      sale.synced_at &&
      (counts.lastSyncedAt === null || sale.synced_at > counts.lastSyncedAt)
    ) {
      counts.lastSyncedAt = sale.synced_at;
    }
  }
  return counts;
}

export interface UsePosOfflineSyncResult {
  /** Triggers a sync run manually (e.g. "Sincronizar ahora" button). */
  sync: () => void;
  isSyncing: boolean;
  isOnline: boolean;
  /** Summary of the last completed run, or undefined before the first run. */
  lastRun: SyncRunResult | undefined;
  /** Number of sales eligible for sync right now. */
  syncableCount: number;
}

/**
 * Manual + automatic offline sale synchronisation.
 *
 * Auto-sync fires exactly once on each offline→online transition when there are
 * eligible sales, guarded against overlapping runs. The manual `sync()` reuses
 * the same mutation. The engine itself is a no-op when offline or already busy.
 */
export function usePosOfflineSync(): UsePosOfflineSyncResult {
  const { session } = useEmployeeSession();
  const token = session.status === 'authenticated' ? session.token : null;
  const { isOnline } = useNetworkStatus();
  const queryClient = useQueryClient();
  const counts = usePosOfflineSaleCounts();

  const mutation = useMutation<SyncRunResult, Error, void>({
    networkMode: 'always',
    mutationFn: async () => {
      if (!token) throw new Error('No hay token de sesión operativa');
      return syncOfflineSales({
        storage: getOfflineSalesStorage(),
        submit: (payload) => posCreateSaleFromOffline(token, payload),
        isOnline,
      });
    },
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: posOfflineSalesKeys.list() });
    },
  });

  const { mutate, isPending } = mutation;

  // Auto-sync on the offline→online edge. The ref tracks the previous online
  // value so this fires at most once per reconnection, never in a loop. A
  // manual `sync()` (or a later reconnect) drains anything left over.
  const wasOnlineRef = useRef(isOnline);
  const syncableCount = counts.syncable;
  useEffect(() => {
    const wasOnline = wasOnlineRef.current;
    wasOnlineRef.current = isOnline;
    if (!wasOnline && isOnline && syncableCount > 0 && !isPending && token) {
      mutate();
    }
  }, [isOnline, syncableCount, isPending, token, mutate]);

  // Bloque TJ.1: una venta que quedó «Sincronizando» (app cerrada a mitad del
  // envío, en esta u otra pestaña) se retoma sola cuando vence su toma. El
  // temporizador solo vuelve a leer la cola; la decisión es del motor, que
  // vuelve a comprobar la toma dentro de una transacción.
  const nextExpiry = counts.nextLeaseExpiryMs;
  useEffect(() => {
    if (nextExpiry === null) return undefined;
    const delay = Math.max(0, nextExpiry - Date.now()) + 250;
    const timer = setTimeout(() => {
      queryClient.invalidateQueries({ queryKey: posOfflineSalesKeys.list() });
    }, delay);
    return () => clearTimeout(timer);
  }, [nextExpiry, queryClient]);

  const abandonedCount = counts.abandoned;
  useEffect(() => {
    if (abandonedCount > 0 && isOnline && !isPending && token) {
      mutate();
    }
  }, [abandonedCount, isOnline, isPending, token, mutate]);

  return {
    sync: () => mutate(),
    isSyncing: isPending,
    isOnline,
    lastRun: mutation.data,
    syncableCount,
  };
}

export interface UsePosClearHistoryResult {
  /** Removes only `synced` sales (confirmed by the server) from the local queue. */
  clearHistory: () => void;
  isClearing: boolean;
  /** Number of sales removed by the last clear, or undefined before any run. */
  lastClearedCount: number | undefined;
}

/**
 * «Limpiar sincronizadas» (PR-OFF-11, restringido en TJ.2): quita del panel
 * solo las ventas `synced`. Nunca toca pendientes, en envío, fallidas,
 * conflictos ni «Tarjeta» sin clasificar. Refreshes the queue query on completion.
 */
export function usePosClearOfflineSalesHistory(): UsePosClearHistoryResult {
  const queryClient = useQueryClient();
  const mutation = useMutation<number, Error, void>({
    networkMode: 'always',
    mutationFn: () => clearSyncedOfflineSales(getOfflineSalesStorage()),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: posOfflineSalesKeys.list() });
    },
  });

  return {
    clearHistory: () => mutation.mutate(),
    isClearing: mutation.isPending,
    lastClearedCount: mutation.data,
  };
}

export interface UsePosRetryFailedResult {
  /** Returns retryable `failed` sales to `pending` and clears their error. */
  retryErrors: () => void;
  isRetrying: boolean;
  /** Number of sales reset by the last run, or undefined before any run. */
  lastRetriedCount: number | undefined;
}

/**
 * Mutation that recovers retryable `failed` offline sales (PR-OFF-09): it sends
 * them back to `pending` and clears `last_error` so they re-enter the sync
 * queue. It NEVER deletes a sale, and leaves `conflict` and non-retryable
 * `failed` sales untouched (those require explicit review). Refreshes the queue
 * query on completion so the next reconnect/manual sync picks them up.
 */
export function usePosRetryFailedOfflineSales(): UsePosRetryFailedResult {
  const queryClient = useQueryClient();
  const mutation = useMutation<number, Error, void>({
    networkMode: 'always',
    mutationFn: () => resetRetryableFailedOfflineSales(getOfflineSalesStorage()),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: posOfflineSalesKeys.list() });
    },
  });

  return {
    retryErrors: () => mutation.mutate(),
    isRetrying: mutation.isPending,
    lastRetriedCount: mutation.data,
  };
}

export interface UsePosClassifyOfflineSaleResult {
  /** Elige Débito o Crédito para un pendiente antiguo `card`. */
  classify: (localId: string, method: CardPaymentClassification) => void;
  isClassifying: boolean;
  error: Error | null;
}

/**
 * Bloque TJ: clasificación explícita del medio de un pendiente antiguo `card`.
 * Solo cambia el medio (misma clave, renglones e importes) y deja la venta
 * `pending`; la sincronización sigue siendo la de siempre.
 */
export function usePosClassifyOfflineSalePayment(): UsePosClassifyOfflineSaleResult {
  const queryClient = useQueryClient();
  const mutation = useMutation<
    OfflineSaleQueueItem,
    Error,
    { localId: string; method: CardPaymentClassification }
  >({
    networkMode: 'always',
    mutationFn: ({ localId, method }) =>
      classifyOfflineSalePayment(localId, method, getOfflineSalesStorage()),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: posOfflineSalesKeys.list() });
    },
  });

  return {
    classify: (localId, method) => mutation.mutate({ localId, method }),
    isClassifying: mutation.isPending,
    error: mutation.error ?? null,
  };
}
