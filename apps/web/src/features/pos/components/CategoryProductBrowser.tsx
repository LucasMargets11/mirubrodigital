'use client';

/**
 * CategoryProductBrowser
 *
 * Scrollable grid of product cards for the selected category.
 * Each card shows name, SKU, price, stock badge, and an "Agregar" button.
 *
 * Keyboard:
 * - Tab moves between cards and buttons normally.
 * - Enter / Space on the "Agregar" button adds the item to the cart.
 *
 * The component is stateless — it receives all data and callbacks as props.
 */

import { useState } from 'react';

import { formatCurrency } from '@/features/cash/utils';
import type { PosProduct } from '@/types/pos-cash';
import {
  posCanAddProduct,
  posLocationStockState,
  posReservedQuantity,
  posSellableQuantity,
} from '@/features/pos/stock-availability';

function formatQty(value: string | number): string {
  const n = typeof value === 'number' ? value : parseFloat(value);
  return (Number.isFinite(n) ? n : 0).toLocaleString('es-AR', { maximumFractionDigits: 2 });
}
import { StockBadge } from './StockBadge';

interface CategoryProductBrowserProps {
  products: PosProduct[];
  loading?: boolean;
  onAdd: (product: PosProduct) => void;
  disabled?: boolean;
  /** Category name shown in the empty/loading state */
  categoryLabel?: string;
  /**
   * CommercialSettings.allow_sell_without_stock del snapshot del POS; null si
   * no se conoce. Ver posCanAddProduct.
   */
  allowSellWithoutStock?: boolean | null;
}

export function CategoryProductBrowser({
  products,
  loading = false,
  onAdd,
  disabled = false,
  categoryLabel,
  allowSellWithoutStock = null,
}: CategoryProductBrowserProps) {
  if (loading) {
    return (
      <ul
        aria-label="Cargando productos"
        className="grid grid-cols-1 gap-2 sm:grid-cols-2 xl:grid-cols-3"
      >
        {[...Array(6)].map((_, i) => (
          <li key={i} className="h-24 animate-pulse rounded-xl bg-slate-100" />
        ))}
      </ul>
    );
  }

  if (products.length === 0) {
    return (
      <p className="py-6 text-center text-sm text-slate-400">
        {categoryLabel
          ? `No hay productos en "${categoryLabel}".`
          : 'No hay productos.'}
      </p>
    );
  }

  return (
    <ul
      aria-label={
        categoryLabel
          ? `Productos en ${categoryLabel}`
          : 'Todos los productos'
      }
      className="grid grid-cols-1 gap-2 sm:grid-cols-2 xl:grid-cols-3"
    >
      {products.map((product) => (
        <ProductCard
          key={product.id}
          product={product}
          onAdd={onAdd}
          disabled={disabled}
          allowSellWithoutStock={allowSellWithoutStock}
        />
      ))}
    </ul>
  );
}

// ── ProductCard ───────────────────────────────────────────────────────────────

interface ProductCardProps {
  product: PosProduct;
  onAdd: (p: PosProduct) => void;
  disabled?: boolean;
  allowSellWithoutStock?: boolean | null;
}

function ProductCard({
  product,
  onAdd,
  disabled = false,
  allowSellWithoutStock = null,
}: ProductCardProps) {
  // Caja muestra lo vendible en la ubicación principal (físico − reservado,
  // nunca negativo); las unidades reservadas se informan aparte.
  const sellable = posSellableQuantity(product);
  const reserved = posReservedQuantity(product);
  const isOutOfStock = !posCanAddProduct(product, allowSellWithoutStock);
  const canAdd = !disabled && !isOutOfStock;
  // Bloque F: con varias ubicaciones se nombra la de venta y el resto se
  // consulta con una acción aparte (no agrega al carrito).
  const locationState = posLocationStockState(product);
  const locationStock = locationState === 'multi' ? product.location_stock ?? null : null;
  const [showOthers, setShowOthers] = useState(false);

  return (
    <li className="flex flex-col">
      <button
        type="button"
        onClick={() => canAdd && onAdd(product)}
        disabled={!canAdd}
        aria-label={`Agregar ${product.name} al carrito`}
        className={[
          'flex w-full flex-col gap-1.5 rounded-xl border p-3 text-left transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 focus-visible:ring-offset-1',
          isOutOfStock
            ? 'cursor-not-allowed border-slate-100 bg-slate-50 opacity-60'
            : 'border-slate-200 bg-white hover:border-indigo-300 hover:bg-indigo-50 hover:shadow-sm active:bg-indigo-100',
        ].join(' ')}
      >
        {/* Name */}
        <div className="flex items-start justify-between gap-1">
          <span
            className="line-clamp-2 flex-1 text-sm font-semibold leading-snug text-slate-800"
            title={product.name}
          >
            {product.name}
          </span>
          <StockBadge
            stockQuantity={sellable}
            stockMin={product.stock_min}
            showQty
            className="mt-0.5 shrink-0"
          />
        </div>

        {locationStock && (
          <span className="text-xs font-medium text-slate-600" data-testid="sale-location-label">
            Disponible en {locationStock.sale_location_name}: {formatQty(sellable)}
          </span>
        )}

        {/* Reservadas por pedidos: no se pueden vender en Caja */}
        {reserved > 0 && (
          <span className="text-xs text-amber-700">
            {reserved.toLocaleString('es-AR')} {reserved === 1 ? 'reservada' : 'reservadas'} para pedidos
          </span>
        )}

        {/* SKU */}
        {product.sku && (
          <span className="text-xs text-slate-400">SKU: {product.sku}</span>
        )}

        {/* Price */}
        <div className="mt-auto pt-1">
          <span className="text-sm font-semibold text-slate-700">
            {formatCurrency(product.price)}
          </span>
        </div>
      </button>
      {locationStock && (
        <div className="px-1 pt-1">
          <button
            type="button"
            onClick={() => setShowOthers((value) => !value)}
            aria-expanded={showOthers}
            className="text-xs font-medium text-indigo-700 hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500"
          >
            {showOthers ? 'Ocultar otras ubicaciones' : 'Ver otras ubicaciones'}
          </button>
          {showOthers && (
            <ul
              aria-label={`Stock de ${product.name} en otras ubicaciones`}
              className="mt-1 space-y-0.5 rounded-lg bg-slate-50 px-2 py-1.5 text-xs text-slate-700"
            >
              {locationStock.others.map((other) => {
                const qty = parseFloat(other.physical_quantity);
                return (
                  <li key={other.location_id}>
                    {other.location_name}: {formatQty(qty)} {qty === 1 ? 'física' : 'físicas'}
                  </li>
                );
              })}
              <li className="text-slate-400">Existencia física, sin descontar reservas. No se vende desde Caja.</li>
            </ul>
          )}
        </div>
      )}
    </li>
  );
}
