/**
 * Bloque CJ (A11) — filtros «Caja» y «Operador» de reportes.
 */
import React from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

vi.mock('@/features/reports/api', () => ({
  getReportFilterOptions: vi.fn(async () => ({
    registers: [
      { id: 'r-1', name: 'Caja Local', is_active: true },
      { id: 'r-9', name: 'Caja Vieja', is_active: false },
    ],
    users: [{ id: '12', name: 'Carla Gestión' }],
    employees: [{ id: 'e-1', name: 'Cajero ficticio', code: 'CAJAPR', is_active: true }],
  })),
}));

import { ReportsFilters, operatorQueryParams, type ReportsFiltersValue } from '@/modules/reports/components/filters';

function renderFilters(onChange = vi.fn()) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const value: ReportsFiltersValue = { preset: 'last7', from: '2026-11-11', to: '2026-11-18' };
  render(
    <QueryClientProvider client={client}>
      <ReportsFilters value={value} onChange={onChange} showRegister showUser operatorLabel="Registró el cobro" />
    </QueryClientProvider>,
  );
  return onChange;
}

describe('operatorQueryParams', () => {
  it('separa usuario de Gestión y empleado POS en parámetros distintos', () => {
    expect(operatorQueryParams('user:12')).toEqual({ user_id: '12' });
    expect(operatorQueryParams('employee:e-1')).toEqual({ employee_id: 'e-1' });
    expect(operatorQueryParams('')).toEqual({});
    expect(operatorQueryParams(undefined)).toEqual({});
    expect(operatorQueryParams('carla')).toEqual({});
  });
});

describe('ReportsFilters — caja y operador', () => {
  it('ofrece cajas del servidor más «Sin caja registrada»', async () => {
    renderFilters();
    const select = (await screen.findByLabelText('Caja')) as HTMLSelectElement;
    await waitFor(() => expect(select.options.length).toBe(4));
    expect(Array.from(select.options).map((o) => [o.value, o.textContent])).toEqual([
      ['', 'Todas'],
      ['r-1', 'Caja Local'],
      ['r-9', 'Caja Vieja (inactiva)'],
      ['none', 'Sin caja registrada'],
    ]);
  });

  it('operador: selector agrupado, ya no texto libre', async () => {
    const onChange = renderFilters();
    const select = (await screen.findByLabelText('Registró el cobro')) as HTMLSelectElement;
    await waitFor(() => expect(select.options.length).toBe(3));
    expect(select.tagName).toBe('SELECT');
    const groups = Array.from(select.querySelectorAll('optgroup')).map((g) => [
      g.label,
      Array.from(g.querySelectorAll('option')).map((o) => o.value),
    ]);
    expect(groups).toEqual([
      ['Usuarios de Gestión', ['user:12']],
      ['Empleados del POS', ['employee:e-1']],
    ]);
    fireEvent.change(select, { target: { value: 'employee:e-1' } });
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ operator: 'employee:e-1' }));
  });
});
