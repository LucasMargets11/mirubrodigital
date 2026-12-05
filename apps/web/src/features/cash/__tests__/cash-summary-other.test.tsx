/**
 * Bloque OT — el resumen de caja rotula `other` como «Otro», separado del
 * efectivo, y `account` histórico conserva «Cuenta corriente».
 */
import React from 'react';
import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import { CashSummaryCards } from '../components/cash-summary-cards';
import { getMethodLabel } from '../utils';
import type { CashSession } from '../types';

describe('CashSummaryCards — «Otro»', () => {
  it('muestra «Otro» aparte y el efectivo esperado sin él', () => {
    const session = {
      id: 's-1',
      opening_cash_amount: '1000.00',
      totals: {
        payments_total: '1500.00',
        payments_by_method: { cash: '600.00', other: '400.00', account: '500.00' },
        cash_payments_total: '600.00',
        movements_in_total: '0.00',
        movements_out_total: '0.00',
        movements_cash_in_total: '0.00',
        movements_cash_out_total: '0.00',
        cash_expected_total: '1600.00',
        sales_count: 3,
        pending_sales_count: 0,
        pending_sales_total: '0.00',
      },
    } as unknown as CashSession;

    render(<CashSummaryCards session={session} />);
    const row = (label: string) => screen.getByText(label).parentElement!.textContent ?? '';
    expect(row('Otro')).toMatch(/400/);
    expect(row('Efectivo')).toMatch(/600/);
    expect(row('Cuenta corriente')).toMatch(/500/);
    // Efectivo esperado = inicial 1.000 + efectivo 600 (ni «Otro» ni cuenta corriente).
    expect(screen.getByText('Efectivo esperado').parentElement!.textContent).toMatch(/1\.600/);
  });

  it('movimientos no efectivo: se registran pero no cambian el esperado', () => {
    // Escenario de caja ficticia: inicial 1.000, venta efectivo 1.200,
    // venta «Otro» 1.800, ingreso efectivo 300, egreso efectivo 100,
    // ingreso no efectivo 500, egreso no efectivo 200 → esperado 2.400.
    const session = {
      id: 's-2',
      opening_cash_amount: '1000.00',
      totals: {
        payments_total: '3000.00',
        payments_by_method: { cash: '1200.00', other: '1800.00' },
        cash_payments_total: '1200.00',
        movements_in_total: '800.00',
        movements_out_total: '300.00',
        movements_cash_in_total: '300.00',
        movements_cash_out_total: '100.00',
        cash_expected_total: '2400.00',
        sales_count: 2,
        pending_sales_count: 0,
        pending_sales_total: '0.00',
      },
    } as unknown as CashSession;

    render(<CashSummaryCards session={session} />);
    expect(screen.getByText('Ingresos').parentElement!.textContent).toMatch(/800/);
    expect(screen.getByText('Egresos').parentElement!.textContent).toMatch(/300/);
    expect(screen.getByText(/En efectivo:/).textContent).toMatch(/300.*100/);
    expect(screen.getByText('Efectivo esperado').parentElement!.textContent).toMatch(/2\.400/);
  });

  it('etiquetas', () => {
    expect(getMethodLabel('other')).toBe('Otro');
    expect(getMethodLabel('account')).toBe('Cuenta corriente');
    expect(getMethodLabel('cash')).toBe('Efectivo');
  });
});
