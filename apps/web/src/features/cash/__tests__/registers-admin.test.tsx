/**
 * Bloque A13 — administración de cajas físicas desde Gestión (Caja › Cajas).
 * Hooks de datos reemplazados por respuestas fijas.
 */
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiError } from '@/lib/api/client';

import type { CashRegister } from '../types';

const state = vi.hoisted(() => ({
    registers: [] as unknown[],
    create: vi.fn(),
    rename: vi.fn(),
    deactivate: vi.fn(),
    reactivate: vi.fn(),
}));

vi.mock('../hooks', () => ({
    useCashRegisters: () => ({ data: state.registers, isLoading: false, isError: false }),
    useCreateCashRegister: () => ({ mutateAsync: state.create, isPending: false }),
    useRenameCashRegister: () => ({ mutateAsync: state.rename, isPending: false }),
    useDeactivateCashRegister: () => ({ mutateAsync: state.deactivate, isPending: false }),
    useReactivateCashRegister: () => ({ mutateAsync: state.reactivate, isPending: false }),
}));

import { RegistersAdmin } from '../components/registers-admin';

function reg(id: string, name: string, extra: Partial<CashRegister> = {}): CashRegister {
    return { id, name, is_active: true, in_use: false, created_at: '', updated_at: '', ...extra };
}

const LOCAL = reg('r-1', 'Caja Local', { in_use: true });
const DEPO = reg('r-2', 'Caja Depósito');
const BAJA = reg('r-3', 'Caja Vieja', { is_active: false });

function row(name: string) {
    return screen.getByText(name).closest('tr') as HTMLElement;
}

describe('RegistersAdmin', () => {
    beforeEach(() => {
        state.registers = [LOCAL, DEPO, BAJA];
        state.create.mockReset();
        state.rename.mockReset();
        state.deactivate.mockReset();
        state.reactivate.mockReset();
    });

    it('lista estado y sesión, y aclara que la caja no cambia el origen de la mercadería', () => {
        render(<RegistersAdmin canManage />);
        expect(within(row('Caja Local')).getByText('Abierta')).toBeTruthy();
        expect(within(row('Caja Vieja')).getByText('Desactivada')).toBeTruthy();
        expect(screen.getByText(/no cambia de dónde sale la mercadería/)).toBeTruthy();
    });

    it('no ofrece desactivar una caja con sesión abierta ni eliminar', () => {
        render(<RegistersAdmin canManage />);
        const busy = within(row('Caja Local')).getByRole('button', { name: 'Desactivar' }) as HTMLButtonElement;
        expect(busy.disabled).toBe(true);
        expect(screen.queryByRole('button', { name: /eliminar|borrar/i })).toBeNull();
        expect(within(row('Caja Vieja')).getByRole('button', { name: 'Reactivar' })).toBeTruthy();
    });

    it('crea una caja y muestra el error de nombre duplicado del servidor', async () => {
        state.create.mockRejectedValueOnce(
            new ApiError('Bad Request', 400, {
                error: { code: 'DUPLICATE_NAME', message: 'Ya existe una caja llamada «Caja Local» en este negocio.' },
            }),
        );
        state.create.mockResolvedValueOnce(reg('r-4', 'Caja Mostrador'));
        render(<RegistersAdmin canManage />);

        fireEvent.click(screen.getByRole('button', { name: 'Nueva caja' }));
        fireEvent.change(screen.getByPlaceholderText('Caja mostrador'), { target: { value: 'Caja Local' } });
        fireEvent.click(screen.getByRole('button', { name: 'Guardar' }));
        expect(await screen.findByText(/Ya existe una caja llamada «Caja Local»/)).toBeTruthy();

        fireEvent.change(screen.getByPlaceholderText('Caja mostrador'), { target: { value: 'Caja Mostrador' } });
        fireEvent.click(screen.getByRole('button', { name: 'Guardar' }));
        await waitFor(() => expect(state.create).toHaveBeenLastCalledWith('Caja Mostrador'));
        expect(await screen.findByText(/Se creó «Caja Mostrador»/)).toBeTruthy();
    });

    it('desactiva, muestra el rechazo por sesión abierta y reactiva', async () => {
        state.deactivate.mockRejectedValueOnce(
            new ApiError('Bad Request', 400, {
                error: { code: 'REGISTER_IN_USE', message: 'La caja «Caja Depósito» tiene una sesión abierta. Cerrala antes de desactivarla.' },
            }),
        );
        state.reactivate.mockResolvedValueOnce({ ...BAJA, is_active: true });
        render(<RegistersAdmin canManage />);

        fireEvent.click(within(row('Caja Depósito')).getByRole('button', { name: 'Desactivar' }));
        const dialog = screen.getByRole('dialog');
        fireEvent.click(within(dialog).getByRole('button', { name: 'Desactivar' }));
        expect(await screen.findByText(/tiene una sesión abierta/)).toBeTruthy();
        expect(state.deactivate).toHaveBeenCalledWith('r-2');

        fireEvent.click(screen.getByRole('button', { name: 'Cancelar' }));
        fireEvent.click(within(row('Caja Vieja')).getByRole('button', { name: 'Reactivar' }));
        await waitFor(() => expect(state.reactivate).toHaveBeenCalledWith('r-3'));
        expect(await screen.findByText(/vuelve a ofrecerse al abrir caja/)).toBeTruthy();
    });

    it('sin permiso de administración solo lista', () => {
        render(<RegistersAdmin canManage={false} />);
        expect(screen.queryByRole('button', { name: 'Nueva caja' })).toBeNull();
        expect(screen.queryByRole('button', { name: 'Renombrar' })).toBeNull();
        expect(screen.getByText('Caja Depósito')).toBeTruthy();
    });
});
