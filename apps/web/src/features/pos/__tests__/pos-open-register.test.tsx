/**
 * Bloque CJ (A10) — apertura de caja del POS con su caja física.
 */
import React from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { PosOpenCashModal } from '../components/PosOpenCashModal';

const mocks = vi.hoisted(() => ({
  mutateAsync: vi.fn(),
  registers: { data: undefined as unknown, isLoading: false, isError: false },
}));

vi.mock('@/features/pos/cash-hooks', () => ({
  usePosOpenCashSession: () => ({ mutateAsync: mocks.mutateAsync, isPending: false }),
  usePosErrorHandler: () => (err: unknown) => (err instanceof Error ? err.message : 'Error'),
  usePosCashRegisters: () => mocks.registers,
}));

afterEach(() => {
  mocks.mutateAsync.mockReset();
  mocks.registers = { data: undefined, isLoading: false, isError: false };
});

function setRegisters(registers: Array<{ id: string; name: string; in_use: boolean }>) {
  mocks.registers = { data: { registers }, isLoading: false, isError: false };
}

function submit() {
  fireEvent.submit(screen.getByLabelText('Efectivo inicial').closest('form') as HTMLFormElement);
}

describe('PosOpenCashModal — caja física', () => {
  it('sin cajas configuradas: abre sin caja y lo dice', async () => {
    setRegisters([]);
    mocks.mutateAsync.mockResolvedValue({});
    render(<PosOpenCashModal open onClose={() => undefined} onAlreadyOpen={() => undefined} />);
    expect(screen.getByText(/no tiene cajas configuradas/)).toBeTruthy();
    submit();
    await waitFor(() => expect(mocks.mutateAsync).toHaveBeenCalledWith({ opening_cash_amount: '0.00' }));
  });

  it('una sola caja: se muestra fija y el servidor la asigna', async () => {
    setRegisters([{ id: 'r-1', name: 'Mostrador', in_use: false }]);
    mocks.mutateAsync.mockResolvedValue({});
    render(<PosOpenCashModal open onClose={() => undefined} onAlreadyOpen={() => undefined} />);
    expect(screen.getByText('Mostrador')).toBeTruthy();
    expect(screen.queryByLabelText('Caja')).toBeNull();
    submit();
    await waitFor(() => expect(mocks.mutateAsync).toHaveBeenCalledWith({ opening_cash_amount: '0.00' }));
  });

  it('varias cajas: exige elegir, deshabilita las ocupadas y envía register_id', async () => {
    setRegisters([
      { id: 'r-1', name: 'Caja Local', in_use: true },
      { id: 'r-2', name: 'Caja Depósito', in_use: false },
    ]);
    mocks.mutateAsync.mockResolvedValue({});
    render(<PosOpenCashModal open onClose={() => undefined} onAlreadyOpen={() => undefined} />);

    const select = screen.getByLabelText('Caja') as HTMLSelectElement;
    const options = Array.from(select.options).map((o) => [o.value, o.textContent, o.disabled]);
    expect(options).toEqual([
      ['', 'Elegí una caja…', false],
      ['r-1', 'Caja Local (en uso)', true],
      ['r-2', 'Caja Depósito', false],
    ]);

    submit();
    expect(await screen.findByText('Elegí la caja en la que vas a trabajar.')).toBeTruthy();
    expect(mocks.mutateAsync).not.toHaveBeenCalled();

    fireEvent.change(select, { target: { value: 'r-2' } });
    submit();
    await waitFor(() =>
      expect(mocks.mutateAsync).toHaveBeenCalledWith({ opening_cash_amount: '0.00', register_id: 'r-2' }),
    );
  });
});
