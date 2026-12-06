/**
 * Bloque TJ — clasificación explícita de pendientes offline antiguos con `card`.
 *
 * Hasta TJ la venta offline guardaba «Tarjeta» como `card`. El servidor nunca
 * lo aceptó en las líneas de pago (`cash.Payment.Method` solo tiene `debit` y
 * `credit`), así que esas ventas terminaban en 400 o seguían pendientes.
 *
 * La venta guardada conserva productos, cantidades, precio unitario, importe,
 * `client_order_id`, empleado y caja, pero nada que distinga débito de
 * crédito (la pantalla offline solo ofrecía «Tarjeta»). Por eso:
 * - `card` nunca se convierte solo a otro medio;
 * - la venta no se sincroniza hasta que el operador elige Débito o Crédito;
 * - la elección reemplaza solo el medio: mismo `client_order_id`, mismos
 *   renglones e importes. No se genera una identidad nueva.
 *
 * Reenviar con la misma clave es seguro: un payload con `card` falla la
 * validación del servidor antes de crear nada, así que esa clave no pudo
 * quedar registrada con otro medio; y si existiera una venta con esa clave,
 * el servidor la devuelve como duplicada sin modificarla.
 *
 * Funciones puras, sin React ni IndexedDB (la persistencia está en
 * `classifyOfflineSalePayment`, en offline-sales-store).
 */

import type {
  CardPaymentClassification,
  OfflinePaymentMethodCode,
  OfflineSaleQueueItem,
  StoredOfflinePaymentMethodCode,
} from './offline-sales-types';

/** Medios canónicos que el servidor acepta en una venta offline. */
export const CANONICAL_OFFLINE_PAYMENT_METHODS: readonly OfflinePaymentMethodCode[] = [
  'cash',
  'transfer',
  'debit',
  'credit',
  'other',
] as const;

export const CARD_CLASSIFICATION_OPTIONS: readonly CardPaymentClassification[] = [
  'debit',
  'credit',
] as const;

export const PAYMENT_CLASSIFICATION_REQUIRED_MESSAGE =
  'Venta guardada como «Tarjeta» sin indicar débito o crédito. Elegí el medio para poder sincronizarla.';

export function isCanonicalOfflinePaymentMethod(
  method: string,
): method is OfflinePaymentMethodCode {
  return (CANONICAL_OFFLINE_PAYMENT_METHODS as readonly string[]).includes(method);
}

/**
 * True cuando la venta tiene algún pago con un medio que el servidor no
 * acepta (en la práctica, el `card` heredado) y todavía no fue enviada con
 * éxito. Las ventas `synced` nunca se tocan.
 */
export function requiresPaymentClassification(item: OfflineSaleQueueItem): boolean {
  if (item.status === 'synced') return false;
  const payments = item.sale_payload?.payments ?? [];
  return payments.some((p) => !isCanonicalOfflinePaymentMethod(p.method));
}

/** Solo un pendiente antiguo `card` sin otros medios desconocidos se puede clasificar. */
export function canClassifyCardPayment(item: OfflineSaleQueueItem): boolean {
  if (item.status !== 'pending' && item.status !== 'failed') return false;
  const payments = item.sale_payload?.payments ?? [];
  if (!payments.some((p) => p.method === 'card')) return false;
  return payments.every((p) => p.method === 'card' || isCanonicalOfflinePaymentMethod(p.method));
}

function replaceCard<T extends { method: StoredOfflinePaymentMethodCode }>(
  lines: T[],
  method: CardPaymentClassification,
): T[] {
  return lines.map((line) => (line.method === 'card' ? { ...line, method } : line));
}

/**
 * Devuelve la venta con cada pago `card` reemplazado por el medio elegido.
 * Conserva identidad, renglones, importes y totales; vuelve a `pending` para
 * que el motor la tome. Lanza si la venta no admite clasificación.
 */
export function classifyLegacyCardPayment(
  item: OfflineSaleQueueItem,
  method: CardPaymentClassification,
  now: string = new Date().toISOString(),
): OfflineSaleQueueItem {
  if (!CARD_CLASSIFICATION_OPTIONS.includes(method)) {
    throw new Error('Medio de clasificación inválido: elegí débito o crédito.');
  }
  if (!canClassifyCardPayment(item)) {
    throw new Error('Esta venta no tiene un pago «Tarjeta» pendiente de clasificar.');
  }
  return {
    ...item,
    sale_payload: {
      ...item.sale_payload,
      payments: replaceCard(item.sale_payload.payments, method),
    },
    payment_snapshot: replaceCard(item.payment_snapshot ?? [], method),
    payment_classification: {
      original_method: 'card',
      classified_method: method,
      classified_at: now,
    },
    status: 'pending',
    retryable: true,
    last_error: null,
    updated_at: now,
  };
}
