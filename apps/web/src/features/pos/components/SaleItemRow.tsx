'use client';

/**
 * SaleItemRow
 *
 * One row in the cart / sell-items list.
 * Allows quantity increment/decrement, manual qty editing, and removal.
 *
 * Venta fraccionada (bloque VF):
 * - La cantidad se edita como texto: admite «1,5» o «1.5», hasta 2 decimales,
 *   mayor a 0. Mientras se escribe se permiten estados intermedios («», «1,»).
 * - Al confirmar (Enter o salir del campo) una entrada inválida NO cambia la
 *   cantidad: queda el campo abierto con el mensaje y la venta no se puede
 *   cobrar hasta corregirla o cancelar con Escape.
 * - «+» suma 1 y «−» resta 1 solo si el resultado queda > 0 (1,5 → 0,5; con
 *   1 o menos «−» se deshabilita). Quitar el producto es solo con ✕.
 *
 * Accessibility:
 * - Qty buttons have aria-label with product name.
 * - Manual qty input has an associated label and error message.
 * - Remove button has an aria-label.
 */

import { useEffect, useId, useState } from 'react';
import { formatCurrency } from '@/features/cash/utils';
import type { PosProduct } from '@/types/pos-cash';
import {
  canDecreaseQuantity,
  canIncreaseQuantity,
  centsToMoney,
  formatPosQuantity,
  lineTotalCents,
  parsePosQuantity,
} from '../pos-quantity';

interface SaleItemRowProps {
  product: PosProduct;
  quantity: number;
  onChangeQty: (delta: number) => void;
  onSetQty: (qty: number) => void;
  onRemove: () => void;
  /** Avisa si el renglón tiene una edición de cantidad sin confirmar. */
  onEditingChange?: (editing: boolean) => void;
  disabled?: boolean;
}

export function SaleItemRow({
  product,
  quantity,
  onChangeQty,
  onSetQty,
  onRemove,
  onEditingChange,
  disabled,
}: SaleItemRowProps) {
  const [editing, setEditing] = useState(false);
  const [draftQty, setDraftQty] = useState(formatPosQuantity(quantity));
  const [draftError, setDraftError] = useState('');
  const errorId = useId();

  useEffect(() => {
    onEditingChange?.(editing);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editing]);

  // Al desmontar (renglón quitado) no debe quedar una edición pendiente.
  useEffect(() => () => onEditingChange?.(false), []); // eslint-disable-line react-hooks/exhaustive-deps

  const lineTotal = centsToMoney(lineTotalCents(product.price, quantity));
  const displayQty = formatPosQuantity(quantity);

  function startEdit() {
    setDraftQty(formatPosQuantity(quantity));
    setDraftError('');
    setEditing(true);
  }

  function cancelEdit() {
    setDraftQty(formatPosQuantity(quantity));
    setDraftError('');
    setEditing(false);
  }

  function commitEdit() {
    const parsed = parsePosQuantity(draftQty);
    // `=== false`: con `strict: false` (tsconfig) `!parsed.ok` no estrecha la unión.
    if (parsed.ok === false) {
      // Sin truncar ni redondear: la cantidad del carrito no cambia.
      setDraftError(parsed.message);
      return;
    }
    setDraftError('');
    onSetQty(parsed.quantity);
    setEditing(false);
  }

  return (
    <li className="flex flex-wrap items-center gap-3 px-4 py-3">
      {/* Product info */}
      <div className="min-w-0 flex-1">
        <p className="truncate text-sm font-medium text-slate-900">{product.name}</p>
        {product.sku && (
          <p className="text-xs text-slate-400">SKU: {product.sku}</p>
        )}
      </div>

      {/* Unit price */}
      <span className="hidden w-20 shrink-0 text-right text-xs text-slate-500 tabular-nums sm:block">
        {formatCurrency(product.price)}
      </span>

      {/* Qty controls */}
      <div className="flex shrink-0 items-center gap-1.5" role="group" aria-label={`Cantidad de ${product.name}`}>
        <button
          type="button"
          onClick={() => onChangeQty(-1)}
          disabled={disabled || editing || !canDecreaseQuantity(quantity)}
          aria-label={`Reducir cantidad de ${product.name}`}
          className="flex h-7 w-7 items-center justify-center rounded-full border border-slate-200 text-sm font-bold text-slate-600 transition-colors hover:bg-slate-100 disabled:opacity-50"
        >
          −
        </button>

        {editing ? (
          <input
            type="text"
            inputMode="decimal"
            autoComplete="off"
            value={draftQty}
            onChange={(e) => {
              setDraftQty(e.target.value);
              if (draftError) setDraftError('');
            }}
            onBlur={commitEdit}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault();
                commitEdit();
              }
              if (e.key === 'Escape') cancelEdit();
            }}
            aria-label={`Cantidad de ${product.name}`}
            aria-invalid={draftError ? true : undefined}
            aria-describedby={draftError ? errorId : undefined}
            className={`h-7 w-16 rounded border text-center text-sm tabular-nums focus:outline-none focus:ring-1 ${
              draftError
                ? 'border-rose-400 focus:border-rose-500 focus:ring-rose-200'
                : 'border-slate-300 focus:border-slate-500 focus:ring-slate-300'
            }`}
            // eslint-disable-next-line jsx-a11y/no-autofocus
            autoFocus
          />
        ) : (
          <button
            type="button"
            onClick={startEdit}
            disabled={disabled}
            aria-label={`Cantidad: ${displayQty}. Hacer clic para editar`}
            className="flex h-7 min-w-10 items-center justify-center rounded border border-transparent px-1 text-sm font-semibold tabular-nums text-slate-800 hover:border-slate-200 hover:bg-slate-50"
          >
            {displayQty}
          </button>
        )}

        <button
          type="button"
          onClick={() => onChangeQty(+1)}
          disabled={disabled || editing || !canIncreaseQuantity(quantity)}
          aria-label={`Aumentar cantidad de ${product.name}`}
          className="flex h-7 w-7 items-center justify-center rounded-full border border-slate-200 text-sm font-bold text-slate-600 transition-colors hover:bg-slate-100 disabled:opacity-50"
        >
          +
        </button>
      </div>

      {/* Line total */}
      <span className="w-24 shrink-0 text-right text-sm font-semibold text-slate-800 tabular-nums">
        {formatCurrency(lineTotal)}
      </span>

      {/* Remove */}
      <button
        type="button"
        onClick={onRemove}
        disabled={disabled}
        aria-label={`Quitar ${product.name} del carrito`}
        className="ml-1 flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-slate-300 transition-colors hover:bg-rose-50 hover:text-rose-500 disabled:opacity-50"
      >
        <span aria-hidden>✕</span>
      </button>

      {editing && draftError ? (
        <p id={errorId} role="alert" className="basis-full text-right text-xs text-rose-600">
          {draftError}
        </p>
      ) : null}
    </li>
  );
}
