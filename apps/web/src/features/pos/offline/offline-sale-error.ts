/**
 * Human-readable presentation helpers for the offline POS sale queue (PR-OFF-06).
 *
 * The sync engine stores a raw `last_error` string and a status on each queued
 * sale. The UI needs friendlier, operator-facing copy. These helpers translate
 * the stored metadata into readable Spanish messages and payment labels.
 *
 * Pure functions, no React — directly unit-testable.
 */

import type {
  OfflineSalePaymentSnapshot,
  OfflineSaleQueueItem,
  StoredOfflinePaymentMethodCode,
} from './offline-sales-types';
import {
  PAYMENT_CLASSIFICATION_REQUIRED_MESSAGE,
  requiresPaymentClassification,
} from './offline-payment-classification';

const PAYMENT_METHOD_LABELS: Record<StoredOfflinePaymentMethodCode, string> = {
  cash: 'Efectivo',
  transfer: 'Transferencia',
  debit: 'Débito',
  credit: 'Crédito',
  other: 'Otro',
  // Bloque TJ: pendiente antiguo, no se sabe si fue débito o crédito.
  card: 'Tarjeta (sin clasificar)',
};

/** Label for a single payment method code. */
export function paymentMethodLabel(method: StoredOfflinePaymentMethodCode): string {
  return PAYMENT_METHOD_LABELS[method] ?? 'Otro';
}

/**
 * Joins the distinct payment methods of a sale into a readable label, e.g.
 * "Efectivo" or "Efectivo + Tarjeta". Falls back to "—" when there are none.
 */
export function describeOfflineSalePayments(
  payments: OfflineSalePaymentSnapshot[],
): string {
  if (!payments?.length) return '—';
  const seen = new Set<string>();
  const labels: string[] = [];
  for (const payment of payments) {
    const label = paymentMethodLabel(payment.method);
    if (!seen.has(label)) {
      seen.add(label);
      labels.push(label);
    }
  }
  return labels.join(' + ');
}

/**
 * Produces a readable error message for a `failed`/`conflict` sale, or null for
 * any other status. Normalises the most common backend/engine errors (auth,
 * stock, closed cash drawer, network, conflict) and otherwise falls back to the
 * raw message or a generic "unknown error" copy.
 */
export function describeOfflineSaleError(sale: OfflineSaleQueueItem): string | null {
  // Bloque TJ: el 400 viejo de `card` no es un error genérico; tiene salida.
  if (requiresPaymentClassification(sale)) {
    return PAYMENT_CLASSIFICATION_REQUIRED_MESSAGE;
  }
  if (sale.status !== 'failed' && sale.status !== 'conflict') {
    return null;
  }

  if (sale.status === 'conflict') {
    return 'Conflicto con el servidor. Revisá esta venta antes de reintentar.';
  }

  const raw = (sale.last_error ?? '').toLowerCase();
  const needsReview = sale.status === 'failed' && sale.retryable === false;
  // Bloque TJ.2: un rechazo no reintentable no se reenvía solo. La venta se
  // conserva tal como se capturó (clave, renglones, precios y pagos) hasta que
  // alguien la revise; no se inventa la causa ni una resolución.
  const withReview = (text: string) =>
    needsReview
      ? `${text} Requiere revisión: la venta se conserva sin cambios y no se reenvía sola.`
      : text;

  // «caja» antes que «sesión»: «Necesitás abrir una sesión de caja…» es caja
  // cerrada, no una sesión POS vencida.
  if (raw.includes('caja')) {
    return withReview('La caja está cerrada. Abrí una caja para registrar la venta.');
  }
  if (raw.includes('autoriz') || raw.includes('sesión') || raw.includes('sesion')) {
    return withReview('Sesión no autorizada. Volvé a iniciar sesión en el POS.');
  }
  if (raw.includes('stock')) {
    return withReview('Stock insuficiente para uno o más productos.');
  }
  // Solo una falla reintentable puede prometer reintento automático.
  if (
    !needsReview &&
    (raw.includes('red') ||
      raw.includes('conexión') ||
      raw.includes('conexion') ||
      raw.includes('network'))
  ) {
    return 'Error de red al sincronizar. Se reintentará automáticamente.';
  }

  return withReview(sale.last_error || 'Error desconocido al sincronizar.');
}
