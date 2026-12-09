/**
 * Bloque TJ.2 — ninguna limpieza borra una venta que el servidor no confirmó.
 *
 * - Solo `synced` se limpia; todo lo demás (pendiente, en envío, fallida
 *   reintentable o no, conflicto, «Tarjeta» sin clasificar, estado antiguo o
 *   desconocido) se conserva.
 * - Un 400 por campo (`{"payments": [...]}`) llega legible a la cola, la venta
 *   queda «Requiere revisión» con todo lo capturado, sin reenvío automático.
 *
 * Almacenamiento en memoria (copia profunda en cada lectura). La persistencia
 * en IndexedDB real se verificó aparte en el navegador (§0TJ.7).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { posApiErrorText } from '@/lib/api/pos-error';
import { posCreateSaleFromOffline } from '@/lib/api/pos';
import { buildOfflineSale, type OfflineSaleInput } from '../offline-sale-build';
import { describeOfflineSaleError } from '../offline-sale-error';
import {
  clearSyncedOfflineSales,
  enqueueOfflineSale,
  InMemoryOfflineSalesStorage,
  listOfflineSales,
  resetRetryableFailedOfflineSales,
} from '../offline-sales-store';
import { __resetSyncInFlightForTests, isSyncableSale, syncOfflineSales } from '../offline-sales-sync';
import type { OfflineSaleQueueItem, OfflineSaleStatus } from '../offline-sales-types';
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

let n = 0;
function sale(overrides: Partial<OfflineSaleQueueItem> = {}): OfflineSaleQueueItem {
  n += 1;
  const key = `aaaaaaaa-aaaa-4aaa-8aaa-${String(n).padStart(12, '0')}`;
  return { ...buildOfflineSale(input, { clientOrderId: key, localId: `l-${n}` }), ...overrides };
}

const PAYMENTS_400 = {
  payments: ['La suma de pagos (1500.00) no coincide con el total de la venta (1650.00).'],
};

describe('posApiErrorText — errores por campo (TJ.2)', () => {
  it('muestra el mensaje de payments tal cual, sin inventar la causa', () => {
    const text = posApiErrorText(PAYMENTS_400);
    expect(text).toBe('La suma de pagos (1500.00) no coincide con el total de la venta (1650.00).');
    expect(text).not.toMatch(/precio/i);
  });

  it('sigue leyendo error/detail y prioriza el mensaje estructurado', () => {
    expect(posApiErrorText({ error: { code: 'OUT_OF_STOCK', message: 'Lata: quedan 3 disponibles en Local.' } }))
      .toBe('Lata: quedan 3 disponibles en Local.');
    expect(posApiErrorText({ detail: 'No tenés permiso para crear ventas.', code: 'capability_required' }))
      .toBe('No tenés permiso para crear ventas.');
  });

  it('anidados y varios campos: acotado a dos mensajes', () => {
    expect(posApiErrorText({ items: [{ quantity: ['La cantidad debe ser mayor a cero.'] }] }))
      .toBe('La cantidad debe ser mayor a cero.');
    expect(posApiErrorText({ items: ['a'], payments: ['b'], discount: ['c'] })).toBe('a · b');
    const long = 'x'.repeat(500);
    expect(posApiErrorText({ payments: [long] })!.length).toBeLessThanOrEqual(200);
  });

  it('respuestas inesperadas: undefined (quien llama usa el genérico), nunca HTML ni trazas', () => {
    expect(posApiErrorText(null)).toBeUndefined();
    expect(posApiErrorText({})).toBeUndefined();
    expect(posApiErrorText(['lista'])).toBeUndefined();
    expect(posApiErrorText({ detail: '<html><body>502 Bad Gateway</body></html>' })).toBeUndefined();
    expect(posApiErrorText({ error: 'Traceback (most recent call last): File "x.py", line 3' })).toBeUndefined();
    expect(posApiErrorText({ payments: ['<b>x</b>'] })).toBeUndefined();
    expect(posApiErrorText({ error: { code: 'X' } })).toBeUndefined();
  });

  it('por el cliente real: el 400 de payments llega como mensaje del ApiError', async () => {
    vi.spyOn(global, 'fetch').mockResolvedValue(
      new Response(JSON.stringify(PAYMENTS_400), { status: 400, headers: { 'Content-Type': 'application/json' } }),
    );
    await expect(posCreateSaleFromOffline('tok', sale().sale_payload)).rejects.toMatchObject({
      status: 400,
      message: 'La suma de pagos (1500.00) no coincide con el total de la venta (1650.00).',
    });
    vi.restoreAllMocks();
  });
});

describe('conservación de ventas no confirmadas (TJ.2)', () => {
  let storage: InMemoryOfflineSalesStorage;
  beforeEach(() => {
    storage = new InMemoryOfflineSalesStorage();
    __resetSyncInFlightForTests();
  });
  afterEach(() => {
    __resetSyncInFlightForTests();
    vi.restoreAllMocks();
  });

  it('mezcla de estados: solo se limpian las synced', async () => {
    const card = sale({ status: 'failed', retryable: false });
    card.sale_payload = { ...card.sale_payload, payments: [{ method: 'card', amount: '1500.00' }] };
    card.payment_snapshot = [{ method: 'card', amount: '1500.00' }];
    const rows: OfflineSaleQueueItem[] = [
      sale({ status: 'synced', server_id: 'srv-1', synced_at: '2026-11-18T11:00:00Z' }),
      sale({ status: 'synced', server_id: 'srv-2', synced_at: '2026-11-18T11:00:00Z' }),
      sale({ status: 'pending' }),
      sale({ status: 'syncing', sync_lease: { owner: 'otra', until: '2099-01-01T00:00:00Z' } }),
      sale({ status: 'failed', retryable: true, last_error: 'Sin conexión' }),
      sale({ status: 'failed', retryable: false, last_error: 'La suma de pagos no coincide' }),
      sale({ status: 'conflict', retryable: false }),
      card,
      // Estado que esta versión no conoce (registro de otra versión de la app).
      sale({ status: 'archived' as unknown as OfflineSaleStatus }),
    ];
    for (const row of rows) await storage.add(row);

    expect(await clearSyncedOfflineSales(storage)).toBe(2);
    const left = await listOfflineSales(storage);
    expect(left).toHaveLength(7);
    expect(left.some((s) => s.status === 'synced')).toBe(false);
    for (const original of rows.filter((r) => r.status !== 'synced')) {
      expect(left.find((s) => s.local_id === original.local_id)).toEqual(original);
    }
    // El estado desconocido tampoco se envía.
    const unknown = left.find((s) => (s.status as string) === 'archived')!;
    expect(isSyncableSale(unknown)).toBe(false);
  });

  it('rechazo de validación: conserva todo lo capturado, «Requiere revisión», sin reenvío ni clave nueva', async () => {
    const original = sale();
    await enqueueOfflineSale(original, storage);
    const submit = vi.fn(async () => {
      throw Object.assign(new Error(posApiErrorText(PAYMENTS_400)!), { status: 400 });
    });

    await syncOfflineSales({ storage, submit, isOnline: true, leaseRenewMs: 0 });
    const [failed] = await listOfflineSales(storage);
    expect(failed!.status).toBe('failed');
    expect(failed!.retryable).toBe(false);
    expect(failed!.last_error).toBe('La suma de pagos (1500.00) no coincide con el total de la venta (1650.00).');
    // Clave, productos, cantidades, precios capturados, pagos y totales intactos.
    expect(failed!.client_order_id).toBe(original.client_order_id);
    expect(failed!.sale_payload).toEqual(original.sale_payload);
    expect(failed!.sale_payload.items).toEqual([{ product: 'prod-1', quantity: '1.5', unit_price: '1000.00' }]);
    expect(failed!.payment_snapshot).toEqual(original.payment_snapshot);
    expect(failed!.totals_snapshot).toEqual(original.totals_snapshot);
    const message = describeOfflineSaleError(failed!)!;
    expect(message).toContain('La suma de pagos (1500.00) no coincide');
    expect(message).toContain('Requiere revisión');
    expect(message).not.toMatch(/precio/i);

    // Ni el motor, ni «Reintentar errores», ni la limpieza la tocan.
    await syncOfflineSales({ storage, submit, isOnline: true, leaseRenewMs: 0 });
    expect(submit).toHaveBeenCalledTimes(1);
    expect(await resetRetryableFailedOfflineSales(storage)).toBe(0);
    expect(await clearSyncedOfflineSales(storage)).toBe(0);
    const [after] = await listOfflineSales(storage);
    expect(after).toEqual(failed);
  });

  it('una falla no reintentable nunca promete reintento automático', () => {
    const msg = describeOfflineSaleError(
      sale({ status: 'failed', retryable: false, last_error: 'Error de red raro' }),
    )!;
    expect(msg).not.toContain('Se reintentará');
    expect(msg).toContain('Requiere revisión');
    expect(describeOfflineSaleError(sale({ status: 'failed', retryable: true, last_error: 'Sin conexión' })))
      .toBe('Error de red al sincronizar. Se reintentará automáticamente.');
  });

  it('caja cerrada no se confunde con sesión POS vencida', () => {
    expect(
      describeOfflineSaleError(
        sale({ status: 'failed', retryable: false, last_error: 'Necesitás abrir una sesión de caja para registrar la venta.' }),
      ),
    ).toContain('La caja está cerrada');
  });
});
