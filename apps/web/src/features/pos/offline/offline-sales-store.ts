/**
 * IndexedDB persistence for the offline POS sale queue (PR-OFF-04).
 *
 * Kept in a dedicated database (`mirubro-pos-offline-sales`) so it stays
 * independent from the bootstrap snapshot store and we don't have to coordinate
 * schema versions across modules. Encapsulated behind {@link OfflineSalesStorage}
 * so hooks/UI can be unit-tested against an in-memory adapter without IndexedDB.
 *
 * This layer only stores pending sales locally. It NEVER contacts the backend.
 */

import type {
  CardPaymentClassification,
  OfflineSaleQueueItem,
  OfflineSaleStatus,
} from './offline-sales-types';
import { classifyLegacyCardPayment } from './offline-payment-classification';

const DB_NAME = 'mirubro-pos-offline-sales';
const DB_VERSION = 1;
const STORE_SALES = 'sales';

export interface OfflineSalesStorage {
  /** Returns all queued sales, newest first. */
  list(): Promise<OfflineSaleQueueItem[]>;
  /** Inserts a new queued sale. */
  add(item: OfflineSaleQueueItem): Promise<void>;
  /** Replaces an existing sale (matched by local_id). */
  put(item: OfflineSaleQueueItem): Promise<void>;
  /** Removes a sale by local_id. */
  remove(localId: string): Promise<void>;
  /** Counts sales, optionally filtered by status. */
  count(status?: OfflineSaleStatus): Promise<number>;
  /**
   * Bloque TJ.1: lectura-modificación-escritura atómica de una venta. `fn`
   * recibe la versión guardada (o undefined) y devuelve la nueva, o null para no
   * escribir. En IndexedDB corre en una sola transacción `readwrite`, que el
   * navegador serializa entre pestañas: dos sincronizadores no pueden tomar la
   * misma venta a la vez. Devuelve lo escrito, o null si no se escribió.
   */
  update(
    localId: string,
    fn: (current: OfflineSaleQueueItem | undefined) => OfflineSaleQueueItem | null,
  ): Promise<OfflineSaleQueueItem | null>;
}

// ── Native IndexedDB adapter ────────────────────────────────────────────────

function isIndexedDbAvailable(): boolean {
  return typeof indexedDB !== 'undefined';
}

function openDb(name: string = DB_NAME): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(name, DB_VERSION);
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains(STORE_SALES)) {
        const store = db.createObjectStore(STORE_SALES, { keyPath: 'local_id' });
        store.createIndex('by_status', 'status', { unique: false });
        store.createIndex('by_created_at', 'created_at', { unique: false });
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function promisifyTx(tx: IDBTransaction): Promise<void> {
  return new Promise((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
    tx.onabort = () => reject(tx.error);
  });
}

function requestToPromise<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function sortNewestFirst(items: OfflineSaleQueueItem[]): OfflineSaleQueueItem[] {
  return [...items].sort((a, b) => b.created_at.localeCompare(a.created_at));
}

export class IndexedDbOfflineSalesStorage implements OfflineSalesStorage {
  /** `dbName` solo cambia en pruebas de navegador, para no tocar la cola real. */
  constructor(private readonly dbName: string = DB_NAME) {}

  async list(): Promise<OfflineSaleQueueItem[]> {
    const db = await openDb(this.dbName);
    try {
      const tx = db.transaction(STORE_SALES, 'readonly');
      const items = await requestToPromise<OfflineSaleQueueItem[]>(
        tx.objectStore(STORE_SALES).getAll() as IDBRequest<OfflineSaleQueueItem[]>,
      );
      return sortNewestFirst(items);
    } finally {
      db.close();
    }
  }

  async add(item: OfflineSaleQueueItem): Promise<void> {
    const db = await openDb(this.dbName);
    try {
      const tx = db.transaction(STORE_SALES, 'readwrite');
      tx.objectStore(STORE_SALES).add(item);
      await promisifyTx(tx);
    } finally {
      db.close();
    }
  }

  async put(item: OfflineSaleQueueItem): Promise<void> {
    const db = await openDb(this.dbName);
    try {
      const tx = db.transaction(STORE_SALES, 'readwrite');
      tx.objectStore(STORE_SALES).put(item);
      await promisifyTx(tx);
    } finally {
      db.close();
    }
  }

  async remove(localId: string): Promise<void> {
    const db = await openDb(this.dbName);
    try {
      const tx = db.transaction(STORE_SALES, 'readwrite');
      tx.objectStore(STORE_SALES).delete(localId);
      await promisifyTx(tx);
    } finally {
      db.close();
    }
  }

  async count(status?: OfflineSaleStatus): Promise<number> {
    const items = await this.list();
    return status ? items.filter((i) => i.status === status).length : items.length;
  }

  async update(
    localId: string,
    fn: (current: OfflineSaleQueueItem | undefined) => OfflineSaleQueueItem | null,
  ): Promise<OfflineSaleQueueItem | null> {
    const db = await openDb(this.dbName);
    try {
      const tx = db.transaction(STORE_SALES, 'readwrite');
      const store = tx.objectStore(STORE_SALES);
      let written: OfflineSaleQueueItem | null = null;
      // Leer y escribir dentro de la misma transacción, sin esperar promesas
      // ajenas a IndexedDB en el medio (eso la cerraría).
      const getRequest = store.get(localId) as IDBRequest<OfflineSaleQueueItem | undefined>;
      getRequest.onsuccess = () => {
        const next = fn(getRequest.result);
        if (next) {
          written = next;
          store.put(next);
        }
      };
      await promisifyTx(tx);
      return written;
    } finally {
      db.close();
    }
  }
}

// ── In-memory adapter (tests / SSR fallback) ────────────────────────────────

/**
 * Volatile {@link OfflineSalesStorage} for environments without IndexedDB.
 */
export class InMemoryOfflineSalesStorage implements OfflineSalesStorage {
  private items = new Map<string, OfflineSaleQueueItem>();

  async list(): Promise<OfflineSaleQueueItem[]> {
    return sortNewestFirst(
      Array.from(this.items.values()).map((i) => JSON.parse(JSON.stringify(i))),
    );
  }

  async add(item: OfflineSaleQueueItem): Promise<void> {
    if (this.items.has(item.local_id)) {
      throw new Error(`Offline sale ${item.local_id} already exists`);
    }
    this.items.set(item.local_id, JSON.parse(JSON.stringify(item)));
  }

  async put(item: OfflineSaleQueueItem): Promise<void> {
    this.items.set(item.local_id, JSON.parse(JSON.stringify(item)));
  }

  async remove(localId: string): Promise<void> {
    this.items.delete(localId);
  }

  async count(status?: OfflineSaleStatus): Promise<number> {
    const all = Array.from(this.items.values());
    return status ? all.filter((i) => i.status === status).length : all.length;
  }

  async update(
    localId: string,
    fn: (current: OfflineSaleQueueItem | undefined) => OfflineSaleQueueItem | null,
  ): Promise<OfflineSaleQueueItem | null> {
    // Síncrono entre la lectura y la escritura: atómico dentro del proceso.
    const current = this.items.get(localId);
    const next = fn(current ? JSON.parse(JSON.stringify(current)) : undefined);
    if (!next) return null;
    this.items.set(localId, JSON.parse(JSON.stringify(next)));
    return JSON.parse(JSON.stringify(next));
  }
}

// ── Singleton resolver ──────────────────────────────────────────────────────

let storageSingleton: OfflineSalesStorage | null = null;

/**
 * Returns the process-wide offline-sales storage adapter: IndexedDB in the
 * browser, in-memory fallback elsewhere. Lazily instantiated.
 */
export function getOfflineSalesStorage(): OfflineSalesStorage {
  if (storageSingleton) {
    return storageSingleton;
  }
  storageSingleton = isIndexedDbAvailable()
    ? new IndexedDbOfflineSalesStorage()
    : new InMemoryOfflineSalesStorage();
  return storageSingleton;
}

/** Overrides the storage adapter. Intended for tests only. */
export function __setOfflineSalesStorageForTests(
  storage: OfflineSalesStorage | null,
): void {
  storageSingleton = storage;
}

// ── High-level operations ────────────────────────────────────────────────────

/**
 * Persists a newly captured offline sale. Returns the stored item.
 * The caller is responsible for building the item (see `buildOfflineSale`).
 */
export async function enqueueOfflineSale(
  item: OfflineSaleQueueItem,
  storage: OfflineSalesStorage = getOfflineSalesStorage(),
): Promise<OfflineSaleQueueItem> {
  await storage.add(item);
  return item;
}

/** Lists queued offline sales, newest first. */
export function listOfflineSales(
  storage: OfflineSalesStorage = getOfflineSalesStorage(),
): Promise<OfflineSaleQueueItem[]> {
  return storage.list();
}

/** Counts queued offline sales, optionally by status. */
export function countOfflineSales(
  status?: OfflineSaleStatus,
  storage: OfflineSalesStorage = getOfflineSalesStorage(),
): Promise<number> {
  return storage.count(status);
}

/**
 * Bloque TJ.2: la única limpieza de la cola. Quita **solo** ventas `synced`:
 * el motor las marca así únicamente cuando el servidor confirmó la venta
 * (201, o 200 `duplicate` de un contenido equivalente) y guarda su `server_id`.
 *
 * Todo lo demás se conserva, porque puede ser un cobro ya hecho que el
 * servidor todavía no registró: `pending`, `syncing`, `failed` (reintentable o
 * no), `conflict`, «Tarjeta» sin clasificar y cualquier estado antiguo o
 * desconocido. Antes de TJ.2, «Limpiar historial» también borraba `failed`, y
 * con eso una venta rechazada (p. ej. por suma de pagos) perdía su única copia.
 *
 * Returns the number of sales removed.
 */
export function isClearableHistorySale(sale: OfflineSaleQueueItem): boolean {
  return sale.status === 'synced';
}

export async function clearSyncedOfflineSales(
  storage: OfflineSalesStorage = getOfflineSalesStorage(),
): Promise<number> {
  const all = await storage.list();
  const synced = all.filter(isClearableHistorySale);
  for (const sale of synced) {
    await storage.remove(sale.local_id);
  }
  return synced.length;
}

/**
 * Returns retryable `failed` sales back to `pending` and clears their visible
 * error (PR-OFF-09). This is the safe "Reintentar errores" / "Limpiar errores
 * reintentables" action: it NEVER deletes a sale, so no offline sale is ever
 * lost. Only transient failures (network / 5xx) are touched — those are the
 * ones the sync engine marks `retryable !== false`.
 *
 * For each reset sale we:
 * - set `status` back to `pending` (so the sync engine picks it up again),
 * - clear `last_error` (so the visual error disappears),
 * - bump `updated_at`,
 * while preserving `client_order_id`, `sale_payload`, `created_at`,
 * `sync_attempts` and every other field untouched.
 *
 * Sales in `pending`, `conflict`, `synced` and non-retryable `failed` states
 * are left exactly as they are: conflicts and hard failures must be reviewed
 * explicitly and are never silently cleared.
 *
 * Returns the number of sales reset to `pending`.
 */
export async function resetRetryableFailedOfflineSales(
  storage: OfflineSalesStorage = getOfflineSalesStorage(),
  now: string = new Date().toISOString(),
): Promise<number> {
  const all = await storage.list();
  const retryableFailed = all.filter(
    (s) => s.status === 'failed' && s.retryable !== false,
  );
  for (const sale of retryableFailed) {
    await storage.put({
      ...sale,
      status: 'pending',
      last_error: null,
      updated_at: now,
    });
  }
  return retryableFailed.length;
}

/**
 * Bloque TJ: el operador elige Débito o Crédito para un pendiente antiguo
 * `card`. Reemplaza solo el medio (misma clave, renglones e importes), deja la
 * venta `pending` y la persiste. Ver offline-payment-classification.ts.
 */
export async function classifyOfflineSalePayment(
  localId: string,
  method: CardPaymentClassification,
  storage: OfflineSalesStorage = getOfflineSalesStorage(),
  now: string = new Date().toISOString(),
): Promise<OfflineSaleQueueItem> {
  const all = await storage.list();
  const item = all.find((s) => s.local_id === localId);
  if (!item) throw new Error('No encontramos la venta offline.');
  const classified = classifyLegacyCardPayment(item, method, now);
  await storage.put(classified);
  return classified;
}
