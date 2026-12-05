/**
 * Bloque OT — «Otro» en la Caja con SplitPaymentPanel real dentro de
 * PosNewSalePage. Mocks de infraestructura copiados de pos-new-sale-page.test.tsx.
 */
import React from 'react';
import {
  fireEvent,
  render,
  screen,
  waitFor,
} from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { PosProduct } from '@/types/pos-cash';
import { PosNewSalePage } from '../components/PosNewSalePage';

const mocks = vi.hoisted(() => ({
  routerPush: vi.fn(),
  product: null as unknown,
  routerReplace: vi.fn(),
  createSaleMutateAsync: vi.fn(),
  createCounterOrderMutateAsync: vi.fn(),
  handleError: vi.fn((err: unknown) => (err instanceof Error ? err.message : 'Error inesperado.')),
  useRestaurantOperationSettings: vi.fn(),
  offlineCatalog: {
    isOffline: false,
    status: 'online' as string,
    snapshot: null as unknown,
    savedAt: null as string | null,
    products: [] as unknown[],
    categories: [] as unknown[],
    paymentMethods: [] as unknown[],
    canBuildCart: false,
  },
  operationSettings: {
    tables_enabled: true,
    kitchen_enabled: true,
    counter_orders_enabled: true,
    pos_quick_sale_enabled: true,
    allow_pickup_orders: true,
    allow_dine_in_orders: true,
    allow_delivery_orders: false,
    default_pos_mode: 'quick_sale' as 'quick_sale' | 'kitchen_order',
  },
}));

const productFixture: PosProduct = {
  id: 'prod-1',
  name: 'Membrana adhesiva',
  sku: 'MEM-1',
  price: '1000.00',
  stock_quantity: '10.00',
  stock_min: '1.00',
  category_id: 'cat-1',
  is_active: true,
};

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.routerPush, replace: mocks.routerReplace }),
}));

vi.mock('../context', () => ({
  useEmployeeSession: () => ({
    session: {
      status: 'authenticated' as const,
      token: 'tok-pos',
      employee: {
        id: 'emp-1',
        employee_code: 'EMP-001',
        display_name: 'Caja',
        full_name: 'Caja Uno',
        role_type: 'cashier' as const,
        branch: 1,
        branch_name: 'Centro',
        status: 'active' as const,
        must_change_pin: false,
        business_id: 1,
        business_name: 'Demo',
      },
      mustChangePin: false,
    },
  }),
}));

vi.mock('../cash-hooks', () => ({
  usePosCreateSale: () => ({
    mutateAsync: mocks.createSaleMutateAsync,
    isPending: false,
  }),
  usePosCreateCounterOrder: () => ({
    mutateAsync: mocks.createCounterOrderMutateAsync,
    isPending: false,
  }),
  usePosErrorHandler: () => mocks.handleError,
}));

vi.mock('@/features/resto/hooks', () => ({
  useRestaurantOperationSettings: () => {
    mocks.useRestaurantOperationSettings();
    return {
      data: mocks.operationSettings,
      isLoading: false,
      isError: false,
    };
  },
  getEffectiveRestaurantOperationSettings: (value: unknown) => value,
}));

vi.mock('@/features/pos/offline/pos-operation-settings', () => ({
  usePosOperationSettings: () => mocks.operationSettings,
}));

vi.mock('@/features/pos/offline/offline-catalog', () => ({
  usePosOfflineCatalog: () => mocks.offlineCatalog,
}));

vi.mock('@/features/pos/offline/OfflineProductCatalogPanel', () => ({
  OfflineProductCatalogPanel: () => <div data-testid="offline-catalog-panel" />,
}));

vi.mock('@/features/pos/offline/offline-sales-hooks', () => ({
  usePosCaptureOfflineSale: () => ({ mutateAsync: vi.fn(), isPending: false }),
  usePosOfflineSalesCount: () => 0,
  OfflineSaleValidationError: class OfflineSaleValidationError extends Error {},
}));

vi.mock('@/features/pos/offline/offline-guard', () => ({
  usePosOfflineGuard: () => ({
    isOffline: false,
    snapshot: null,
    savedAt: null,
    expiry: {
      expiresAt: null,
      isExpired: false,
      isExpiringSoon: false,
      hoursUntilExpiry: null,
    },
    unsyncedCount: 0,
    atPendingLimit: false,
    blockReason: null,
    warningMessage: null,
  }),
}));

vi.mock('@/features/pos/offline/OfflineContingencyNotice', () => ({
  OfflineContingencyNotice: () => <div data-testid="offline-contingency-notice" />,
}));

vi.mock('@/features/pos/offline/offline-sales-panel', () => ({
  OfflineSalesPanel: () => <div data-testid="offline-sales-panel" />,
}));

vi.mock('../components/ProductSearchPanel', () => ({
  ProductSearchPanel: () => <div data-testid="product-search-panel" />,
}));

vi.mock('../components/ProductCatalogPanel', () => ({
  ProductCatalogPanel: ({ onAdd }: { onAdd: (product: PosProduct) => void }) => (
    <button type="button" onClick={() => onAdd((mocks.product as PosProduct | null) ?? productFixture)}>
      Agregar producto fixture
    </button>
  ),
}));

vi.mock('../components/CustomerPanel', () => ({
  CustomerPanel: () => <div data-testid="customer-panel" />,
}));

vi.mock('../components/DiscountPanel', () => ({
  DiscountPanel: () => <div data-testid="discount-panel" />,
}));

// SplitPaymentPanel y toApiPaymentLineMethod son los reales.

vi.mock('../components/SaleSummaryCard', () => ({
  SaleSummaryCard: (props: {
    confirmLabel?: string;
    disabled: boolean;
    isPending: boolean;
    onConfirm: () => void;
  }) => (
    <button type="button" onClick={props.onConfirm} disabled={props.disabled || props.isPending}>
      {props.confirmLabel}
    </button>
  ),
}));

function addProduct() {
  fireEvent.click(screen.getByRole('button', { name: 'Agregar producto fixture' }));
}

function lastPayments() {
  const calls = mocks.createSaleMutateAsync.mock.calls;
  return (calls[calls.length - 1]![0] as { payments: Array<{ method: string; amount: string }> }).payments
    .map(({ method, amount }) => ({ method, amount }));
}

describe('POS — medio de pago «Otro» (bloque OT)', () => {
  beforeEach(() => {
    mocks.product = null;
    mocks.createSaleMutateAsync.mockReset();
    mocks.createSaleMutateAsync.mockResolvedValue({ sale: { id: 'sale-1', number: 1, total: '1000.00' } });
    mocks.operationSettings = {
      tables_enabled: false,
      kitchen_enabled: false,
      counter_orders_enabled: false,
      pos_quick_sale_enabled: true,
      allow_pickup_orders: true,
      allow_dine_in_orders: true,
      allow_delivery_orders: false,
      default_pos_mode: 'quick_sale',
    };
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it('«Otro» se envía como `other`, nunca como `account`', async () => {
    render(<PosNewSalePage />);
    addProduct();
    fireEvent.change(screen.getAllByRole('combobox')[0]!, { target: { value: 'otro' } });
    fireEvent.click(screen.getByRole('button', { name: 'Cobrar venta' }));
    await waitFor(() => expect(mocks.createSaleMutateAsync).toHaveBeenCalledTimes(1));
    expect(lastPayments()).toEqual([{ method: 'other', amount: '1000.00' }]);
  });

  it('efectivo + «Otro»: cada línea conserva su medio e importe', async () => {
    render(<PosNewSalePage />);
    addProduct();
    fireEvent.change(screen.getAllByPlaceholderText('0')[0]!, { target: { value: '600' } });
    fireEvent.click(screen.getByText(/Agregar otro medio de pago/));
    const selects = screen.getAllByRole('combobox');
    expect(selects).toHaveLength(2);
    fireEvent.change(selects[1]!, { target: { value: 'otro' } });
    fireEvent.click(screen.getByRole('button', { name: 'Cobrar venta' }));
    await waitFor(() => expect(mocks.createSaleMutateAsync).toHaveBeenCalledTimes(1));
    expect(lastPayments()).toEqual([
      { method: 'cash', amount: '600.00' },
      { method: 'other', amount: '400.00' },
    ]);
  });

  it('los medios existentes no cambian', async () => {
    render(<PosNewSalePage />);
    addProduct();
    fireEvent.change(screen.getAllByRole('combobox')[0]!, { target: { value: 'transferencia' } });
    fireEvent.click(screen.getByRole('button', { name: 'Cobrar venta' }));
    await waitFor(() => expect(mocks.createSaleMutateAsync).toHaveBeenCalledTimes(1));
    expect(lastPayments()).toEqual([{ method: 'transfer', amount: '1000.00' }]);
  });
});
