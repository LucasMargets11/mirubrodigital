/**
 * Bloque OT — venta offline cobrada con «Otro»: se guarda, se envía y se
 * reintenta como `other` (nunca `account`), con el mismo client_order_id.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { buildOfflineSale, OFFLINE_PAYMENT_LABELS, type OfflineSaleInput } from '../offline-sale-build';
import { InMemoryOfflineSalesStorage, enqueueOfflineSale, listOfflineSales } from '../offline-sales-store';
import { syncOfflineSales, __resetSyncInFlightForTests } from '../offline-sales-sync';
import type { OfflineSalePayload, OfflineSaleSyncResult } from '../offline-sales-types';
import type { StoredPosOfflineBootstrap } from '../types';
import type { PosProduct } from '@/types/pos-cash';
import { posCreateSaleFromOffline } from '@/lib/api/pos';

const snapshot = {
  bootstrap_version: 1,
  generated_at: '2026-11-17T10:00:00Z',
  saved_at: '2026-11-17T10:00:00Z',
  business: { id: 'biz-1', name: 'Pinturería ficticia', currency: 'ARS', default_service: 'counter', timezone: 'America/Argentina/Buenos_Aires' },
  employee: { id: 'emp-1', name: 'Caja', role: 'cashier', code: '0001' },
  offline_policy: { enabled: true, mode: 'quick_sale_only', expires_in_hours: 24, supports_kitchen: false, supports_tables: false, supports_orders: false },
  commercial_settings: { allow_sell_without_stock: true, block_sales_if_no_open_cash_session: false, require_customer_for_sales: false },
  operation_settings: { pos_quick_sale_enabled: true, kitchen_enabled: false, tables_enabled: false, counter_orders_enabled: false },
  cash_session: null,
  categories: [],
  products: [],
  payment_methods: [{ code: 'other', label: 'Otro' }],
} as unknown as StoredPosOfflineBootstrap;

const product = {
  id: 'prod-1', name: 'Rodillo', sku: 'ROD', price: '1000.00', stock_quantity: '5.00',
  stock_min: '0.00', category_id: null, is_active: true,
} as unknown as PosProduct;

function input(): OfflineSaleInput {
  return {
    snapshot,
    cart: [{ product, quantity: 1 }],
    paymentMethod: 'other',
    employee: { id: 'emp-1', code: '0001' },
  };
}

describe('offline — «Otro»', () => {
  let storage: InMemoryOfflineSalesStorage;

  beforeEach(() => {
    storage = new InMemoryOfflineSalesStorage();
    __resetSyncInFlightForTests();
  });

  afterEach(() => {
    __resetSyncInFlightForTests();
    vi.restoreAllMocks();
  });

  it('se rotula «Otro» y se guarda como `other`', async () => {
    expect(OFFLINE_PAYMENT_LABELS.other).toBe('Otro');
    const sale = buildOfflineSale(input(), { clientOrderId: '33333333-3333-4333-8333-333333333333', localId: 'l-1' });
    expect(sale.sale_payload.payments).toEqual([{ method: 'other', amount: '1000.00' }]);
    expect(sale.payment_snapshot).toEqual([{ method: 'other', amount: '1000.00' }]);
    await enqueueOfflineSale(sale, storage);
    const [stored] = await listOfflineSales(storage);
    expect(stored!.sale_payload.payments[0]!.method).toBe('other');
  });

  it('se envía al endpoint POS como `other`', async () => {
    const sale = buildOfflineSale(input(), { clientOrderId: '44444444-4444-4444-8444-444444444444' });
    const fetchSpy = vi.spyOn(global, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ sale: { id: 'srv-1' }, duplicate: false }), {
        status: 201, headers: { 'Content-Type': 'application/json' },
      }),
    );
    await posCreateSaleFromOffline('tok', sale.sale_payload);
    const body = JSON.parse(String(fetchSpy.mock.calls[0]![1]!.body));
    expect(body.payments).toEqual([{ method: 'other', amount: '1000.00' }]);
    expect(JSON.stringify(body)).not.toContain('account');
  });

  it('reintento tras corte: misma clave y mismo medio, sin reenviar después de sincronizar', async () => {
    await enqueueOfflineSale(buildOfflineSale(input(), { clientOrderId: '55555555-5555-4555-8555-555555555555' }), storage);
    const submit = vi
      .fn<(p: OfflineSalePayload) => Promise<OfflineSaleSyncResult>>()
      .mockRejectedValueOnce(new Error('Failed to fetch'))
      .mockResolvedValueOnce({ sale: { id: 'srv-1' }, duplicate: true, server_id: 'srv-1' });
    await syncOfflineSales({ storage, submit, isOnline: true });
    await syncOfflineSales({ storage, submit, isOnline: true });
    await syncOfflineSales({ storage, submit, isOnline: true });
    expect(submit).toHaveBeenCalledTimes(2);
    expect(submit.mock.calls[1]![0].client_order_id).toBe('55555555-5555-4555-8555-555555555555');
    expect(submit.mock.calls[1]![0].payments).toEqual([{ method: 'other', amount: '1000.00' }]);
    const [stored] = await listOfflineSales(storage);
    expect(stored!.status).toBe('synced');
  });
});
