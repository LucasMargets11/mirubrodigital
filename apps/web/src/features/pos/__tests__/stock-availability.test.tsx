/**
 * Bloque A — lo vendible en Caja (físico − reservado, piso 0).
 */
import { render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { posApiErrorText } from '@/lib/api/pos-error';
import type { PosProduct } from '@/types/pos-cash';
import { CategoryProductBrowser } from '../components/CategoryProductBrowser';
import { ProductCatalogPanel } from '../components/ProductCatalogPanel';
import { offlineProductToPosProduct } from '../offline/offline-catalog';
import { validateOfflineSale } from '../offline/offline-sale-build';
import type { OfflineProduct, StoredPosOfflineBootstrap } from '../offline/types';
import {
  posCanAddProduct,
  posHasSellableStock,
  posReservedQuantity,
  posSellableQuantity,
  resolveAllowSellWithoutStock,
} from '../stock-availability';

// ProductCatalogPanel lee el catálogo con hooks de react-query: se reemplazan
// por respuestas fijas para probar qué configuración usa el componente.
const browseResponse = vi.hoisted(() => ({ current: {} as Record<string, unknown> }));
vi.mock('@/features/pos/cash-hooks', () => ({
  usePosCategories: () => ({ data: { results: [] }, isLoading: false }),
  usePosBrowseProducts: () => ({ data: browseResponse.current, isFetching: false }),
  useUnifiedProductSearch: () => ({ results: [], isLoading: false }),
}));

function product(overrides: Partial<PosProduct> = {}): PosProduct {
  return {
    id: 'prod-lata',
    name: 'Lata 4 L',
    sku: 'LATA4',
    price: '1000.00',
    stock_quantity: '4.00',
    reserved_quantity: '4.00',
    available_quantity: '0.00',
    sellable_quantity: '0.00',
    stock_min: '0.00',
    category_id: null,
    is_active: true,
    ...overrides,
  };
}

describe('stock-availability helpers', () => {
  it('uses sellable when present and falls back to physical', () => {
    expect(posSellableQuantity(product())).toBe('0.00');
    expect(posSellableQuantity(product({ sellable_quantity: undefined }))).toBe('4.00');
    expect(posReservedQuantity(product())).toBe(4);
    expect(posReservedQuantity(product({ reserved_quantity: undefined }))).toBe(0);
  });

  it('in-stock filter keeps only sellable products', () => {
    expect(posHasSellableStock(product())).toBe(false);
    expect(posHasSellableStock(product({ sellable_quantity: '3.00' }))).toBe(true);
  });

  it('decides adding by the sell-without-stock setting', () => {
    const zero = product({ stock_quantity: '0.00', reserved_quantity: '0.00', sellable_quantity: '0.00' });
    const allReserved = product(); // físico 4, reservado 4, vendible 0
    // Activada: Caja manda todo a la validación del servidor.
    expect(posCanAddProduct(zero, true)).toBe(true);
    expect(posCanAddProduct(allReserved, true)).toBe(true);
    // Desactivada: solo lo vendible.
    expect(posCanAddProduct(zero, false)).toBe(false);
    expect(posCanAddProduct(allReserved, false)).toBe(false);
    expect(posCanAddProduct(product({ sellable_quantity: '1.00' }), false)).toBe(true);
    // Desconocida: criterio previo al bloque A (físico > 0).
    expect(posCanAddProduct(zero, null)).toBe(false);
    expect(posCanAddProduct(allReserved, null)).toBe(true);
  });

  it('resolves the setting from the freshest known source', () => {
    expect(resolveAllowSellWithoutStock(true, false)).toBe(true);
    expect(resolveAllowSellWithoutStock(undefined, false)).toBe(false);
    expect(resolveAllowSellWithoutStock(undefined, null)).toBeNull();
  });
});

describe('CategoryProductBrowser (bloque A)', () => {
  it('shows sellable units and reserved ones; disables when nothing is sellable', () => {
    render(
      <CategoryProductBrowser products={[product()]} onAdd={vi.fn()} allowSellWithoutStock={false} />,
    );
    const button = screen.getByRole('button', { name: 'Agregar Lata 4 L al carrito' });
    expect(button).toBeDisabled();
    expect(screen.getByText(/4 reservadas para pedidos/)).toBeInTheDocument();
  });

  it('criterion 2: 4 physical, 1 reserved shows 3 sellable and 1 reserved', () => {
    render(
      <CategoryProductBrowser
        products={[product({ reserved_quantity: '1.00', available_quantity: '3.00', sellable_quantity: '3.00' })]}
        onAdd={vi.fn()}
        allowSellWithoutStock={false}
      />,
    );
    const button = screen.getByRole('button', { name: 'Agregar Lata 4 L al carrito' });
    expect(button).toBeEnabled();
    expect(button).toHaveTextContent('3');
    expect(button).not.toHaveTextContent(/4(?! L)/);
    expect(button).toHaveTextContent('1 reservada para pedidos');
  });

  it('keeps the card enabled for a business that sells without stock', () => {
    render(
      <CategoryProductBrowser products={[product()]} onAdd={vi.fn()} allowSellWithoutStock={true} />,
    );
    expect(screen.getByRole('button', { name: 'Agregar Lata 4 L al carrito' })).toBeEnabled();
  });
});

const ZERO = product({
  id: 'prod-cero', name: 'Lata sin stock', stock_quantity: '0.00',
  reserved_quantity: '0.00', available_quantity: '0.00', sellable_quantity: '0.00',
});
const RESERVED = product({ id: 'prod-reservada', name: 'Lata reservada' }); // 4 físicas, 4 reservadas

function renderPanel(allowFromSnapshot: boolean | null) {
  render(
    <ProductCatalogPanel
      onAdd={vi.fn()}
      searchQuery=""
      selectedCategoryId={null}
      onCategorySelect={vi.fn()}
      allowSellWithoutStock={allowFromSnapshot}
    />,
  );
  return {
    zero: screen.getByRole('button', { name: 'Agregar Lata sin stock al carrito' }),
    reserved: screen.getByRole('button', { name: 'Agregar Lata reservada al carrito' }),
  };
}

describe('ProductCatalogPanel — vender sin stock (filtro «Solo con stock» apagado)', () => {
  beforeEach(() => {
    browseResponse.current = { results: [ZERO, RESERVED], count: 2 };
  });

  it('setting on (online catalog): both products can be sent to the server', () => {
    browseResponse.current = { ...browseResponse.current, allow_sell_without_stock: true };
    const { zero, reserved } = renderPanel(null);
    expect(zero).toBeEnabled();
    expect(reserved).toBeEnabled();
  });

  it('setting off (online catalog): only sellable units, even if the snapshot says on', () => {
    browseResponse.current = { ...browseResponse.current, allow_sell_without_stock: false };
    const { zero, reserved } = renderPanel(true);
    expect(zero).toBeDisabled();
    expect(reserved).toBeDisabled();
  });

  it('server without the field: falls back to the offline snapshot setting', () => {
    const { zero, reserved } = renderPanel(true);
    expect(zero).toBeEnabled();
    expect(reserved).toBeEnabled();
  });

  it('setting unknown everywhere: pre-block-A rule (physical > 0)', () => {
    const { zero, reserved } = renderPanel(null);
    expect(zero).toBeDisabled();
    expect(reserved).toBeEnabled();
  });
});

describe('posApiErrorText', () => {
  it('reads structured OUT_OF_STOCK errors', () => {
    expect(
      posApiErrorText({
        error: { code: 'OUT_OF_STOCK', message: 'Lata 4 L: quedan 3 disponibles en Local.' },
      }),
    ).toBe('Lata 4 L: quedan 3 disponibles en Local.');
    expect(posApiErrorText({ error: 'Texto plano' })).toBe('Texto plano');
    expect(posApiErrorText({ detail: 'Detalle' })).toBe('Detalle');
    expect(posApiErrorText({})).toBeUndefined();
  });
});

function offlineProduct(overrides: Partial<OfflineProduct> = {}): OfflineProduct {
  return {
    id: 'prod-lata',
    name: 'Lata 4 L',
    sku: 'LATA4',
    barcode: '',
    category_id: null,
    price: '1000.00',
    stock_min: '0',
    current_stock: '4.00',
    available_stock: '3.00',
    is_active: true,
    ...overrides,
  };
}

function snapshot(products: OfflineProduct[]): StoredPosOfflineBootstrap {
  return {
    bootstrap_version: 1,
    generated_at: '2026-06-06T10:00:00.000Z',
    saved_at: '2026-06-06T10:00:00.000Z',
    business: {
      id: 'biz-1',
      name: 'Negocio ficticio',
      currency: 'ARS',
      default_service: 'gestion',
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
      allow_sell_without_stock: false,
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
    products,
    payment_methods: [{ code: 'cash', label: 'Efectivo' }],
  } as StoredPosOfflineBootstrap;
}

describe('offline snapshot (bloque A)', () => {
  it('maps available_stock to sellable_quantity and keeps current_stock as physical', () => {
    const mapped = offlineProductToPosProduct(offlineProduct());
    expect(mapped.stock_quantity).toBe('4.00');
    expect(mapped.sellable_quantity).toBe('3.00');
    const legacy = offlineProductToPosProduct(offlineProduct({ available_stock: undefined }));
    expect(legacy.sellable_quantity).toBeUndefined();
  });

  it('validates the cart against sellable units, summing repeated lines', () => {
    const snap = snapshot([offlineProduct()]);
    const p = offlineProductToPosProduct(offlineProduct());
    const base = { snapshot: snap, paymentMethod: 'cash' as const, employee: { id: 'emp-1', code: '0001' } };
    expect(validateOfflineSale({ ...base, cart: [{ product: p, quantity: 3 }] }).ok).toBe(true);
    expect(validateOfflineSale({ ...base, cart: [{ product: p, quantity: 4 }] }).ok).toBe(false);
    expect(
      validateOfflineSale({ ...base, cart: [{ product: p, quantity: 2 }, { product: p, quantity: 2 }] }).ok,
    ).toBe(false);
  });

  it('old snapshots without available_stock keep using current_stock', () => {
    const snap = snapshot([offlineProduct({ available_stock: undefined })]);
    const p = offlineProductToPosProduct(offlineProduct({ available_stock: undefined }));
    const base = { snapshot: snap, paymentMethod: 'cash' as const, employee: { id: 'emp-1', code: '0001' } };
    expect(validateOfflineSale({ ...base, cart: [{ product: p, quantity: 4 }] }).ok).toBe(true);
  });
});
