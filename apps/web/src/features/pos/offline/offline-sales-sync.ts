/**
 * Offline POS sale sync engine (PR-OFF-05).
 *
 * Pure, framework-free logic that drains the local IndexedDB queue and submits
 * each pending/retryable sale to the backend via an injected `submit` function.
 * Decoupled from React/network/token so it can be unit-tested directly.
 *
 * Guarantees:
 * - Only syncs when online and when no run is already in flight.
 * - Never syncs `synced` sales; never auto-syncs `conflict` sales.
 * - Processes sales oldest-first (created_at ASC), one at a time.
 * - Cuts the loop on network/server/auth failures to avoid request storms.
 * - Never mutates `client_order_id`; never recalculates prices.
 * - Never sends a sale whose payment method still needs classification
 *   (legacy `card`, bloque TJ).
 * - Bloque TJ.1: each sale is claimed with an atomic lease before sending, so
 *   two tabs never send the same sale at once; a `syncing` sale whose lease
 *   expired (app closed mid-send) is resumed with the same key and payload.
 */

import type {
  OfflineSyncLease,
  OfflineSalePayload,
  OfflineSaleQueueItem,
  OfflineSaleStatus,
  OfflineSaleSyncResult,
} from './offline-sales-types';
import { getOfflineSalesStorage, type OfflineSalesStorage } from './offline-sales-store';
import { requiresPaymentClassification } from './offline-payment-classification';

/** Submits one offline sale payload to the backend. */
export type OfflineSaleSubmit = (
  payload: OfflineSalePayload,
) => Promise<OfflineSaleSyncResult>;

export type SyncErrorKind =
  | 'network'
  | 'server'
  | 'auth'
  | 'validation'
  | 'conflict';

export interface SyncErrorClassification {
  kind: SyncErrorKind;
  /** Target status to persist for the offline sale. */
  status: Extract<OfflineSaleStatus, 'pending' | 'failed' | 'conflict'>;
  /** Whether the sale may be retried later. */
  retryable: boolean;
  /** Whether to stop processing the rest of the queue this run. */
  stopLoop: boolean;
  /** Human-readable detail stored in `last_error`. */
  message: string;
}

export interface SyncRunResult {
  /** False when skipped because offline or a run was already in flight. */
  ran: boolean;
  attempted: number;
  synced: number;
  failed: number;
  conflicts: number;
  /** True when the loop was cut short by a transient/auth error. */
  stoppedOnError: boolean;
}

// ── Error classification ──────────────────────────────────────────────────────

function getErrorStatus(error: unknown): number | null {
  if (error && typeof error === 'object' && 'status' in error) {
    const status = (error as { status: unknown }).status;
    if (typeof status === 'number') return status;
  }
  return null;
}

function getErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof Error && error.message) return error.message;
  return fallback;
}

/**
 * Maps a submit error to a persistence decision. Network errors (no HTTP
 * status) and 5xx/auth errors stop the loop; 400/409 are per-sale and let the
 * loop continue with the next sale.
 */
export function classifySyncError(error: unknown): SyncErrorClassification {
  const status = getErrorStatus(error);

  // No HTTP status → network/timeout failure.
  if (status === null) {
    return {
      kind: 'network',
      status: 'pending',
      retryable: true,
      stopLoop: true,
      message: 'Sin conexión al sincronizar. Se reintentará automáticamente.',
    };
  }

  if (status === 401 || status === 403) {
    return {
      kind: 'auth',
      status: 'failed',
      retryable: false,
      stopLoop: true,
      message: 'La sesión POS ya no está autorizada.',
    };
  }

  if (status === 409) {
    return {
      kind: 'conflict',
      status: 'conflict',
      retryable: false,
      stopLoop: false,
      message: getErrorMessage(error, 'La venta entró en conflicto con el servidor.'),
    };
  }

  if (status >= 500) {
    return {
      kind: 'server',
      status: 'failed',
      retryable: true,
      stopLoop: true,
      message: getErrorMessage(error, 'Error del servidor al sincronizar. Se reintentará.'),
    };
  }

  // Any other 4xx (400, 404, 422, …) → non-retryable validation error.
  return {
    kind: 'validation',
    status: 'failed',
    retryable: false,
    stopLoop: false,
    message: getErrorMessage(error, 'La venta fue rechazada por el servidor (datos inválidos).'),
  };
}

// ── Eligibility ───────────────────────────────────────────────────────────────

/**
 * Plazo de la toma de una venta para enviarla. Se renueva cada
 * {@link SYNC_LEASE_RENEW_MS} mientras el envío sigue vivo en esta pestaña, así
 * que solo vence si la pestaña se cerró o dejó de ejecutar.
 */
export const SYNC_LEASE_MS = 90_000;
export const SYNC_LEASE_RENEW_MS = 30_000;

/** Identidad de este sincronizador (una por pestaña / carga de la página). */
let syncOwnerId: string | null = null;
export function getSyncOwnerId(): string {
  if (!syncOwnerId) {
    syncOwnerId =
      typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
        ? crypto.randomUUID()
        : `owner-${Math.random().toString(36).slice(2)}-${Date.now()}`;
  }
  return syncOwnerId;
}

/**
 * True cuando una venta `syncing` quedó abandonada: su toma venció. Registros
 * anteriores a TJ.1 no tienen `sync_lease`; para no robarle el envío a una
 * pestaña vieja todavía abierta, se usa `updated_at` + el mismo plazo.
 */
export function isAbandonedSyncing(item: OfflineSaleQueueItem, nowMs: number = Date.now()): boolean {
  if (item.status !== 'syncing') return false;
  const until = item.sync_lease
    ? Date.parse(item.sync_lease.until)
    : Date.parse(item.updated_at) + SYNC_LEASE_MS;
  return !Number.isFinite(until) || until <= nowMs;
}

/**
 * Whether a queued sale should be picked up by the sync engine: `pending`,
 * retryable `failed`, or an abandoned `syncing` (bloque TJ.1). `synced`,
 * `conflict` and a `syncing` still held by a live sender are excluded.
 */
export function isSyncableSale(item: OfflineSaleQueueItem, nowMs: number = Date.now()): boolean {
  const eligibleStatus =
    item.status === 'pending' ||
    (item.status === 'failed' && item.retryable !== false) ||
    isAbandonedSyncing(item, nowMs);
  if (!eligibleStatus) return false;
  if (!item.client_order_id) return false;
  if (!item.sale_payload?.items?.length) return false;
  if (!item.sale_payload?.payments?.length) return false;
  // Bloque TJ: un pago con medio no canónico (el `card` heredado) nunca se
  // envía: el servidor lo rechaza y no hay forma de inferir débito o crédito.
  if (requiresPaymentClassification(item)) return false;
  const total = Number.parseFloat(item.totals_snapshot?.total ?? '0');
  return Number.isFinite(total) && total > 0;
}

// ── Engine ────────────────────────────────────────────────────────────────────

let syncInFlight = false;

/** Resets the in-flight guard. Intended for tests only. */
export function __resetSyncInFlightForTests(): void {
  syncInFlight = false;
}

export interface SyncOptions {
  storage?: OfflineSalesStorage;
  submit: OfflineSaleSubmit;
  isOnline: boolean;
  /** Injectable clock for deterministic `synced_at`/`updated_at`. */
  now?: () => string;
  /** Bloque TJ.1: identidad del sincronizador (tests: dos pestañas). */
  ownerId?: string;
  /** Renovación de la toma en ms; `0` la desactiva (tests). */
  leaseRenewMs?: number;
}

const EMPTY_RESULT: SyncRunResult = {
  ran: false,
  attempted: 0,
  synced: 0,
  failed: 0,
  conflicts: 0,
  stoppedOnError: false,
};

function leaseFrom(nowIso: string, owner: string): OfflineSyncLease {
  return { owner, until: new Date(Date.parse(nowIso) + SYNC_LEASE_MS).toISOString() };
}

function withoutLease(item: OfflineSaleQueueItem): OfflineSaleQueueItem {
  const copy = { ...item };
  delete copy.sync_lease;
  return copy;
}

function ownsLease(
  item: OfflineSaleQueueItem | undefined,
  owner: string,
): item is OfflineSaleQueueItem {
  return !!item && item.status === 'syncing' && item.sync_lease?.owner === owner;
}

/**
 * Drains the offline sale queue. Returns a summary of the run. Safe to call
 * repeatedly: it no-ops while offline or when another run is already active
 * in this tab; other tabs are coordinated through the per-sale lease.
 */
export async function syncOfflineSales(options: SyncOptions): Promise<SyncRunResult> {
  const { submit, isOnline } = options;
  const storage = options.storage ?? getOfflineSalesStorage();
  const clock = options.now ?? (() => new Date().toISOString());
  const owner = options.ownerId ?? getSyncOwnerId();
  const renewMs = options.leaseRenewMs ?? SYNC_LEASE_RENEW_MS;

  if (!isOnline) return { ...EMPTY_RESULT };
  if (syncInFlight) return { ...EMPTY_RESULT };

  syncInFlight = true;
  const result: SyncRunResult = { ...EMPTY_RESULT, ran: true };

  try {
    const all = await storage.list();
    const queue = all
      .filter((s) => isSyncableSale(s, Date.parse(clock())))
      .sort((a, b) => a.created_at.localeCompare(b.created_at));

    for (const candidate of queue) {
      // Toma atómica: se vuelve a evaluar sobre la versión guardada, por si
      // otra pestaña la tomó o la cerró entre la lista y este punto.
      const takenAt = clock();
      const sale = await storage.update(candidate.local_id, (current) =>
        current && isSyncableSale(current, Date.parse(takenAt))
          ? {
              ...current,
              status: 'syncing',
              sync_lease: leaseFrom(takenAt, owner),
              updated_at: takenAt,
            }
          : null,
      );
      if (!sale) continue;
      result.attempted += 1;

      const renew =
        renewMs > 0
          ? setInterval(() => {
              const at = clock();
              void storage
                .update(sale.local_id, (current) =>
                  ownsLease(current, owner)
                    ? { ...current, sync_lease: leaseFrom(at, owner) }
                    : null,
                )
                .catch(() => undefined);
            }, renewMs)
          : null;

      try {
        // Mismo payload guardado: misma clave y mismo contenido en cada intento.
        const response = await submit(sale.sale_payload);
        const doneAt = clock();
        // La confirmación del servidor manda: se registra aunque la toma haya
        // vencido y otra pestaña esté reenviando (ese reenvío será duplicado).
        await storage.update(sale.local_id, (current) =>
          current && current.status !== 'synced'
            ? {
                ...withoutLease(current),
                status: 'synced',
                server_id: response.server_id,
                synced_at: doneAt,
                updated_at: doneAt,
                duplicate_ack: response.duplicate === true,
                last_error: null,
                retryable: false,
              }
            : null,
        );
        result.synced += 1;
      } catch (error) {
        const classification = classifySyncError(error);
        const failedAt = clock();
        // Un error solo se registra si la venta sigue siendo nuestra: si otro
        // sincronizador la retomó, su resultado es el vigente.
        const written = await storage.update(sale.local_id, (current) =>
          ownsLease(current, owner)
            ? {
                ...withoutLease(current),
                status: classification.status,
                retryable: classification.retryable,
                sync_attempts: current.sync_attempts + 1,
                last_error: classification.message,
                updated_at: failedAt,
              }
            : null,
        );

        if (written && classification.status === 'conflict') {
          result.conflicts += 1;
        } else if (written && classification.status === 'failed') {
          result.failed += 1;
        }

        if (classification.stopLoop) {
          result.stoppedOnError = true;
          break;
        }
      } finally {
        if (renew) clearInterval(renew);
      }
    }

    return result;
  } finally {
    syncInFlight = false;
  }
}
