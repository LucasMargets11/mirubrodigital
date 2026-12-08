/**
 * Disponibilidad de stock en Caja (bloque A).
 *
 *   físico     = stock_quantity        (sin cambios de significado ni formato)
 *   reservado  = reserved_quantity     (pedidos confirmados)
 *   vendible   = sellable_quantity     = max(físico − reservado, 0)
 *
 * Caja muestra y filtra por lo vendible en la ubicación principal. Si el
 * servidor todavía no envía `sellable_quantity` (respuesta o snapshot offline
 * anterior), se usa el físico como antes.
 *
 * La decisión final siempre la toma el servidor sobre el saldo bloqueado: lo
 * que muestra Caja es una guía.
 */

export interface PosStockFields {
  stock_quantity: string;
  reserved_quantity?: string | null;
  sellable_quantity?: string | null;
}

function toNumber(value: string | null | undefined): number {
  if (value === null || value === undefined) return NaN;
  return parseFloat(value);
}

/** Vendible como string decimal (para StockBadge). */
export function posSellableQuantity(product: PosStockFields): string {
  const sellable = product.sellable_quantity;
  if (sellable !== null && sellable !== undefined && sellable !== '') return sellable;
  return product.stock_quantity;
}

/** Reservado como número (0 si no viene). */
export function posReservedQuantity(product: PosStockFields): number {
  const reserved = toNumber(product.reserved_quantity);
  return Number.isFinite(reserved) && reserved > 0 ? reserved : 0;
}

/**
 * Bloque F: qué sabe Caja de las otras ubicaciones.
 * - 'single': una sola ubicación activa (vista compacta, sin desglose).
 * - 'multi': hay otras ubicaciones; sus cantidades son físicas y confirmadas
 *   (un "0.00" es cero, no falta de datos).
 * - 'unknown': servidor o snapshot anterior sin el dato.
 * Nunca cambia lo vendible ni las reglas de venta: eso sigue siendo la
 * ubicación de venta.
 */
export function posLocationStockState(product: {
  location_stock?: { others: unknown[] } | null;
}): 'single' | 'multi' | 'unknown' {
  if (product.location_stock === undefined) return 'unknown';
  if (product.location_stock === null || product.location_stock.others.length === 0) return 'single';
  return 'multi';
}

/** true si hay algo vendible en la ubicación principal (filtro "Solo con stock"). */
export function posHasSellableStock(product: PosStockFields): boolean {
  const sellable = toNumber(posSellableQuantity(product));
  return Number.isFinite(sellable) && sellable > 0;
}

/**
 * ¿Se puede agregar el producto al carrito?
 *
 * - `true` (el negocio vende sin stock, configurado explícitamente): siempre;
 *   el servidor valida la venta (incluye físico cero y unidades reservadas).
 * - `false`: solo si hay unidades vendibles (físico − reservado > 0).
 * - `null` (el dispositivo no conoce la configuración: respuesta de un
 *   servidor anterior sin snapshot): criterio previo al bloque A, físico > 0.
 *   Un producto con unidades pero todo reservado se puede agregar y el
 *   servidor responde «… sin unidades disponibles en …».
 */
export function posCanAddProduct(
  product: PosStockFields,
  allowSellWithoutStock: boolean | null,
): boolean {
  if (allowSellWithoutStock === true) return true;
  if (allowSellWithoutStock === false) return posHasSellableStock(product);
  const physical = toNumber(product.stock_quantity);
  return Number.isFinite(physical) && physical > 0;
}

/**
 * Configuración efectiva de «vender sin stock»: la primera fuente conocida,
 * en orden de frescura (respuesta del catálogo online, snapshot offline).
 * `null` si ninguna la informa.
 */
export function resolveAllowSellWithoutStock(
  ...sources: Array<boolean | null | undefined>
): boolean | null {
  for (const source of sources) {
    if (typeof source === 'boolean') return source;
  }
  return null;
}
