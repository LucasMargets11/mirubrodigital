/**
 * Bloque VF — venta fraccionada: reglas puras de cantidad e importes del POS.
 */
import { describe, expect, it } from 'vitest';

import {
  addQuantities,
  canDecreaseQuantity,
  canIncreaseQuantity,
  cartSubtotalCents,
  centsToApi,
  formatPosQuantity,
  lineTotalCents,
  parsePosQuantity,
  percentOfCents,
  quantityToApi,
} from '../pos-quantity';

describe('parsePosQuantity', () => {
  it('accepts comma and dot as the same quantity', () => {
    expect(parsePosQuantity('1,5')).toEqual({ ok: true, quantity: 1.5 });
    expect(parsePosQuantity('1.5')).toEqual({ ok: true, quantity: 1.5 });
    expect(parsePosQuantity(' 0,25 ')).toEqual({ ok: true, quantity: 0.25 });
    expect(parsePosQuantity('3')).toEqual({ ok: true, quantity: 3 });
    expect(parsePosQuantity('2,50')).toEqual({ ok: true, quantity: 2.5 });
  });

  it.each([
    ['', /Ingresá una cantidad/],
    ['0', /mayor a 0/],
    ['0,00', /mayor a 0/],
    ['-1', /negativa/],
    ['abc', /Ingresá un número/],
    ['1,', /Ingresá un número/],
    ['1,234', /hasta 2 decimales/],
    ['1.2.3', /Ingresá un número/],
    ['100000000', /máximo/],
  ])('rejects %j without rounding', (raw, message) => {
    const result = parsePosQuantity(raw);
    expect(result.ok).toBe(false);
    if (result.ok === false) expect(result.message).toMatch(message);
  });

  it('accepts the backend maximum (SaleItem 10,2)', () => {
    expect(parsePosQuantity('99999999,99')).toEqual({ ok: true, quantity: 99999999.99 });
  });
});

describe('quantity arithmetic and formatting', () => {
  it('adds without floating point drift', () => {
    expect(addQuantities(0.1, 0.2)).toBe(0.3);
    expect(addQuantities(1.5, 1)).toBe(2.5);
    expect(addQuantities(2.5, -1)).toBe(1.5);
  });

  it('− only when the result stays above 0; + up to the maximum', () => {
    expect(canDecreaseQuantity(1.5)).toBe(true);
    expect(canDecreaseQuantity(1)).toBe(false);
    expect(canDecreaseQuantity(0.5)).toBe(false);
    expect(canIncreaseQuantity(1.5)).toBe(true);
    expect(canIncreaseQuantity(99999999.5)).toBe(false);
  });

  it('sends exact text and keeps integers as before', () => {
    expect(quantityToApi(1)).toBe('1');
    expect(quantityToApi(1.5)).toBe('1.5');
    expect(quantityToApi(0.25)).toBe('0.25');
    expect(quantityToApi(addQuantities(0.1, 0.2))).toBe('0.3');
    expect(quantityToApi(10.05)).toBe('10.05');
  });

  it('shows the Argentine format', () => {
    expect(formatPosQuantity(1.5)).toBe('1,5');
    expect(formatPosQuantity(2)).toBe('2');
    expect(formatPosQuantity(0.25)).toBe('0,25');
  });
});

describe('money in cents (server rule: line ROUND_HALF_UP, subtotal = Σ lines)', () => {
  it('1,5 × 1.000 = 1.500,00', () => {
    expect(lineTotalCents('1000.00', 1.5)).toBe(150_000);
  });

  it('rounds half up where floats would round down', () => {
    // 2.333,35 × 1,5 = 3.500,025 → 3.500,03 (Decimal ROUND_HALF_UP). En
    // float, (2333.35 * 1.5).toFixed(2) da "3500.02": el POS anterior
    // mandaba un pago que el servidor rechazaba por no sumar el total.
    expect((2333.35 * 1.5).toFixed(2)).toBe('3500.02');
    expect(lineTotalCents('2333.35', 1.5)).toBe(350_003);
    expect((1.15 * 1.5).toFixed(2)).toBe('1.72');
    expect(lineTotalCents('1.15', 1.5)).toBe(173);
    expect(lineTotalCents('333.33', 1.5)).toBe(50_000);
    expect(lineTotalCents('0.05', 0.5)).toBe(3); // 0,025 → 0,03
  });

  it('subtotal sums rounded lines', () => {
    const cart = [
      { product: { price: '333.33' }, quantity: 1.5 },
      { product: { price: '333.33' }, quantity: 1.5 },
    ];
    expect(cartSubtotalCents(cart)).toBe(100_000);
  });

  it('percent discount in cents and API text', () => {
    expect(percentOfCents(50_000, 10)).toBe(5_000);
    expect(percentOfCents(49_999, 10)).toBe(5_000); // 4.999,9 → 5.000
    expect(centsToApi(45_000)).toBe('450.00');
    expect(centsToApi(5)).toBe('0.05');
  });
});
