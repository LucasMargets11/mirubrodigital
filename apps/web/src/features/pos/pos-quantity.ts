/**
 * Cantidades fraccionadas e importes del POS (venta fraccionada, bloque VF).
 *
 * Reglas (el servidor sigue siendo la autoridad):
 * - Cantidad válida: > 0, hasta 2 decimales, con coma o punto ("1,5" = "1.5"),
 *   hasta el máximo de `SaleItem.quantity` (DecimalField 10,2). Nunca se trunca
 *   ni se redondea lo que escribe Caja: una entrada inválida se rechaza.
 * - Aritmética interna en centésimos enteros, para que 1,5 + 1 sea 2,5 exacto y
 *   el payload nunca lleve artefactos de coma flotante (0.30000000000000004).
 * - Importes en centavos, con la misma regla que `SaleCreateSerializer`:
 *   cada renglón = precio × cantidad redondeado a 0,01 con ROUND_HALF_UP; el
 *   subtotal es la suma de renglones; total = subtotal − descuento.
 */

/** Máximo de `SaleItem.quantity` (max_digits=10, decimal_places=2). */
export const POS_MAX_QUANTITY_HUNDREDTHS = 9_999_999_999;

const QUANTITY_PATTERN = /^(\d+)(?:[.,](\d{1,2}))?$/;

export type PosQuantityParse =
  | { ok: true; quantity: number }
  | { ok: false; message: string };

/** Interpreta lo que escribió Caja. No redondea: más de 2 decimales es inválido. */
export function parsePosQuantity(raw: string): PosQuantityParse {
  const text = raw.trim();
  if (text === '') {
    return { ok: false, message: 'Ingresá una cantidad.' };
  }
  if (text.startsWith('-')) {
    return { ok: false, message: 'La cantidad no puede ser negativa.' };
  }
  const match = QUANTITY_PATTERN.exec(text);
  if (!match) {
    if (/^\d+[.,]\d{3,}$/.test(text)) {
      return { ok: false, message: 'Usá hasta 2 decimales (por ejemplo 1,25).' };
    }
    return { ok: false, message: 'Ingresá un número, por ejemplo 1 o 1,5.' };
  }
  const integerPart = match[1]!;
  const decimals = (match[2] ?? '').padEnd(2, '0');
  // Centésimos exactos desde el texto, sin pasar por parseFloat.
  const hundredths = Number(integerPart) * 100 + Number(decimals || '0');
  if (hundredths <= 0) {
    return {
      ok: false,
      message: 'La cantidad debe ser mayor a 0. Para quitar el producto usá ✕.',
    };
  }
  if (hundredths > POS_MAX_QUANTITY_HUNDREDTHS) {
    return { ok: false, message: 'La cantidad supera el máximo permitido.' };
  }
  return { ok: true, quantity: hundredths / 100 };
}

/** Centésimos de una cantidad ya válida (≤ 2 decimales): recuperación exacta. */
export function quantityToHundredths(quantity: number): number {
  return Math.round(quantity * 100);
}

/** Suma exacta de cantidades válidas (centésimos). */
export function addQuantities(a: number, b: number): number {
  return (quantityToHundredths(a) + quantityToHundredths(b)) / 100;
}

/** Botón «−»: resta 1 solo si queda > 0. Nunca elimina el renglón. */
export function canDecreaseQuantity(quantity: number): boolean {
  return quantityToHundredths(quantity) > 100;
}

/** Botón «+»: suma 1 sin superar el máximo. */
export function canIncreaseQuantity(quantity: number): boolean {
  return quantityToHundredths(quantity) + 100 <= POS_MAX_QUANTITY_HUNDREDTHS;
}

/**
 * Texto para el servidor y la cola offline: "1", "1.5", "1.25". Los enteros
 * se envían como antes ("1"), así los datos previos siguen siendo iguales.
 */
export function quantityToApi(quantity: number): string {
  const hundredths = quantityToHundredths(quantity);
  const integer = Math.trunc(hundredths / 100);
  const fraction = hundredths % 100;
  if (fraction === 0) return String(integer);
  const decimals = String(fraction).padStart(2, '0').replace(/0$/, '');
  return `${integer}.${decimals}`;
}

const QUANTITY_FORMATTER = new Intl.NumberFormat('es-AR', {
  minimumFractionDigits: 0,
  maximumFractionDigits: 2,
});

/** Cantidad para mostrar en Caja: "1,5", "2", "0,25". */
export function formatPosQuantity(quantity: number): string {
  return QUANTITY_FORMATTER.format(quantityToHundredths(quantity) / 100);
}

// ── Importes en centavos ─────────────────────────────────────────────────────

/** "1000.00" / "333.3" / 1000 → centavos enteros (precios con ≤ 2 decimales). */
export function moneyToCents(value: string | number): number {
  const numeric = typeof value === 'number' ? value : Number(value);
  if (!Number.isFinite(numeric)) return 0;
  return Math.round(numeric * 100);
}

/** Centavos → número de pesos (para los componentes que ya reciben números). */
export function centsToMoney(cents: number): number {
  return cents / 100;
}

/** Centavos → texto decimal para el servidor ("1500.00"). */
export function centsToApi(cents: number): string {
  const sign = cents < 0 ? '-' : '';
  const abs = Math.abs(cents);
  return `${sign}${Math.trunc(abs / 100)}.${String(abs % 100).padStart(2, '0')}`;
}

/** Divide redondeando la mitad lejos de cero (ROUND_HALF_UP de Python). */
function divideHalfUp(numerator: bigint, denominator: bigint): bigint {
  const negative = numerator < BigInt(0);
  const abs = negative ? -numerator : numerator;
  const rounded = (abs * BigInt(2) + denominator) / (denominator * BigInt(2));
  return negative ? -rounded : rounded;
}

/** Renglón: precio × cantidad a centavos con ROUND_HALF_UP (como el servidor). */
export function lineTotalCents(price: string | number, quantity: number): number {
  const priceCents = BigInt(moneyToCents(price));
  const qty = BigInt(quantityToHundredths(quantity));
  return Number(divideHalfUp(priceCents * qty, BigInt(100)));
}

/** Subtotal = suma de renglones ya redondeados. */
export function cartSubtotalCents(
  cart: ReadonlyArray<{ product: { price: string }; quantity: number }>,
): number {
  return cart.reduce((sum, item) => sum + lineTotalCents(item.product.price, item.quantity), 0);
}

/** Porcentaje de descuento sobre el subtotal, a centavos (ROUND_HALF_UP). */
export function percentOfCents(subtotalCents: number, percent: number): number {
  if (!Number.isFinite(percent) || percent <= 0) return 0;
  // Porcentaje con hasta 4 decimales para operar en enteros.
  const scaledPercent = BigInt(Math.round(percent * 10_000));
  return Number(divideHalfUp(BigInt(subtotalCents) * scaledPercent, BigInt(1_000_000)));
}
