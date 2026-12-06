/**
 * Bloque PR (A6) — «+ Movimiento» del POS ofrece «Otro» y lo envía como `other`.
 */
import React from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { PosMovementModal } from '../components/PosMovementModal';

const mocks = vi.hoisted(() => ({
  mutateAsync: vi.fn(),
}));

vi.mock('@/features/pos/cash-hooks', () => ({
  usePosCreateCashMovement: () => ({ mutateAsync: mocks.mutateAsync, isPending: false }),
  usePosErrorHandler: () => (err: unknown) => (err instanceof Error ? err.message : 'Error'),
}));

afterEach(() => {
  mocks.mutateAsync.mockReset();
});

function methodSelect(): HTMLSelectElement {
  return screen.getByLabelText('Método de pago') as HTMLSelectElement;
}

describe('PosMovementModal — medio «Otro»', () => {
  it('ofrece los medios canónicos, incluido «Otro» = other', () => {
    render(<PosMovementModal open onClose={() => undefined} />);
    const options = Array.from(methodSelect().options).map((o) => [o.value, o.textContent]);
    expect(options).toEqual([
      ['cash', 'Efectivo'],
      ['transfer', 'Transferencia'],
      ['debit', 'Débito'],
      ['credit', 'Crédito'],
      ['wallet', 'Billetera'],
      ['account', 'Cuenta corriente'],
      ['other', 'Otro'],
    ]);
  });

  it('envía method=other con el contrato existente', async () => {
    mocks.mutateAsync.mockResolvedValue({});
    render(<PosMovementModal open onClose={() => undefined} />);
    fireEvent.change(screen.getByLabelText('Tipo'), { target: { value: 'in' } });
    fireEvent.change(methodSelect(), { target: { value: 'other' } });
    fireEvent.change(screen.getByLabelText('Monto'), { target: { value: '750' } });
    fireEvent.submit(methodSelect().closest('form') as HTMLFormElement);

    await waitFor(() => expect(mocks.mutateAsync).toHaveBeenCalledTimes(1));
    expect(mocks.mutateAsync).toHaveBeenCalledWith({
      movement_type: 'in',
      category: 'other',
      method: 'other',
      amount: '750.00',
      note: '',
    });
  });
});
