import type { Order } from './types';

/**
 * Importes del detalle de un pedido, tal como los devuelve la API
 * (OrderSerializer: subtotal, discount_total, surcharge_total, total,
 * total_paid, pending_balance; DecimalField serializado como string).
 *
 * Los pedidos no tienen impuestos propios: no hay campo de impuestos en el
 * modelo ni en la respuesta, así que no se muestra una fila de impuestos.
 *
 * Un importe ausente o no numérico queda en null (se muestra «—»): nunca se
 * reemplaza por 0, para no ocultar un contrato roto.
 */
export type OrderSummaryRow = { key: string; label: string; value: number | null; emphasis?: boolean };

export function parseAmount(value: unknown): number | null {
    if (value === null || value === undefined || value === '') return null;
    const n = typeof value === 'number' ? value : Number(value);
    return Number.isFinite(n) ? n : null;
}

export function formatOrderAmount(value: number | null): string {
    if (value === null) return '—';
    return value < 0 ? `-$${Math.abs(value).toFixed(2)}` : `$${value.toFixed(2)}`;
}

type OrderAmountFields = Pick<Order, 'total' | 'total_paid' | 'pending_balance'> &
    Partial<Pick<Order, 'subtotal' | 'discount_total' | 'surcharge_total'>>;

export function orderSummaryRows(order: OrderAmountFields): OrderSummaryRow[] {
    const rows: OrderSummaryRow[] = [{ key: 'subtotal', label: 'Subtotal', value: parseAmount(order.subtotal) }];
    const discount = parseAmount(order.discount_total);
    if (discount !== null && discount !== 0) rows.push({ key: 'discount', label: 'Descuentos', value: -Math.abs(discount) });
    const surcharge = parseAmount(order.surcharge_total);
    if (surcharge !== null && surcharge !== 0) rows.push({ key: 'surcharge', label: 'Recargos', value: surcharge });
    rows.push({ key: 'total', label: 'Total', value: parseAmount(order.total), emphasis: true });
    rows.push({ key: 'paid', label: 'Pagado', value: parseAmount(order.total_paid) });
    return rows;
}
