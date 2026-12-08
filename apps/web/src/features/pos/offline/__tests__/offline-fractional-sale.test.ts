/**
 * Bloque VF — venta fraccionada offline: validación con el snapshot, venta
 * guardada en la cola, payload de sincronización y reintentos.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { buildOfflineSale, validateOfflineSale, type OfflineSaleInput } from '../offline-sale-build';
import { InMemoryOfflineSalesStorage, enqueueOfflineSale, listOfflineSales } from '../offline-sales-store';
import { syncOfflineSales, __resetSyncInFlightForTests } from '../offline-sales-sync';
import type { OfflineSalePayload, OfflineSaleSyncResult } from '../offline-sales-types';
import type { StoredPosOfflineBootstrap } from '../types';
import type { PosProduct } from '@/types/pos-cash';
import { posCreateSaleFromOffline } from '@/lib/api/pos';

function snapshot(
  product: { price: string; available_stock?: string; current_stock: string },
  allowSellWithoutStock = false,
): StoredPosOfflineBootstrap {
  return {
    bootstrap_version: 1,
    generated_at: '2026-11-17T10:00:00Z',
    saved_at: '2026-11-17T10:00:00Z',
    business: {
      id: 'biz-1',
      name: 'Pinturería ficticia',
      currency: 'ARS',
      default_service: 'counter',
      timezone: 'America/Argentina/Buenos_Aires',
    },
    employee: { id: 'emp-1', name: 'Caja', role: 'cashier', code: '0001' },
    offline_policy: {
      enabled: true,
      mode: 'quick_sale_only',
      expires_in_hours: 24,
      supports_kitchen: false,
      supports_tables: false,
      supports_orders: false,
    },
    commercial_settings: {
      allow_sell_without_stock: allowSellWithoutStock,
      block_sales_if_no_open_cash_session: false,
      require_customer_for_sales: false,
    },
    operation_settings: {
      pos_quick_sale_enabled: true,
      kitchen_enabled: false,
      tables_enabled: false,
      counter_orders_enabled: false,
    },
    cash_session: null,
    categories: [],
    products: [
      {
        id: 'prod-mem',
        name: 'Membrana',
        sku: 'MEM',
        barcode: '',
        category_id: null,
        stock_min: '0',
        is_active: true,
        ...product,
      },
    ],
    payment_methods: [{ code: 'cash', label: 'Efectivo' }],
  } as StoredPosOfflineBootstrap;
}

function posProduct(price: string): PosProduct {
  return {
    id: 'prod-mem',
    name: 'Membrana',
    sku: 'MEM',
    price,
    stock_quantity: '2.00',
    stock_min: '0.00',
    category_id: null,
    is_active: true,
  } as PosProduct;
}

function input(quantity: number, snap: StoredPosOfflineBootstrap, price = '1000.00'): OfflineSaleInput {
  return {
    snapshot: snap,
    cart: [{ product: posProduct(price), quantity }],
    paymentMethod: 'cash',
    employee: { id: 'emp-1', code: '0001' },
  };
}

describe('offline — validación con el snapshot (guía; decide el servidor)', () => {
  const snap = snapshot({ price: '1000.00', current_stock: '2.00', available_stock: '1.25' });

  it('1,25 sobre disponible 1,25 es válido; 1,26 no', () => {
    expect(validateOfflineSale(input(1.25, snap))).toEqual({ ok: true });
    const rejected = validateOfflineSale(input(1.26, snap));
    expect(rejected.ok).toBe(false);
  });

  it('renglones repetidos se suman exactos (0,6 + 0,65 = 1,25)', () => {
    const cart = [
      { product: posProduct('1000.00'), quantity: 0.6 },
      { product: posProduct('1000.00'), quantity: 0.65 },
    ];
    expect(validateOfflineSale({ ...input(1, snap), cart })).toEqual({ ok: true });
  });

  it('con «vender sin stock» no limita por el snapshot', () => {
    const allow = snapshot({ price: '1000.00', current_stock: '0', available_stock: '0' }, true);
    expect(validateOfflineSale(input(1.5, allow))).toEqual({ ok: true });
  });
});

describe('offline — venta guardada', () => {
  it('guarda la fracción como texto exacto y el pago con la regla del servidor', async () => {
    const snap = snapshot({ price: '333.33', current_stock: '10', available_stock: '10' });
    const sale = buildOfflineSale(input(1.5, snap, '333.33'), {
      now: '2026-11-17T11:00:00.000Z',
      clientOrderId: '11111111-1111-4111-8111-111111111111',
      localId: 'local-1',
    });
    expect(sale.sale_payload.items).toEqual([
      { product: 'prod-mem', quantity: '1.5', unit_price: '333.33' },
    ]);
    // 499,995 → 500,00 (ROUND_HALF_UP), no "499.99" del float.
    expect(sale.sale_payload.payments).toEqual([{ method: 'cash', amount: '500.00' }]);
    expect(sale.totals_snapshot).toMatchObject({ subtotal: '500.00', total: '500.00', item_count: 1.5 });

    // Persistir y recuperar conserva la fracción.
    const storage = new InMemoryOfflineSalesStorage();
    await enqueueOfflineSale(sale, storage);
    const [stored] = await listOfflineSales(storage);
    expect(stored!.sale_payload.items[0]!.quantity).toBe('1.5');
  });

  it('una venta entera se guarda igual que antes ("1")', () => {
    const snap = snapshot({ price: '1000.00', current_stock: '10' });
    const sale = buildOfflineSale(input(1, snap));
    expect(sale.sale_payload.items[0]!.quantity).toBe('1');
    expect(sale.sale_payload.payments[0]!.amount).toBe('1000.00');
  });
});

describe('offline — sincronización', () => {
  let storage: InMemoryOfflineSalesStorage;

  beforeEach(() => {
    storage = new InMemoryOfflineSalesStorage();
    __resetSyncInFlightForTests();
  });

  afterEach(() => {
    __resetSyncInFlightForTests();
    vi.restoreAllMocks();
  });

  async function queued(quantity: number) {
    const snap = snapshot({ price: '1000.00', current_stock: '10', available_stock: '10' });
    const sale = buildOfflineSale(input(quantity, snap), {
      clientOrderId: '22222222-2222-4222-8222-222222222222',
      localId: 'local-2',
    });
    await enqueueOfflineSale(sale, storage);
    return sale;
  }

  it('envía la misma cantidad y el mismo client_order_id al endpoint POS', async () => {
    const sale = await queued(1.5);
    const fetchSpy = vi.spyOn(global, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ sale: { id: 'srv-1' }, duplicate: false }), {
        status: 201,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    await posCreateSaleFromOffline('tok', sale.sale_payload);
    const [url, init] = fetchSpy.mock.calls[0]!;
    expect(String(url)).toContain('/api/v1/pos/sales/');
    const body = JSON.parse(String(init!.body));
    expect(body.items).toEqual([{ product_id: 'prod-mem', quantity: '1.5' }]);
    expect(body.client_order_id).toBe('22222222-2222-4222-8222-222222222222');
    expect(body.payments).toEqual([{ method: 'cash', amount: '1500.00' }]);
  });

  it('un rechazo por stock (400) no la marca sincronizada', async () => {
    await queued(1.5);
    const error = Object.assign(new Error('Membrana: quedan 1,25 disponibles en Local.'), { status: 400 });
    const submit = vi.fn<(p: OfflineSalePayload) => Promise<OfflineSaleSyncResult>>().mockRejectedValue(error);
    const result = await syncOfflineSales({ storage, submit, isOnline: true });
    expect(result.synced).toBe(0);
    const [stored] = await listOfflineSales(storage);
    expect(stored!.status).toBe('failed');
    expect(stored!.synced_at).toBeNull();
    expect(submit.mock.calls[0]![0].items[0]!.quantity).toBe('1.5');
  });

  it('el reintento de una venta aceptada usa la misma clave y no reenvía tras sincronizar', async () => {
    await queued(1.5);
    const submit = vi
      .fn<(p: OfflineSalePayload) => Promise<OfflineSaleSyncResult>>()
      .mockRejectedValueOnce(new Error('Failed to fetch'))
      .mockResolvedValueOnce({ sale: { id: 'srv-1' }, duplicate: true, server_id: 'srv-1' });
    await syncOfflineSales({ storage, submit, isOnline: true });
    await syncOfflineSales({ storage, submit, isOnline: true });
    await syncOfflineSales({ storage, submit, isOnline: true });
    expect(submit).toHaveBeenCalledTimes(2);
    expect(submit.mock.calls[0]![0].client_order_id).toBe(submit.mock.calls[1]![0].client_order_id);
    expect(submit.mock.calls[1]![0].items[0]!.quantity).toBe('1.5');
    const [stored] = await listOfflineSales(storage);
    expect(stored!.status).toBe('synced');
  });
});
