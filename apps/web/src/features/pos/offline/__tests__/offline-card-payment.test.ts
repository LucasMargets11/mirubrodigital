/**
 * Bloque TJ — la venta offline registra Débito o Crédito; los pendientes
 * antiguos `card` exigen clasificación explícita antes de sincronizar.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  buildOfflineSale,
  OFFLINE_PAYMENT_LABELS,
  OFFLINE_PAYMENT_METHODS,
  validateOfflineSale,
  type OfflineSaleInput,
} from '../offline-sale-build';
import {
  canClassifyCardPayment,
  classifyLegacyCardPayment,
  requiresPaymentClassification,
} from '../offline-payment-classification';
import {
  classifyOfflineSalePayment,
  clearSyncedOfflineSales,
  enqueueOfflineSale,
  InMemoryOfflineSalesStorage,
  listOfflineSales,
  resetRetryableFailedOfflineSales,
} from '../offline-sales-store';
import {
  __resetSyncInFlightForTests,
  isSyncableSale,
  syncOfflineSales,
} from '../offline-sales-sync';
import { describeOfflineSaleError, describeOfflineSalePayments } from '../offline-sale-error';
import type {
  OfflineSalePayload,
  OfflineSaleQueueItem,
  OfflineSaleSyncResult,
  OfflinePaymentMethodCode,
} from '../offline-sales-types';
import type { StoredPosOfflineBootstrap } from '../types';
import type { PosProduct } from '@/types/pos-cash';
import { posCreateSaleFromOffline } from '@/lib/api/pos';

/** Snapshot descargado ANTES de TJ: todavía publica `card`. */
const oldSnapshot = {
  bootstrap_version: 1,
  generated_at: '2026-11-17T10:00:00Z',
  saved_at: '2026-11-17T10:00:00Z',
  business: { id: 'biz-1', name: 'Pinturería ficticia', currency: 'ARS', default_service: 'gestion', timezone: 'America/Argentina/Buenos_Aires' },
  employee: { id: 'emp-1', name: 'Caja', role: 'cashier', code: '0001' },
  offline_policy: { enabled: true, mode: 'quick_sale_only', expires_in_hours: 24, supports_kitchen: false, supports_tables: false, supports_orders: false },
  commercial_settings: { allow_sell_without_stock: true, block_sales_if_no_open_cash_session: false, require_customer_for_sales: false },
  operation_settings: { pos_quick_sale_enabled: true, kitchen_enabled: false, tables_enabled: false, counter_orders_enabled: false },
  cash_session: { id: 'cash-1', status: 'open', opened_at: null, register_name: 'Caja 1' },
  categories: [],
  products: [],
  payment_methods: [
    { code: 'cash', label: 'Efectivo' },
    { code: 'transfer', label: 'Transferencia' },
    { code: 'card', label: 'Tarjeta' },
    { code: 'other', label: 'Otro' },
  ],
} as unknown as StoredPosOfflineBootstrap;

const membrana = {
  id: 'prod-1', name: 'Membrana', sku: 'MEM', price: '1000.00', stock_quantity: '10.00',
  stock_min: '0.00', category_id: null, is_active: true,
} as unknown as PosProduct;

function input(method: OfflinePaymentMethodCode, quantity = 1.5): OfflineSaleInput {
  return {
    snapshot: oldSnapshot,
    cart: [{ product: membrana, quantity }],
    paymentMethod: method,
    employee: { id: 'emp-1', code: '0001' },
  };
}

/** Pendiente tal como lo guardaba la versión anterior a TJ. */
function legacyCardSale(overrides: Partial<OfflineSaleQueueItem> = {}): OfflineSaleQueueItem {
  const sale = buildOfflineSale(input('cash'), {
    clientOrderId: '77777777-7777-4777-8777-777777777777',
    localId: 'legacy-1',
    now: '2026-11-16T12:00:00.000Z',
  });
  return {
    ...sale,
    sale_payload: { ...sale.sale_payload, payments: [{ method: 'card', amount: '1500.00' }] },
    payment_snapshot: [{ method: 'card', amount: '1500.00' }],
    ...overrides,
  };
}

const ok = (id: string): OfflineSaleSyncResult => ({ sale: { id }, duplicate: false, server_id: id });

describe('offline — Débito y Crédito (bloque TJ)', () => {
  let storage: InMemoryOfflineSalesStorage;

  beforeEach(() => {
    storage = new InMemoryOfflineSalesStorage();
    __resetSyncInFlightForTests();
  });

  afterEach(() => {
    __resetSyncInFlightForTests();
    vi.restoreAllMocks();
  });

  it('ofrece los valores canónicos aunque el snapshot antiguo liste `card`', () => {
    expect(OFFLINE_PAYMENT_METHODS).toEqual(['cash', 'transfer', 'debit', 'credit', 'other']);
    expect(OFFLINE_PAYMENT_METHODS).not.toContain('card');
    expect(OFFLINE_PAYMENT_LABELS.debit).toBe('Débito');
    expect(OFFLINE_PAYMENT_LABELS.credit).toBe('Crédito');
    // El snapshot viejo sigue sirviendo para vender; no impone `card`.
    expect(validateOfflineSale(input('debit'))).toEqual({ ok: true });
    expect(
      validateOfflineSale({ ...input('debit'), paymentMethod: 'card' as unknown as OfflinePaymentMethodCode }),
    ).toEqual({ ok: false, message: 'Método de pago no disponible en modo offline.' });
  });

  it.each(['debit', 'credit'] as const)(
    'venta nueva con %s: cantidad fraccionada, total exacto, guardar, recuperar y enviar',
    async (method) => {
      const sale = buildOfflineSale(input(method), {
        clientOrderId: '11111111-1111-4111-8111-111111111111',
        localId: 'l-1',
      });
      expect(sale.sale_payload.items).toEqual([{ product: 'prod-1', quantity: '1.5', unit_price: '1000.00' }]);
      expect(sale.sale_payload.payments).toEqual([{ method, amount: '1500.00' }]);
      expect(sale.totals_snapshot.total).toBe('1500.00');
      expect(requiresPaymentClassification(sale)).toBe(false);

      await enqueueOfflineSale(sale, storage);
      const [stored] = await listOfflineSales(storage);
      expect(stored).toEqual(sale);
      expect(isSyncableSale(stored!)).toBe(true);

      // Cuerpo final que recibe POST /api/v1/pos/sales/.
      const fetchSpy = vi.spyOn(global, 'fetch').mockResolvedValue(
        new Response(JSON.stringify(ok('srv-1')), { status: 201, headers: { 'Content-Type': 'application/json' } }),
      );
      await posCreateSaleFromOffline('tok', stored!.sale_payload);
      const body = JSON.parse(String(fetchSpy.mock.calls[0]![1]!.body));
      expect(body).toEqual({
        client_order_id: '11111111-1111-4111-8111-111111111111',
        items: [{ product_id: 'prod-1', quantity: '1.5' }],
        payments: [{ method, amount: '1500.00' }],
        notes: 'Venta offline',
        source: 'pos_offline',
      });
    },
  );

  it('reintento tras corte: misma clave y medio; no se reenvía una vez sincronizada', async () => {
    await enqueueOfflineSale(
      buildOfflineSale(input('debit'), { clientOrderId: '22222222-2222-4222-8222-222222222222' }),
      storage,
    );
    const submit = vi
      .fn<(p: OfflineSalePayload) => Promise<OfflineSaleSyncResult>>()
      .mockRejectedValueOnce(new Error('Failed to fetch'))
      .mockResolvedValueOnce({ sale: { id: 'srv-1' }, duplicate: true, server_id: 'srv-1' });
    await syncOfflineSales({ storage, submit, isOnline: true });
    await syncOfflineSales({ storage, submit, isOnline: true });
    await syncOfflineSales({ storage, submit, isOnline: true });
    expect(submit).toHaveBeenCalledTimes(2);
    expect(submit.mock.calls[0]![0]).toEqual(submit.mock.calls[1]![0]);
    const [stored] = await listOfflineSales(storage);
    expect(stored!.status).toBe('synced');
    expect(stored!.duplicate_ack).toBe(true);
    expect(stored!.server_id).toBe('srv-1');
  });

  it('otros medios conservan su comportamiento', () => {
    for (const method of ['cash', 'transfer', 'other'] as const) {
      const sale = buildOfflineSale(input(method, 1));
      expect(sale.sale_payload.payments).toEqual([{ method, amount: '1000.00' }]);
      expect(requiresPaymentClassification(sale)).toBe(false);
    }
  });
});

describe('offline — pendiente antiguo `card` (bloque TJ)', () => {
  let storage: InMemoryOfflineSalesStorage;

  beforeEach(() => {
    storage = new InMemoryOfflineSalesStorage();
    __resetSyncInFlightForTests();
  });

  afterEach(() => __resetSyncInFlightForTests());

  it('sin evidencia del tipo: requiere selección y nunca se envía', async () => {
    const pending = legacyCardSale();
    // Lo único que conserva: medio `card` + importe. Nada distingue débito de crédito.
    expect(pending.sale_payload.payments).toEqual([{ method: 'card', amount: '1500.00' }]);
    expect(requiresPaymentClassification(pending)).toBe(true);
    expect(isSyncableSale(pending)).toBe(false);
    expect(describeOfflineSaleError(pending)).toContain('Elegí el medio');
    expect(describeOfflineSalePayments(pending.payment_snapshot)).toBe('Tarjeta (sin clasificar)');

    await storage.add(pending);
    const submit = vi.fn<(p: OfflineSalePayload) => Promise<OfflineSaleSyncResult>>();
    const run = await syncOfflineSales({ storage, submit, isOnline: true });
    expect(run.attempted).toBe(0);
    expect(submit).not.toHaveBeenCalled();
    const [stored] = await listOfflineSales(storage);
    expect(stored).toEqual(pending);
  });

  it('el 400 viejo (`failed`, no reintentable) tampoco se borra con «Limpiar historial» ni se reintenta solo', async () => {
    const failed = legacyCardSale({ status: 'failed', retryable: false, sync_attempts: 1, last_error: 'payments: «card» no es una opción válida.' });
    await storage.add(failed);
    await storage.add(legacyCardSale({ local_id: 'synced-1', client_order_id: 'x', status: 'synced', sale_payload: { ...failed.sale_payload, payments: [{ method: 'debit', amount: '1500.00' }] } }));
    expect(await clearSyncedOfflineSales(storage)).toBe(1);
    expect(await resetRetryableFailedOfflineSales(storage)).toBe(0);
    const left = await listOfflineSales(storage);
    expect(left.map((s) => s.local_id)).toEqual(['legacy-1']);
    expect(describeOfflineSaleError(left[0]!)).toContain('débito o crédito');
  });

  it('selección explícita: conserva identidad, renglones e importes y sincroniza una vez', async () => {
    const failed = legacyCardSale({ status: 'failed', retryable: false, sync_attempts: 1, last_error: 'rechazada' });
    await storage.add(failed);
    expect(canClassifyCardPayment(failed)).toBe(true);

    const classified = await classifyOfflineSalePayment('legacy-1', 'credit', storage, '2026-11-18T09:00:00.000Z');
    expect(classified.client_order_id).toBe(failed.client_order_id);
    expect(classified.sale_payload.client_order_id).toBe(failed.sale_payload.client_order_id);
    expect(classified.sale_payload.items).toEqual(failed.sale_payload.items);
    expect(classified.totals_snapshot).toEqual(failed.totals_snapshot);
    expect(classified.sale_payload.payments).toEqual([{ method: 'credit', amount: '1500.00' }]);
    expect(classified.payment_snapshot).toEqual([{ method: 'credit', amount: '1500.00' }]);
    expect(classified.payment_classification).toEqual({
      original_method: 'card', classified_method: 'credit', classified_at: '2026-11-18T09:00:00.000Z',
    });
    expect(classified.status).toBe('pending');
    expect(classified.sync_attempts).toBe(1);
    expect(classified.created_at).toBe(failed.created_at);

    const submit = vi
      .fn<(p: OfflineSalePayload) => Promise<OfflineSaleSyncResult>>()
      .mockResolvedValue(ok('srv-9'));
    await syncOfflineSales({ storage, submit, isOnline: true });
    await syncOfflineSales({ storage, submit, isOnline: true });
    expect(submit).toHaveBeenCalledTimes(1);
    expect(submit.mock.calls[0]![0].client_order_id).toBe('77777777-7777-4777-8777-777777777777');
    expect(submit.mock.calls[0]![0].payments).toEqual([{ method: 'credit', amount: '1500.00' }]);
    const [stored] = await listOfflineSales(storage);
    expect(stored!.status).toBe('synced');
  });

  it('venta ya aceptada / respuesta perdida tras clasificar: se reconcilia como duplicada', async () => {
    await storage.add(legacyCardSale());
    await classifyOfflineSalePayment('legacy-1', 'debit', storage);
    const submit = vi
      .fn<(p: OfflineSalePayload) => Promise<OfflineSaleSyncResult>>()
      .mockRejectedValueOnce(new Error('Failed to fetch')) // el servidor la creó, la respuesta se perdió
      .mockResolvedValueOnce({ sale: { id: 'srv-1' }, duplicate: true, server_id: 'srv-1' });
    await syncOfflineSales({ storage, submit, isOnline: true });
    const [afterCut] = await listOfflineSales(storage);
    expect(afterCut!.status).toBe('pending'); // incierto: se conserva
    await syncOfflineSales({ storage, submit, isOnline: true });
    expect(submit.mock.calls[0]![0]).toEqual(submit.mock.calls[1]![0]);
    const [stored] = await listOfflineSales(storage);
    expect(stored!.status).toBe('synced');
    expect(stored!.duplicate_ack).toBe(true);
  });

  it('no se puede reclasificar una venta ya sincronizada, en curso o sin `card`', () => {
    const synced = legacyCardSale({ status: 'synced' });
    expect(requiresPaymentClassification(synced)).toBe(false);
    expect(() => classifyLegacyCardPayment(synced, 'debit')).toThrow();
    expect(() => classifyLegacyCardPayment(legacyCardSale({ status: 'syncing' }), 'debit')).toThrow();
    const debit = buildOfflineSale(input('debit'));
    expect(() => classifyLegacyCardPayment(debit, 'credit')).toThrow();
    expect(() =>
      classifyLegacyCardPayment(legacyCardSale(), 'cash' as unknown as 'debit'),
    ).toThrow();
  });
});
