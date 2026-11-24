/**
 * T2.1 — Finanzas › Ventas por registrar.
 *
 * 1. Lista la venta incompleta con sus pagos y el motivo concreto.
 * 2. Sin manage_finance no se ofrece «Registrar en Tesorería».
 * 3. 409 (todavía falta la cuenta): mensaje sin movimientos.
 * 4. Recuperada: mensaje con la cantidad de movimientos y la lista se refresca.
 */
import React from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiError } from '@/lib/api/client';
import type { SaleTreasuryIssue } from '@/lib/api/treasury';

const listMock = vi.fn();
const recoverMock = vi.fn();

vi.mock('@/lib/api/treasury', () => ({
    listSaleTreasuryIssues: (...args: unknown[]) => listMock(...args),
    recoverSaleTreasuryIssue: (...args: unknown[]) => recoverMock(...args),
}));

vi.mock('next/link', () => ({
    default: ({ children, href }: { children: React.ReactNode; href: string }) => <a href={href}>{children}</a>,
}));

import { SaleTreasuryIssuesClient } from '../sale-treasury-issues-client';

const issue: SaleTreasuryIssue = {
    sale_id: '11111111-1111-4111-8111-111111111111',
    sale_number: 7,
    sale_status: 'completed',
    sale_created_at: '2026-11-21T10:00:00-03:00',
    total: '1000.00',
    payments: [
        { method: 'cash', method_label: 'Efectivo', amount: '400.00' },
        { method: 'debit', method_label: 'Débito', amount: '600.00' },
    ],
    treasury_status: 'incomplete',
    detail: 'Sin cuenta válida para: debit.',
    detected_detail: 'Sin cuenta válida para: debit.',
    detected_at: '2026-11-21T10:00:01-03:00',
    resolved_at: null,
    resolved_by: null,
    attempts: [],
    postings: [],
};

function renderClient(canManage = true) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    return render(
        <QueryClientProvider client={client}>
            <SaleTreasuryIssuesClient canManage={canManage} />
        </QueryClientProvider>,
    );
}

describe('Ventas por registrar (T2.1)', () => {
    beforeEach(() => {
        listMock.mockReset();
        recoverMock.mockReset();
        listMock.mockResolvedValue({ open_count: 1, results: [issue] });
    });

    it('muestra la venta incompleta con sus pagos y el motivo', async () => {
        renderClient();
        expect(await screen.findByText('Venta #7')).toBeTruthy();
        expect(screen.getByText('Efectivo $400.00 + Débito $600.00')).toBeTruthy();
        expect(screen.getByText('Sin cuenta válida para: debit.')).toBeTruthy();
        expect(screen.getByRole('button', { name: 'Registrar en Tesorería' })).toBeTruthy();
        expect(listMock).toHaveBeenCalledWith('open');
    });

    it('cobro en partes: muestra lo ya registrado y lo que falta', async () => {
        listMock.mockResolvedValue({
            open_count: 1,
            results: [{
                ...issue,
                payments: [
                    { method: 'cash', method_label: 'Efectivo', amount: '300.00' },
                    { method: 'debit', method_label: 'Débito', amount: '700.00' },
                ],
                pending_to_register: '700.00',
                postings: [{ account: 'Caja ficticia', amount: '300.00', method: 'cash' }],
            }],
        });
        renderClient();
        expect(await screen.findByText(/Falta registrar \$700\.00\./)).toBeTruthy();
        expect(screen.getByText(/Ya registrado: Caja ficticia \$300\.00/)).toBeTruthy();
    });

    it('sin manage_finance no ofrece la acción', async () => {
        renderClient(false);
        expect(await screen.findByText('Venta #7')).toBeTruthy();
        expect(screen.queryByRole('button', { name: 'Registrar en Tesorería' })).toBeNull();
    });

    it('409: informa que no se registró ningún movimiento', async () => {
        recoverMock.mockRejectedValue(new ApiError('Sin cuenta válida para: debit.', 409, {}));
        renderClient();
        fireEvent.click(await screen.findByRole('button', { name: 'Registrar en Tesorería' }));
        const status = await screen.findByRole('status');
        expect(status.textContent).toContain('No se registró ningún movimiento');
        expect(recoverMock).toHaveBeenCalledWith(issue.sale_id);
    });

    it('recuperada: confirma los movimientos y refresca la lista', async () => {
        recoverMock.mockResolvedValue({ ...issue, written: 2, resolved_at: '2026-11-21T11:00:00-03:00', treasury_status: 'posted' });
        renderClient();
        fireEvent.click(await screen.findByRole('button', { name: 'Registrar en Tesorería' }));
        await waitFor(() => expect(screen.getByRole('status').textContent).toContain('Venta #7 registrada en Tesorería (2 movimientos).'));
        await waitFor(() => expect(listMock.mock.calls.length).toBeGreaterThan(1));
    });

    it('recuperada: el aviso sigue visible aunque la venta salga de pendientes', async () => {
        recoverMock.mockResolvedValue({ ...issue, written: 2, resolved_at: '2026-11-21T11:00:00-03:00', treasury_status: 'posted' });
        listMock.mockResolvedValueOnce({ open_count: 1, results: [issue] }).mockResolvedValue({ open_count: 0, results: [] });
        renderClient();
        fireEvent.click(await screen.findByRole('button', { name: 'Registrar en Tesorería' }));
        expect(await screen.findByText('No hay ventas por registrar')).toBeTruthy();
        expect(screen.getByRole('status').textContent).toContain('Venta #7 registrada en Tesorería (2 movimientos).');
    });
});
