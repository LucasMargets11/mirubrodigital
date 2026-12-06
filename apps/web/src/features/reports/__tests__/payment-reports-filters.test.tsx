/**
 * Bloque PR (A3/A4) — filtros de medio que el servidor aplica de verdad, y
 * caja/operador del reporte de Pagos sin suposiciones.
 */
import React from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import {
  PAYMENT_LINE_METHOD_OPTIONS,
  ReportsFilters,
  SALE_PAYMENT_METHOD_OPTIONS,
} from '@/modules/reports/components/filters';
import { NOT_RECORDED_LABEL, paymentOperatorLabel, paymentRegisterLabel } from '../payment-attribution';

function renderFilters(props: Partial<React.ComponentProps<typeof ReportsFilters>>) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ReportsFilters value={{ preset: 'last7', from: '2026-11-11', to: '2026-11-18' }} onChange={() => undefined} {...props} />
    </QueryClientProvider>,
  );
}

function optionValues(label: string): string[] {
  const select = screen.getByLabelText(label, { exact: false }) as HTMLSelectElement;
  return Array.from(select.options).map((o) => o.value);
}

describe('filtros de medio', () => {
  it('reporte por venta: solo Sale.PaymentMethod (débito/crédito = tarjeta)', () => {
    renderFilters({ showPaymentMethod: true });
    expect(optionValues('Medio de la venta')).toEqual(['', 'cash', 'card', 'transfer', 'other']);
    expect(SALE_PAYMENT_METHOD_OPTIONS.map((o) => o.value)).not.toContain('wallet');
    expect(SALE_PAYMENT_METHOD_OPTIONS.map((o) => o.value)).not.toContain('account');
  });

  it('reporte de pagos: los 7 medios de línea, billetera/cuenta corriente/otro separados', () => {
    renderFilters({ showMethod: true });
    expect(optionValues('Medio de pago')).toEqual(['', 'cash', 'debit', 'credit', 'transfer', 'wallet', 'account', 'other']);
    const labels = PAYMENT_LINE_METHOD_OPTIONS.map((o) => o.label);
    expect(new Set(labels).size).toBe(labels.length);
  });
});

const posSession = {
  id: 's-1',
  origin: 'pos' as const,
  opened_at: '2026-11-18T12:00:00Z',
  opened_by_name: 'Ana',
};

describe('caja y operador del reporte de pagos', () => {
  it('cobro POS: empleado que cobró; la caja se identifica por la sesión', () => {
    const payment = {
      register: null,
      terminal: null,
      cash_session: posSession,
      operator: { kind: 'employee' as const, id: 'e-1', name: 'Ana', code: 'CAJA-1' },
    };
    expect(paymentOperatorLabel(payment)).toEqual({ primary: 'Ana', secondary: 'Empleado POS · CAJA-1' });
    const register = paymentRegisterLabel(payment);
    expect(register.primary).toBe('Caja POS sin nombre');
    expect(register.secondary).toMatch(/^Sesión abierta por Ana · /);
  });

  it('cobro de Gestión: usuario que lo registró y caja física', () => {
    const payment = {
      register: { id: 'r-1', name: 'Caja Gestión' },
      terminal: null,
      cash_session: { ...posSession, origin: 'gestion' as const },
      operator: { kind: 'user' as const, id: '7', name: 'Carla Gestión', code: null },
    };
    expect(paymentOperatorLabel(payment)).toEqual({ primary: 'Carla Gestión', secondary: 'Usuario de Gestión' });
    expect(paymentRegisterLabel(payment)).toEqual({ primary: 'Caja Gestión', secondary: null });
  });

  it('histórico sin evidencia: «No registrado», nunca el abridor de la caja', () => {
    const payment = { register: null, terminal: null, cash_session: posSession, operator: null };
    expect(paymentOperatorLabel(payment)).toEqual({ primary: NOT_RECORDED_LABEL, secondary: null });
    expect(paymentOperatorLabel(payment).primary).not.toBe('Ana');
    // Respuesta anterior sin los campos nuevos.
    expect(paymentOperatorLabel({}).primary).toBe(NOT_RECORDED_LABEL);
    expect(paymentRegisterLabel({ register: null }).primary).toBe('Sin caja');
  });

  it('terminal registrada cuando no hay caja física', () => {
    expect(
      paymentRegisterLabel({ register: null, terminal: { id: 't', code: 'CAJA-01', name: 'Mostrador' }, cash_session: posSession }),
    ).toEqual({ primary: 'Mostrador', secondary: 'CAJA-01' });
  });
});
