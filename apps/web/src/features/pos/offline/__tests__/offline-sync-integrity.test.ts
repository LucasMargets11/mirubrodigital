/**
 * Bloque TJ.1 — integridad de la sincronización offline:
 * - conflicto 409 (misma clave, contenido distinto) conservado para revisión;
 * - toma atómica por venta: dos sincronizadores no envían la misma venta;
 * - recuperación de ventas abandonadas en «Sincronizando», antes y después de
 *   que el servidor acepte, con la misma clave y el mismo contenido.
 *
 * Almacenamiento en memoria con la misma interfaz atómica (`update`) que el de
 * IndexedDB. La supervivencia real a un reinicio se probó aparte en el
 * navegador (ver §0TJ.6 del diseño): esto NO la demuestra.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiError } from '@/lib/api/client';
import { buildOfflineSale, type OfflineSaleInput } from '../offline-sale-build';
import {
  clearSyncedOfflineSales,
  enqueueOfflineSale,
  InMemoryOfflineSalesStorage,
  listOfflineSales,
  resetRetryableFailedOfflineSales,
} from '../offline-sales-store';
import {
  __resetSyncInFlightForTests,
  isAbandonedSyncing,
  isSyncableSale,
  SYNC_LEASE_MS,
  syncOfflineSales,
} from '../offline-sales-sync';
import { describeOfflineSaleError } from '../offline-sale-error';
import type {
  OfflineSalePayload,
  OfflineSaleQueueItem,
  OfflineSaleSyncResult,
} from '../offline-sales-types';
import type { StoredPosOfflineBootstrap } from '../types';
import type { PosProduct } from '@/types/pos-cash';

const snapshot = {
  bootstrap_version: 1,
  generated_at: '2026-11-18T10:00:00Z',
  saved_at: '2026-11-18T10:00:00Z',
  business: { id: 'biz-1', name: 'Pinturería ficticia', currency: 'ARS', default_service: 'gestion', timezone: 'America/Argentina/Buenos_Aires' },
  employee: { id: 'emp-1', name: 'Caja', role: 'cashier', code: '0001' },
  offline_policy: { enabled: true, mode: 'quick_sale_only', expires_in_hours: 24, supports_kitchen: false, supports_tables: false, supports_orders: false },
  commercial_settings: { allow_sell_without_stock: true, block_sales_if_no_open_cash_session: false, require_customer_for_sales: false },
  operation_settings: { pos_quick_sale_enabled: true, kitchen_enabled: false, tables_enabled: false, counter_orders_enabled: false },
  cash_session: null,
  categories: [],
  products: [],
  payment_methods: [],
} as unknown as StoredPosOfflineBootstrap;

const membrana = {
  id: 'prod-1', name: 'Membrana', sku: 'MEM', price: '1000.00', stock_quantity: '10.00',
  stock_min: '0.00', category_id: null, is_active: true,
} as unknown as PosProduct;

const input: OfflineSaleInput = {
  snapshot,
  cart: [{ product: membrana, quantity: 1.5 }],
  paymentMethod: 'debit',
  employee: { id: 'emp-1', code: '0001' },
};

const KEY = '99999999-9999-4999-8999-999999999999';
const T0 = Date.parse('2026-11-18T12:00:00.000Z');
const at = (ms: number) => () => new Date(T0 + ms).toISOString();

function sale(overrides: Partial<OfflineSaleQueueItem> = {}): OfflineSaleQueueItem {
  return {
    ...buildOfflineSale(input, { clientOrderId: KEY, localId: 'l-1', now: new Date(T0 - 60_000).toISOString() }),
    ...overrides,
  };
}

type Submit = (p: OfflineSalePayload) => Promise<OfflineSaleSyncResult>;
const accepted = (duplicate = false): OfflineSaleSyncResult => ({ sale: { id: 'srv-1' }, duplicate, server_id: 'srv-1' });

describe('conflicto 409 (misma clave, contenido distinto)', () => {
  let storage: InMemoryOfflineSalesStorage;
  beforeEach(() => {
    storage = new InMemoryOfflineSalesStorage();
    __resetSyncInFlightForTests();
  });
  afterEach(() => __resetSyncInFlightForTests());

  it('queda en conflicto, no synced, sin otra clave, y sobrevive a las acciones de limpieza', async () => {
    const original = sale();
    await enqueueOfflineSale(original, storage);
    const submit = vi.fn<Submit>().mockRejectedValue(
      new ApiError('Ya existe una venta registrada con esta clave y un contenido distinto.', 409, {
        error: { code: 'IDEMPOTENCY_CONFLICT', fields: ['payments'], server_id: 'srv-1' },
      }),
    );
    const run = await syncOfflineSales({ storage, submit, isOnline: true, now: at(0), leaseRenewMs: 0 });
    expect(run.conflicts).toBe(1);

    const [stored] = await listOfflineSales(storage);
    expect(stored!.status).toBe('conflict');
    expect(stored!.retryable).toBe(false);
    expect(stored!.server_id).toBeNull();
    expect(stored!.synced_at).toBeNull();
    expect(stored!.client_order_id).toBe(KEY);
    expect(stored!.sale_payload).toEqual(original.sale_payload);
    expect(stored!.sync_lease).toBeUndefined();
    expect(describeOfflineSaleError(stored!)).toContain('Revisá esta venta');

    // No se reenvía, no vuelve a pendiente, no se borra.
    await syncOfflineSales({ storage, submit, isOnline: true, now: at(1_000), leaseRenewMs: 0 });
    expect(submit).toHaveBeenCalledTimes(1);
    expect(await resetRetryableFailedOfflineSales(storage)).toBe(0);
    expect(await clearSyncedOfflineSales(storage)).toBe(0);
    expect((await listOfflineSales(storage))[0]!.status).toBe('conflict');
  });
});

describe('toma atómica entre dos sincronizadores', () => {
  let storage: InMemoryOfflineSalesStorage;
  beforeEach(() => {
    storage = new InMemoryOfflineSalesStorage();
    __resetSyncInFlightForTests();
  });
  afterEach(() => __resetSyncInFlightForTests());

  it('la pestaña B no toma una venta que A está enviando', async () => {
    await enqueueOfflineSale(sale(), storage);
    let release!: (r: OfflineSaleSyncResult) => void;
    const submitA = vi.fn<Submit>(() => new Promise((resolve) => { release = resolve; }));
    const submitB = vi.fn<Submit>().mockResolvedValue(accepted());

    const runA = syncOfflineSales({ storage, submit: submitA, isOnline: true, now: at(0), ownerId: 'A', leaseRenewMs: 0 });
    await vi.waitFor(() => expect(submitA).toHaveBeenCalledTimes(1));
    const [inFlight] = await listOfflineSales(storage);
    expect(inFlight!.status).toBe('syncing');
    expect(inFlight!.sync_lease?.owner).toBe('A');

    // B corre en otra pestaña (otro módulo: su propio guard en memoria).
    __resetSyncInFlightForTests();
    const runB = await syncOfflineSales({ storage, submit: submitB, isOnline: true, now: at(10_000), ownerId: 'B', leaseRenewMs: 0 });
    expect(runB.attempted).toBe(0);
    expect(submitB).not.toHaveBeenCalled();

    release(accepted());
    await runA;
    const [done] = await listOfflineSales(storage);
    expect(done!.status).toBe('synced');
    expect(done!.sync_lease).toBeUndefined();
  });

  it('dos sincronizadores que leen a la vez: solo uno gana la toma', async () => {
    await enqueueOfflineSale(sale(), storage);
    const submitA = vi.fn<Submit>().mockResolvedValue(accepted());
    const submitB = vi.fn<Submit>().mockResolvedValue(accepted());
    const runA = syncOfflineSales({ storage, submit: submitA, isOnline: true, now: at(0), ownerId: 'A', leaseRenewMs: 0 });
    __resetSyncInFlightForTests();
    const runB = syncOfflineSales({ storage, submit: submitB, isOnline: true, now: at(0), ownerId: 'B', leaseRenewMs: 0 });
    await Promise.all([runA, runB]);
    expect(submitA.mock.calls.length + submitB.mock.calls.length).toBe(1);
  });

  it('la renovación mantiene viva la toma de un envío largo', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    try {
      await enqueueOfflineSale(sale(), storage);
      let clockMs = 0;
      const now = () => new Date(T0 + clockMs).toISOString();
      let release!: (r: OfflineSaleSyncResult) => void;
      const submitA = vi.fn<Submit>(() => new Promise((resolve) => { release = resolve; }));
      const runA = syncOfflineSales({ storage, submit: submitA, isOnline: true, now, ownerId: 'A', leaseRenewMs: 30_000 });
      await vi.waitFor(() => expect(submitA).toHaveBeenCalledTimes(1));
      for (let i = 0; i < 6; i += 1) {
        clockMs += 30_000; // 3 minutos en total, el doble del plazo
        await vi.advanceTimersByTimeAsync(30_000);
      }
      const [held] = await listOfflineSales(storage);
      expect(isAbandonedSyncing(held!, T0 + clockMs)).toBe(false);
      __resetSyncInFlightForTests();
      const submitB = vi.fn<Submit>();
      await syncOfflineSales({ storage, submit: submitB, isOnline: true, now, ownerId: 'B', leaseRenewMs: 0 });
      expect(submitB).not.toHaveBeenCalled();
      release(accepted());
      await runA;
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('recuperación de «Sincronizando» abandonado', () => {
  let storage: InMemoryOfflineSalesStorage;
  beforeEach(() => {
    storage = new InMemoryOfflineSalesStorage();
    __resetSyncInFlightForTests();
  });
  afterEach(() => __resetSyncInFlightForTests());

  /** Estado que deja una pestaña cerrada justo después de tomar la venta. */
  function abandoned(): OfflineSaleQueueItem {
    return sale({
      status: 'syncing',
      updated_at: new Date(T0).toISOString(),
      sync_lease: { owner: 'pestana-cerrada', until: new Date(T0 + SYNC_LEASE_MS).toISOString() },
    });
  }

  it('no se retoma mientras la toma está vigente', async () => {
    await storage.add(abandoned());
    const submit = vi.fn<Submit>();
    await syncOfflineSales({ storage, submit, isOnline: true, now: at(SYNC_LEASE_MS - 1), ownerId: 'nueva', leaseRenewMs: 0 });
    expect(submit).not.toHaveBeenCalled();
  });

  it('cerrada antes de que el servidor acepte: se reenvía igual y queda synced', async () => {
    const stuck = abandoned();
    await storage.add(stuck);
    const submit = vi.fn<Submit>().mockResolvedValue(accepted(false));
    const run = await syncOfflineSales({ storage, submit, isOnline: true, now: at(SYNC_LEASE_MS + 1), ownerId: 'nueva', leaseRenewMs: 0 });
    expect(run.synced).toBe(1);
    expect(submit).toHaveBeenCalledTimes(1);
    expect(submit.mock.calls[0]![0]).toEqual(stuck.sale_payload);
    const all = await listOfflineSales(storage);
    expect(all).toHaveLength(1);
    expect(all[0]!.status).toBe('synced');
    expect(all[0]!.duplicate_ack).toBe(false);
  });

  it('el servidor aceptó y se perdió la respuesta: el reenvío se reconcilia como duplicado', async () => {
    const stuck = abandoned();
    await storage.add(stuck);
    const submit = vi.fn<Submit>().mockResolvedValue(accepted(true));
    await syncOfflineSales({ storage, submit, isOnline: true, now: at(SYNC_LEASE_MS + 1), ownerId: 'nueva', leaseRenewMs: 0 });
    expect(submit.mock.calls[0]![0].client_order_id).toBe(KEY);
    expect(submit.mock.calls[0]![0]).toEqual(stuck.sale_payload);
    const all = await listOfflineSales(storage);
    expect(all).toHaveLength(1);
    expect(all[0]!.status).toBe('synced');
    expect(all[0]!.duplicate_ack).toBe(true);
  });

  it('un error tardío de la pestaña vieja no pisa el resultado de la nueva', async () => {
    await enqueueOfflineSale(sale(), storage);
    let failA!: (e: unknown) => void;
    const submitA = vi.fn<Submit>(() => new Promise((_, reject) => { failA = reject; }));
    const runA = syncOfflineSales({ storage, submit: submitA, isOnline: true, now: at(0), ownerId: 'A', leaseRenewMs: 0 });
    await vi.waitFor(() => expect(submitA).toHaveBeenCalledTimes(1));
    __resetSyncInFlightForTests();
    const submitB = vi.fn<Submit>().mockResolvedValue(accepted(true));
    await syncOfflineSales({ storage, submit: submitB, isOnline: true, now: at(SYNC_LEASE_MS + 1), ownerId: 'B', leaseRenewMs: 0 });
    failA(new Error('Failed to fetch'));
    await runA;
    const [stored] = await listOfflineSales(storage);
    expect(stored!.status).toBe('synced');
    expect(stored!.last_error).toBeNull();
  });

  it('registros previos a TJ.1 sin toma: se usa updated_at + el plazo', () => {
    const legacy = sale({ status: 'syncing', updated_at: new Date(T0).toISOString() });
    expect(isSyncableSale(legacy, T0 + SYNC_LEASE_MS - 1)).toBe(false);
    expect(isSyncableSale(legacy, T0 + SYNC_LEASE_MS + 1)).toBe(true);
  });

  it('un `card` sin clasificar nunca se toma, aunque esté abandonado', async () => {
    const card = abandoned();
    card.sale_payload = { ...card.sale_payload, payments: [{ method: 'card', amount: '1500.00' }] };
    card.payment_snapshot = [{ method: 'card', amount: '1500.00' }];
    await storage.add(card);
    await storage.add(sale({ local_id: 'p-card', status: 'pending', sale_payload: card.sale_payload, payment_snapshot: card.payment_snapshot }));
    const submit = vi.fn<Submit>();
    await syncOfflineSales({ storage, submit, isOnline: true, now: at(SYNC_LEASE_MS * 10), ownerId: 'nueva', leaseRenewMs: 0 });
    expect(submit).not.toHaveBeenCalled();
  });
});
