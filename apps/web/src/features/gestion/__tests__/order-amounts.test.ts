import { describe, expect, it } from 'vitest';

import { formatOrderAmount, orderSummaryRows, parseAmount } from '../order-amounts';
import { ORDER_DETAIL_KEYS, ORDER_DETAIL_RESPONSE, orderFixture } from './order-contract.fixture';

describe('importes del pedido (contrato OrderSerializer)', () => {
    it('la fixture tiene exactamente las claves que la API prueba', () => {
        expect(Object.keys(ORDER_DETAIL_RESPONSE).sort()).toEqual([...ORDER_DETAIL_KEYS].sort());
        expect(ORDER_DETAIL_RESPONSE).not.toHaveProperty('tax_amount');
        expect(ORDER_DETAIL_RESPONSE).not.toHaveProperty('total_amount');
    });

    it('subtotal, total y pagado salen de los campos reales; sin fila de impuestos', () => {
        const rows = orderSummaryRows(orderFixture());
        expect(rows.map((r) => [r.label, formatOrderAmount(r.value)])).toEqual([
            ['Subtotal', '$3600.00'],
            ['Total', '$3600.00'],
            ['Pagado', '$0.00'],
        ]);
        expect(rows.some((r) => /impuesto/i.test(r.label))).toBe(false);
    });

    it('muestra descuentos y recargos del pedido cuando existen', () => {
        const rows = orderSummaryRows(orderFixture({
            subtotal: '3600.00', discount_total: '200.00', surcharge_total: '50.00', total: '3450.00', total_paid: '1000.00',
        }));
        expect(rows.map((r) => [r.label, formatOrderAmount(r.value)])).toEqual([
            ['Subtotal', '$3600.00'],
            ['Descuentos', '-$200.00'],
            ['Recargos', '$50.00'],
            ['Total', '$3450.00'],
            ['Pagado', '$1000.00'],
        ]);
    });

    it('un importe ausente o inválido se muestra «—», nunca 0 ni NaN', () => {
        expect(parseAmount(undefined)).toBeNull();
        expect(parseAmount(null)).toBeNull();
        expect(parseAmount('')).toBeNull();
        expect(parseAmount('abc')).toBeNull();
        expect(parseAmount('0.00')).toBe(0);
        const rows = orderSummaryRows(orderFixture({ total: undefined }));
        const total = rows.find((r) => r.key === 'total')!;
        expect(formatOrderAmount(total.value)).toBe('—');
    });
});
