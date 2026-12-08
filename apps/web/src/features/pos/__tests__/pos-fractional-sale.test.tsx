/**
 * Bloque VF — venta fraccionada en el POS (PosNewSalePage con el carrito real:
 * SaleItemsPanel + SaleItemRow). Mocks de infraestructura copiados de
 * pos-new-sale-page.test.tsx; descuento, pago y resumen con dobles mínimos.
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

// Descuento: el panel real se reemplaza por controles mínimos que usan las
// mismas props (habilitar, tipo y valor).
vi.mock('../components/DiscountPanel', () => ({
  DiscountPanel: (props: {
    onEnabledChange: (v: boolean) => void;
    onTypeChange: (v: 'percent' | 'fixed') => void;
    onValueChange: (v: string) => void;
    discountAmount: number;
  }) => (
    <div>
      <button
        type="button"
        onClick={() => {
          props.onEnabledChange(true);
          props.onTypeChange('percent');
          props.onValueChange('10');
        }}
      >
        Descuento 10%
      </button>
      <span data-testid="discount-amount">{props.discountAmount.toFixed(2)}</span>
    </div>
  ),
}));

// Pago: expone el total que recibe y permite dividirlo en dos líneas.
vi.mock('../components/SplitPaymentPanel', () => ({
  createPaymentLine: () => ({
    id: 'pl-1',
    method: 'efectivo',
    amount: '',
    reference: '',
    isAutoAmount: true,
  }),
  toApiPaymentLineMethod: (m: string) => (m === 'efectivo' ? 'cash' : 'debit'),
  SplitPaymentPanel: (props: {
    total: number;
    lines: Array<{ amount: string }>;
    onLinesChange: (lines: unknown[]) => void;
  }) => (
    <div>
      <span data-testid="payment-total">{props.total.toFixed(2)}</span>
      <span data-testid="payment-lines">{props.lines.map((l) => l.amount).join('|')}</span>
      <button
        type="button"
        onClick={() =>
          props.onLinesChange([
            { id: 'pl-1', method: 'efectivo', amount: '1500', reference: '', isAutoAmount: false },
            { id: 'pl-2', method: 'debito', amount: '1650.03', reference: '', isAutoAmount: false },
          ])
        }
      >
        Dividir pago
      </button>
    </div>
  ),
}));

vi.mock('../components/SaleSummaryCard', () => ({
  SaleSummaryCard: (props: {
    confirmLabel?: string;
    helperText?: string;
    error: string;
    total: number;
    disabled: boolean;
    isPending: boolean;
    onConfirm: () => void;
  }) => (
    <div>
      <span data-testid="summary-total">{props.total.toFixed(2)}</span>
      {props.helperText ? <div data-testid="summary-helper">{props.helperText}</div> : null}
      {props.error ? <div data-testid="summary-error">{props.error}</div> : null}
      <button type="button" onClick={props.onConfirm} disabled={props.disabled || props.isPending}>
        {props.confirmLabel}
      </button>
    </div>
  ),
}));

// ── Helpers ────────────────────────────────────────────────────────────────

const PRODUCT = 'Membrana adhesiva';

function addProduct() {
  fireEvent.click(screen.getByRole('button', { name: 'Agregar producto fixture' }));
}

function qtyButton() {
  return screen.getByRole('button', { name: /^Cantidad: .* Hacer clic para editar$/ });
}

function openEditor() {
  fireEvent.click(qtyButton());
  return screen.getByRole('textbox', { name: `Cantidad de ${PRODUCT}` });
}

function typeQuantity(value: string) {
  const input = openEditor();
  fireEvent.change(input, { target: { value } });
  fireEvent.keyDown(input, { key: 'Enter' });
  return input;
}

function cobrar() {
  return screen.getByRole('button', { name: 'Cobrar venta' });
}

function lastSalePayload() {
  const calls = mocks.createSaleMutateAsync.mock.calls;
  return calls[calls.length - 1]![0] as {
    items: Array<{ product_id: string; quantity: string }>;
    payments: Array<{ method: string; amount: string }>;
    discount?: string;
  };
}

describe('POS — venta fraccionada (bloque VF)', () => {
  beforeEach(() => {
    mocks.product = null;
    mocks.createSaleMutateAsync.mockReset();
    mocks.createSaleMutateAsync.mockResolvedValue({
      sale: { id: 'sale-1', number: 1, total: '1500.00' },
    });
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

  it.each(['1,5', '1.5'])('«%s» = 1,5 m: renglón, total, pago y payload exactos', async (raw) => {
    render(<PosNewSalePage />);
    addProduct();
    typeQuantity(raw);

    expect(qtyButton()).toHaveTextContent('1,5');
    expect(screen.getByTestId('summary-total')).toHaveTextContent('1500.00');
    expect(screen.getByTestId('payment-lines')).toHaveTextContent('1500.00');

    fireEvent.click(cobrar());
    await waitFor(() => expect(mocks.createSaleMutateAsync).toHaveBeenCalledTimes(1));
    const payload = lastSalePayload();
    expect(payload.items).toEqual([{ product_id: 'prod-1', quantity: '1.5' }]);
    expect(payload.payments).toEqual([{ method: 'cash', amount: '1500.00', reference: undefined }]);
    expect(payload.discount).toBeUndefined();
  });

  it('0,25 es válido', () => {
    render(<PosNewSalePage />);
    addProduct();
    typeQuantity('0,25');
    expect(qtyButton()).toHaveTextContent('0,25');
    expect(screen.getByTestId('summary-total')).toHaveTextContent('250.00');
    expect(cobrar()).toBeEnabled();
  });

  it.each([
    ['', /Ingresá una cantidad/],
    ['0', /mayor a 0/],
    ['-1', /negativa/],
    ['abc', /Ingresá un número/],
    ['1,234', /hasta 2 decimales/],
  ])('«%s» se rechaza, no cambia la cantidad y no deja cobrar', (raw, message) => {
    render(<PosNewSalePage />);
    addProduct();
    const input = typeQuantity(raw);

    expect(screen.getByRole('alert')).toHaveTextContent(message);
    expect(input).toHaveAttribute('aria-invalid', 'true');
    // La cantidad del carrito sigue en 1: total 1.000.
    expect(screen.getByTestId('summary-total')).toHaveTextContent('1000.00');
    expect(cobrar()).toBeDisabled();
    // Ni siquiera al salir del campo: sigue abierto y bloqueado.
    fireEvent.blur(input);
    expect(cobrar()).toBeDisabled();
    expect(screen.getByTestId('summary-helper')).toHaveTextContent(/Confirmá la cantidad/);

    // Escape vuelve a la cantidad anterior y permite cobrar.
    fireEvent.keyDown(screen.getByRole('textbox', { name: `Cantidad de ${PRODUCT}` }), { key: 'Escape' });
    expect(qtyButton()).toHaveTextContent('1');
    expect(cobrar()).toBeEnabled();
    expect(mocks.createSaleMutateAsync).not.toHaveBeenCalled();
  });

  it('una edición pendiente (aun válida o en «1,») bloquea el cobro', () => {
    render(<PosNewSalePage />);
    addProduct();
    const input = openEditor();
    fireEvent.change(input, { target: { value: '1,' } });
    // Estado transitorio: no se convierte en otra cantidad ni muestra error.
    expect(input).toHaveValue('1,');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(cobrar()).toBeDisabled();
    fireEvent.change(input, { target: { value: '1,5' } });
    expect(cobrar()).toBeDisabled();
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(cobrar()).toBeEnabled();
  });

  it('«+», «−» y agregar desde catálogo conservan la fracción; «−» no elimina', () => {
    render(<PosNewSalePage />);
    addProduct();
    typeQuantity('1,5');

    fireEvent.click(screen.getByRole('button', { name: `Aumentar cantidad de ${PRODUCT}` }));
    expect(qtyButton()).toHaveTextContent('2,5');
    addProduct(); // catálogo: +1
    expect(qtyButton()).toHaveTextContent('3,5');

    const minus = screen.getByRole('button', { name: `Reducir cantidad de ${PRODUCT}` });
    fireEvent.click(minus);
    fireEvent.click(minus);
    fireEvent.click(minus);
    expect(qtyButton()).toHaveTextContent('0,5');
    expect(minus).toBeDisabled();
    fireEvent.click(minus);
    expect(qtyButton()).toHaveTextContent('0,5');
    expect(screen.getByTestId('summary-total')).toHaveTextContent('500.00');
  });

  it('entero habitual: agregar dos veces = 2 y payload "2"', async () => {
    render(<PosNewSalePage />);
    addProduct();
    addProduct();
    expect(qtyButton()).toHaveTextContent('2');
    // Con 2 «−» baja a 1; con 1 no quita el renglón.
    fireEvent.click(screen.getByRole('button', { name: `Reducir cantidad de ${PRODUCT}` }));
    expect(qtyButton()).toHaveTextContent('1');
    expect(screen.getByRole('button', { name: `Reducir cantidad de ${PRODUCT}` })).toBeDisabled();
    addProduct();
    fireEvent.click(cobrar());
    await waitFor(() => expect(mocks.createSaleMutateAsync).toHaveBeenCalledTimes(1));
    expect(lastSalePayload().items).toEqual([{ product_id: 'prod-1', quantity: '2' }]);
    expect(lastSalePayload().payments[0]!.amount).toBe('2000.00');
  });

  it('centavos + fracción + descuento + pago dividido coinciden con la regla del servidor', async () => {
    mocks.product = { ...productFixture, price: '2333.35' };
    render(<PosNewSalePage />);
    addProduct();
    typeQuantity('1,5');

    // 2.333,35 × 1,5 = 3.500,025 → 3.500,03 (ROUND_HALF_UP por renglón, como el
    // servidor; en float daba 3.500,02 y el pago no sumaba el total).
    expect(screen.getByTestId('summary-total')).toHaveTextContent('3500.03');

    fireEvent.click(screen.getByRole('button', { name: 'Descuento 10%' }));
    // 10 % de 3.500,03 = 350,003 → 350,00.
    expect(screen.getByTestId('discount-amount')).toHaveTextContent('350.00');
    expect(screen.getByTestId('summary-total')).toHaveTextContent('3150.03');
    expect(screen.getByTestId('payment-total')).toHaveTextContent('3150.03');

    fireEvent.click(screen.getByRole('button', { name: 'Dividir pago' }));
    fireEvent.click(cobrar());
    await waitFor(() => expect(mocks.createSaleMutateAsync).toHaveBeenCalledTimes(1));
    const payload = lastSalePayload();
    expect(payload.items).toEqual([{ product_id: 'prod-1', quantity: '1.5' }]);
    expect(payload.discount).toBe('350.00');
    expect(payload.payments.map((p) => p.amount)).toEqual(['1500.00', '1650.03']);
  });
});

describe('StockBadge — cantidades fraccionadas (bloque VF)', () => {
  it('muestra 8,5 sin truncar y los enteros como antes', async () => {
    const { StockBadge } = await import('../components/StockBadge');
    const { rerender } = render(<StockBadge stockQuantity="8.50" stockMin="0" showQty />);
    expect(screen.getByText('(8,5)')).toBeInTheDocument();
    rerender(<StockBadge stockQuantity="10.00" stockMin="0" showQty />);
    expect(screen.getByText('(10)')).toBeInTheDocument();
  });
});
