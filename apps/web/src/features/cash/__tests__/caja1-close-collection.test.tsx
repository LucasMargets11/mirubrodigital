/**
 * CAJA-1 — cerrar la caja no cobra deudas por omisión.
 *
 * - «Cobrar ventas pendientes al cerrar» empieza desmarcado cada vez y vuelve a
 *   desmarcarse si cambian las pendientes.
 * - Sin marcarlo, el cierre no manda el pedido de cobro.
 * - Marcado: antes de enviar muestra cuántas ventas, qué importe y con qué medio
 *   se registran, y pide confirmar que el dinero se recibió. Lo confirmado viaja
 *   al servidor, que rechaza (409) si ya no coincide.
 */
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ApiError } from '@/lib/api/client';

import type { CashSession } from '../types';

const state = vi.hoisted(() => ({ close: vi.fn() }));

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('../hooks', () => ({
    useCloseCashSession: () => ({ mutateAsync: state.close, isPending: false }),
}));

import { CloseCashForm } from '../components/close-cash-form';

function session(pendingCount: number, pendingTotal: string, id = 's-1'): CashSession {
    return {
        id,
        status: 'open',
        register: null,
        opening_cash_amount: '10000.00',
        closing_cash_counted: null,
        expected_cash_total: null,
        difference_amount: null,
        closing_note: '',
        opened_by: null,
        opened_by_name: 'Cajera',
        closed_by: null,
        opened_at: '2026-11-23T19:09:00Z',
        closed_at: null,
        totals: {
            payments_total: '83750.00',
            payments_by_method: {},
            cash_payments_total: '40250.00',
            movements_in_total: '0',
            movements_out_total: '0',
            movements_cash_in_total: '0',
            movements_cash_out_total: '0',
            cash_expected_total: '50250.00',
            sales_count: 4,
            pending_sales_count: pendingCount,
            pending_sales_total: pendingTotal,
        },
    };
}

const checkbox = () => screen.getByRole('checkbox') as HTMLInputElement;
const counted = () => screen.getByRole('spinbutton') as HTMLInputElement;

describe('CloseCashForm — CAJA-1', () => {
    afterEach(() => {
        state.close.mockReset();
    });

    it('empieza desmarcado y cerrar sin marcar no pide cobrar la deuda', async () => {
        state.close.mockResolvedValue({ session: session(1, '5000.00'), collection_summary: null });
        render(<CloseCashForm session={session(1, '5000.00')} canManage />);
        expect(checkbox().checked).toBe(false);
        expect(screen.getByText(/Si no lo marcás, la deuda queda pendiente/)).toBeTruthy();
        fireEvent.change(counted(), { target: { value: '50250' } });
        fireEvent.click(screen.getByRole('button', { name: 'Cerrar caja' }));
        await waitFor(() => expect(state.close).toHaveBeenCalledTimes(1));
        const payload = state.close.mock.calls[0][0].payload;
        expect(payload).toEqual({ closing_cash_counted: 50250, note: '' });
        expect(payload).not.toHaveProperty('collect_pending_sales');
        await screen.findByText(/Las ventas pendientes siguen pendientes/);
    });

    it('marcado: muestra qué se registra, pide confirmar el dinero recibido y envía lo confirmado', async () => {
        state.close.mockResolvedValue({
            session: session(0, '0'),
            collection_summary: { collected_count: 1, skipped_count: 0, total_collected: '5000.00', sale_ids: ['v4'], errors: [] },
        });
        render(<CloseCashForm session={session(1, '5000.00')} canManage />);
        fireEvent.click(checkbox());
        // Aviso previo y esperado con el cobro incluido.
        expect(screen.getByRole('note').textContent).toMatch(/saldo de 1 venta como cobrado en efectivo, por \$\s?5\.000/);
        expect(screen.getByText(/Incluye \$\s?5\.000 de ventas pendientes/)).toBeTruthy();
        fireEvent.change(counted(), { target: { value: '55250' } });
        fireEvent.click(screen.getByRole('button', { name: 'Revisar cobro y cerrar' }));
        // Primer paso: nada se envía todavía.
        const dialog = await screen.findByRole('alertdialog');
        expect(state.close).not.toHaveBeenCalled();
        expect(dialog.textContent).toMatch(/1 cobro en efectivo por \$\s?5\.000/);
        expect(dialog.textContent).toMatch(/recibiste ese dinero/);
        fireEvent.click(screen.getByRole('button', { name: /Recibí .*5\.000: cobrar y cerrar/ }));
        await waitFor(() => expect(state.close).toHaveBeenCalledTimes(1));
        expect(state.close.mock.calls[0][0].payload).toEqual({
            closing_cash_counted: 55250,
            note: '',
            collect_pending_sales: true,
            confirmed_pending_count: 1,
            confirmed_pending_total: '5000.00',
        });
        await screen.findByText(/Cobros registrados en efectivo: 1/);
    });

    it('«Volver» desde la confirmación no envía nada', async () => {
        render(<CloseCashForm session={session(2, '7500.50')} canManage />);
        fireEvent.click(checkbox());
        fireEvent.change(counted(), { target: { value: '1' } });
        fireEvent.click(screen.getByRole('button', { name: 'Revisar cobro y cerrar' }));
        await screen.findByRole('alertdialog');
        fireEvent.click(screen.getByRole('button', { name: 'Volver' }));
        expect(screen.queryByRole('alertdialog')).toBeNull();
        expect(state.close).not.toHaveBeenCalled();
    });

    it('si cambian las pendientes, la opción se desmarca y hay que decidir de nuevo', () => {
        const { rerender } = render(<CloseCashForm session={session(1, '5000.00')} canManage />);
        fireEvent.click(checkbox());
        expect(checkbox().checked).toBe(true);
        rerender(<CloseCashForm session={session(2, '9000.00')} canManage />);
        expect(checkbox().checked).toBe(false);
        // Otra caja: también empieza desmarcado.
        fireEvent.click(checkbox());
        rerender(<CloseCashForm session={session(2, '9000.00', 's-2')} canManage />);
        expect(checkbox().checked).toBe(false);
    });

    it('409 del servidor: informa que no se cobró ni cerró y desmarca', async () => {
        state.close.mockRejectedValue(new ApiError('cambiaron', 409, {
            code: 'PENDING_SALES_CHANGED', pending_sales_count: '2', pending_sales_total: '9000.00',
        }));
        render(<CloseCashForm session={session(1, '5000.00')} canManage />);
        fireEvent.click(checkbox());
        fireEvent.change(counted(), { target: { value: '55250' } });
        fireEvent.click(screen.getByRole('button', { name: 'Revisar cobro y cerrar' }));
        fireEvent.click(await screen.findByRole('button', { name: /cobrar y cerrar/ }));
        await screen.findByText(/No se cobró nada ni se cerró la caja/);
        expect(screen.getByText(/ahora 2 por \$\s?9\.000/)).toBeTruthy();
        expect(checkbox().checked).toBe(false);
    });
});
