/**
 * Modal de cobro de Caja frente a resultados inciertos (T2b.2).
 *
 * Prueba integrada: el modal real, con react-query y el hook real, contra un
 * servidor de cobros simulado que replica las reglas del backend
 * (cash/serializers.py): misma clave y contenido → el mismo pago (200);
 * misma clave con otro contenido → 409; nunca por encima del saldo (400);
 * cada pago registrado genera un ingreso. La «respuesta perdida» se simula
 * registrando el pago en el servidor y fallando la red al devolverlo.
 */
import React from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiError } from '@/lib/api/client';
import type { CashPaymentPayload, SalesWithBalance } from '../../types';

type Recorded = { id: string; key?: string; method: string; amount: number };

class FakeCashServer {
    payments: Recorded[] = [];
    incomes: { paymentId: string; amount: number; method: string }[] = [];
    received: CashPaymentPayload[] = [];
    /** Próxima respuesta forzada: 'lose' registra y pierde la respuesta; 'network' falla antes de llegar. */
    next: Array<'lose' | 'network' | 'reject' | 'conflict' | 'ok'> = [];

    constructor(public total = 1000) {}

    get balance() {
        return this.total - this.payments.reduce((sum, p) => sum + p.amount, 0);
    }

    handle(payload: CashPaymentPayload) {
        this.received.push(payload);
        const mode = this.next.shift() ?? 'ok';
        if (mode === 'network') throw new TypeError('Failed to fetch');
        if (mode === 'reject') throw new ApiError('El pago supera el saldo pendiente.', 400, {});
        if (mode === 'conflict') throw new ApiError('Esta clave ya se usó para otro cobro', 409, {});
        const existing = this.payments.find((p) => p.key && p.key === payload.client_payment_id);
        if (existing) {
            const same = existing.method === payload.method && existing.amount === payload.amount;
            if (!same) throw new ApiError('Esta clave ya se usó para otro cobro', 409, {});
            return { id: existing.id, duplicate: true };
        }
        if (payload.amount > this.balance) throw new ApiError('El pago supera el saldo pendiente.', 400, {});
        const payment = { id: `p-${this.payments.length + 1}`, key: payload.client_payment_id, method: payload.method, amount: payload.amount };
        this.payments.push(payment);
        this.incomes.push({ paymentId: payment.id, amount: payment.amount, method: payment.method });
        if (mode === 'lose') throw new TypeError('Failed to fetch'); // registrado, respuesta perdida
        return { id: payment.id, duplicate: false };
    }
}

let server: FakeCashServer;

vi.mock('../../api', async (importOriginal) => {
    const original = await importOriginal<Record<string, unknown>>();
    return {
        ...original,
        createPayment: (payload: CashPaymentPayload) => Promise.resolve().then(() => server.handle(payload)),
    };
});

vi.mock('@/components/ui/modal', () => ({
    Modal: ({ open, children }: { open: boolean; children: React.ReactNode }) => (open ? <div>{children}</div> : null),
}));

import { CollectPaymentModal, unresolvedStorageKey } from '../collect-payment-modal';

const sale = {
    id: '22222222-2222-4222-8222-222222222222',
    number: 9,
    total: '1000.00',
    paid_total: '0.00',
    balance: '1000.00',
} as unknown as SalesWithBalance;

function setup(props: Partial<React.ComponentProps<typeof CollectPaymentModal>> = {}) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    const onClose = vi.fn();
    const ui = (open: boolean) => (
        <QueryClientProvider client={client}>
            <CollectPaymentModal open={open} sale={sale} sessionId="s-1" canManage onClose={onClose} {...props} />
        </QueryClientProvider>
    );
    const view = render(ui(true));
    return { onClose, rerenderOpen: (open: boolean) => view.rerender(ui(open)) };
}

const amountInput = () => screen.getByRole('spinbutton') as HTMLInputElement;
const methodSelect = () => screen.getByRole('combobox') as HTMLSelectElement;
const submit = () => fireEvent.click(screen.getByRole('button', { name: 'Registrar cobro' }));

describe('CollectPaymentModal — cobros inciertos', () => {
    beforeEach(() => {
        server = new FakeCashServer(1000);
        window.localStorage.clear();
    });

    afterEach(() => {
        window.localStorage.clear();
    });

    it('respuesta perdida de $300: bloquea cambios, reconcilia y deja un solo pago e ingreso con saldo $700', async () => {
        const { onClose } = setup();
        fireEvent.change(amountInput(), { target: { value: '300' } });
        server.next = ['lose'];
        submit();

        expect(await screen.findByText(/No sabemos si este cobro quedó registrado/)).toBeTruthy();
        expect(server.payments).toHaveLength(1); // el servidor sí lo registró

        // Mientras siga incierto, no se puede cambiar medio ni importe, ni registrar otro.
        expect(amountInput().disabled).toBe(true);
        expect(methodSelect().disabled).toBe(true);
        fireEvent.change(amountInput(), { target: { value: '500' } });
        fireEvent.change(methodSelect(), { target: { value: 'debit' } });
        expect(amountInput().value).toBe('300');
        expect(methodSelect().value).toBe('cash');
        expect((screen.getByRole('button', { name: 'Registrar cobro' }) as HTMLButtonElement).disabled).toBe(true);
        expect(screen.queryByRole('button', { name: '+ Agregar pago' })).toBeNull();

        // Reconciliación: mismo contenido, misma clave.
        fireEvent.click(screen.getByRole('button', { name: 'Verificar cobro' }));
        await waitFor(() => expect(screen.getByTestId('payment-row-confirmed')).toBeTruthy());
        const [first, second] = server.received;
        expect(second.client_payment_id).toBe(first.client_payment_id);
        expect(second).toMatchObject({ method: 'cash', amount: 300, session_id: 's-1' });

        expect(server.payments).toEqual([expect.objectContaining({ method: 'cash', amount: 300 })]);
        expect(server.incomes).toHaveLength(1);
        expect(server.balance).toBe(700);
        expect(screen.getByTestId('collect-balance').textContent).toMatch(/700/);
        // Un cobro adicional es una acción nueva: no se agrega solo ni se cierra la ventana.
        expect(screen.queryByTestId('payment-row-draft')).toBeNull();
        expect(screen.getByRole('button', { name: '+ Agregar pago' })).toBeTruthy();
        expect(onClose).not.toHaveBeenCalled();
        expect(window.localStorage.getItem(unresolvedStorageKey(sale.id))).toBeNull();
    });

    it('rechazo confirmado sin escrituras: permite corregir y reenviar con una clave nueva', async () => {
        const { onClose } = setup();
        fireEvent.change(amountInput(), { target: { value: '300' } });
        server.next = ['reject'];
        submit();
        expect(await screen.findByText('El pago supera el saldo pendiente.')).toBeTruthy();
        expect(server.payments).toHaveLength(0);
        expect(amountInput().disabled).toBe(false);

        fireEvent.change(amountInput(), { target: { value: '250' } });
        submit();
        await waitFor(() => expect(onClose).toHaveBeenCalled());
        expect(server.payments).toEqual([expect.objectContaining({ amount: 250 })]);
        expect(server.received[1].client_payment_id).not.toBe(server.received[0].client_payment_id);
    });

    it('incierto que nunca llegó al servidor: verificar lo registra una sola vez', async () => {
        setup();
        fireEvent.change(amountInput(), { target: { value: '300' } });
        server.next = ['network'];
        submit();
        expect(await screen.findByRole('button', { name: 'Verificar cobro' })).toBeTruthy();
        expect(server.payments).toHaveLength(0);
        fireEvent.click(screen.getByRole('button', { name: 'Verificar cobro' }));
        await waitFor(() => expect(screen.getByTestId('payment-row-confirmed')).toBeTruthy());
        expect(server.payments).toHaveLength(1);
        expect(server.balance).toBe(700);
    });

    it('409: queda en revisión, sin clave nueva ni reenvío automático', async () => {
        setup();
        fireEvent.change(amountInput(), { target: { value: '300' } });
        server.next = ['conflict'];
        submit();
        expect(await screen.findByText(/Esta clave ya corresponde a otro cobro/)).toBeTruthy();
        expect(screen.queryByRole('button', { name: 'Verificar cobro' })).toBeNull();
        expect(amountInput().disabled).toBe(true);
        expect((screen.getByRole('button', { name: 'Registrar cobro' }) as HTMLButtonElement).disabled).toBe(true);
        expect(server.received).toHaveLength(1);
        expect(window.localStorage.getItem(unresolvedStorageKey(sale.id))).toContain('"conflict"');
        // Descartar es una acción explícita después de revisar.
        fireEvent.click(screen.getByRole('button', { name: /descartar este intento/ }));
        expect(window.localStorage.getItem(unresolvedStorageKey(sale.id))).toBeNull();
    });

    it('cerrar y reabrir con un cobro incierto: vuelve con su clave para verificarlo', async () => {
        const { rerenderOpen } = setup();
        fireEvent.change(amountInput(), { target: { value: '300' } });
        server.next = ['lose'];
        submit();
        expect(await screen.findByRole('button', { name: 'Verificar cobro' })).toBeTruthy();
        expect(screen.getByRole('button', { name: 'Cerrar (queda guardado)' })).toBeTruthy();

        act(() => rerenderOpen(false));
        const stored = JSON.parse(window.localStorage.getItem(unresolvedStorageKey(sale.id)) ?? '[]');
        expect(stored).toEqual([expect.objectContaining({ amount: '300', method: 'cash', status: 'uncertain', key: server.received[0].client_payment_id })]);

        act(() => rerenderOpen(true));
        expect(await screen.findByRole('button', { name: 'Verificar cobro' })).toBeTruthy();
        expect(amountInput().value).toBe('300');
        expect(amountInput().disabled).toBe(true);
        fireEvent.click(screen.getByRole('button', { name: 'Verificar cobro' }));
        await waitFor(() => expect(screen.getByTestId('payment-row-confirmed')).toBeTruthy());
        expect(server.received[1].client_payment_id).toBe(server.received[0].client_payment_id);
        expect(server.payments).toHaveLength(1);
        expect(server.incomes).toHaveLength(1);
        expect(window.localStorage.getItem(unresolvedStorageKey(sale.id))).toBeNull();
    });

    it('cobro normal: registra, cierra la ventana y no deja nada guardado', async () => {
        const { onClose } = setup();
        fireEvent.change(amountInput(), { target: { value: '300' } });
        submit();
        await waitFor(() => expect(onClose).toHaveBeenCalled());
        expect(server.payments).toHaveLength(1);
        expect(window.localStorage.getItem(unresolvedStorageKey(sale.id))).toBeNull();
    });
});

describe('CollectPaymentModal — CAJA-1: «Cuenta corriente» no se ofrece', () => {
    beforeEach(() => {
        server = new FakeCashServer(1000);
        window.localStorage.clear();
    });

    afterEach(() => {
        window.localStorage.clear();
    });

    it('los medios de un cobro nuevo no incluyen «Cuenta corriente»', () => {
        setup();
        const values = Array.from(methodSelect().options).map((o) => o.value);
        expect(values).toEqual(['cash', 'debit', 'credit', 'transfer', 'wallet', 'other']);
        expect(screen.queryByText(/Cuenta corriente/)).toBeNull();
    });

    it('un intento guardado con `account` se verifica con su misma clave, sin convertirlo', async () => {
        const key = '33333333-3333-4333-8333-333333333333';
        window.localStorage.setItem(unresolvedStorageKey(sale.id), JSON.stringify([
            { key, method: 'account', amount: '300', reference: '', status: 'uncertain', sentSessionId: 's-1' },
        ]));
        // El intento anterior llegó a registrarse (histórico): el servidor lo reconoce por la clave.
        server.payments.push({ id: 'p-old', key, method: 'account', amount: 300 });
        setup();
        const option = Array.from(methodSelect().options).find((o) => o.value === 'account');
        expect(option?.disabled).toBe(true);
        expect(option?.textContent).toMatch(/Cuenta corriente \(no disponible\)/);
        expect(methodSelect().value).toBe('account');
        fireEvent.click(await screen.findByRole('button', { name: 'Verificar cobro' }));
        await waitFor(() => expect(screen.getByTestId('payment-row-confirmed')).toBeTruthy());
        expect(server.received.map((p) => [p.method, p.client_payment_id])).toEqual([['account', key]]);
        expect(server.payments).toHaveLength(1);
    });
});
