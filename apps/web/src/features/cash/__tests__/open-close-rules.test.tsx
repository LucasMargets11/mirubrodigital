/**
 * A13.1 — el modal de apertura de Gestión sigue la regla del POS.
 * A13.2 — el autor del cierre distingue usuario de Gestión y empleado POS.
 */
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { closerText } from '@/features/reports/payment-attribution';
import type { CashClosure } from '@/features/reports/types';

import type { CashRegister } from '../types';

const state = vi.hoisted(() => ({
    registers: [] as unknown[],
    open: vi.fn(),
}));

vi.mock('../hooks', () => ({
    useCashRegisters: () => ({ data: state.registers, isLoading: false, isError: false }),
    useOpenCashSession: () => ({ mutateAsync: state.open, isPending: false }),
}));

import { OpenCashModal } from '../components/open-session-modal';

function reg(id: string, name: string, extra: Partial<CashRegister> = {}): CashRegister {
    return { id, name, is_active: true, in_use: false, created_at: '', updated_at: '', ...extra };
}

function submit() {
    fireEvent.click(screen.getByRole('button', { name: 'Abrir caja' }));
}

describe('OpenCashModal (Gestión) — regla de caja', () => {
    afterEach(() => {
        state.open.mockReset();
        state.registers = [];
    });

    it('sin cajas: avisa y abre sin register_id', async () => {
        render(<OpenCashModal open onClose={() => undefined} canManage />);
        expect(screen.getByText(/no tiene cajas configuradas/)).toBeTruthy();
        submit();
        await waitFor(() => expect(state.open).toHaveBeenCalled());
        expect(state.open.mock.calls[0][0]).not.toHaveProperty('register_id');
        // Sin «¿Quién abre?» no se manda null (el servidor lo rechaza).
        expect(state.open.mock.calls[0][0]).not.toHaveProperty('opened_by_name');
    });

    it('una sola activa: la muestra fija y deja que el servidor la asigne', async () => {
        state.registers = [reg('r-1', 'Mostrador'), reg('r-2', 'Vieja', { is_active: false })];
        render(<OpenCashModal open onClose={() => undefined} canManage />);
        expect(screen.getByText('Mostrador')).toBeTruthy();
        expect(screen.queryByRole('combobox')).toBeNull();
        expect(screen.queryByText(/Sin caja asignada/)).toBeNull();
        submit();
        await waitFor(() => expect(state.open).toHaveBeenCalled());
        expect(state.open.mock.calls[0][0]).not.toHaveProperty('register_id');
    });

    it('varias: exige elegir, sin opción «sin caja», y deshabilita las ocupadas', async () => {
        state.registers = [reg('r-1', 'Caja 1', { in_use: true }), reg('r-2', 'Caja 2')];
        render(<OpenCashModal open onClose={() => undefined} canManage />);
        expect(screen.queryByText(/Sin caja asignada/)).toBeNull();
        const busy = screen.getByRole('option', { name: 'Caja 1 (en uso)' }) as HTMLOptionElement;
        expect(busy.disabled).toBe(true);

        submit();
        expect(await screen.findByText('Elegí la caja en la que vas a trabajar.')).toBeTruthy();
        expect(state.open).not.toHaveBeenCalled();

        fireEvent.change(screen.getByRole('combobox'), { target: { value: 'r-2' } });
        submit();
        await waitFor(() => expect(state.open).toHaveBeenCalled());
        expect(state.open.mock.calls[0][0].register_id).toBe('r-2');
    });
});

describe('closerText — autor del cierre', () => {
    const base = { closed_by: null } as Pick<CashClosure, 'closed_by' | 'closed_by_actor'>;

    it('empleado POS', () => {
        expect(
            closerText({ ...base, closed_by_actor: { kind: 'employee', id: 'e', name: 'Lucía PR', code: 'CAJAPR2' } }),
        ).toBe('Lucía PR (Empleado POS · CAJAPR2)');
    });

    it('usuario de Gestión', () => {
        expect(closerText({ ...base, closed_by_actor: { kind: 'user', id: '1', name: 'Olga', code: null } })).toBe(
            'Olga (Usuario de Gestión)',
        );
    });

    it('sin evidencia: «No registrado», nunca quien abrió', () => {
        expect(closerText({ ...base, closed_by_actor: null })).toBe('No registrado');
    });
});
