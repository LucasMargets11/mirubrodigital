/**
 * Cobro de un pedido desde el detalle.
 *
 * - La web llama a la acción real (POST /sales/orders/{id}/add_payment/), con
 *   `method` (valores de caja) e Idempotency-Key.
 * - «registrar pago» solo aparece con manage_cash y el módulo de caja.
 * - Doble clic: un solo envío. Reintento tras error: misma clave.
 */
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { canCollectOrderPayment, canConfirmOrder } from '@/features/gestion/order-payment-access';
import { OrderDetailPermissionsProvider } from '@/features/gestion/order-permissions';

const mocks = vi.hoisted(() => ({
    apiPost: vi.fn(),
    mutateAsync: vi.fn(),
    order: null as unknown,
    params: { id: 'order-1' },
}));

vi.mock('react', async () => {
    const actual = await vi.importActual<typeof import('react')>('react');
    // El runner usa React 18 (sin use()); la página solo lo usa para leer params.
    return { ...actual, use: () => mocks.params };
});

vi.mock('next/navigation', () => ({
    useRouter: () => ({ push: vi.fn(), back: vi.fn(), replace: vi.fn() }),
}));

vi.mock('@/lib/api/client', async () => {
    const actual = await vi.importActual<typeof import('@/lib/api/client')>('@/lib/api/client');
    return { ...actual, apiPost: (...args: unknown[]) => mocks.apiPost(...args) };
});

const idle = { mutate: vi.fn(), mutateAsync: vi.fn(), isPending: false };

vi.mock('@/features/gestion/hooks', () => ({
    useOrder: () => ({ data: mocks.order, isLoading: false, error: null }),
    useConfirmOrder: () => idle,
    useCancelOrder: () => idle,
    useMarkOrderPreparation: () => idle,
    useMarkOrderReady: () => idle,
    useDeliverOrder: () => idle,
    useRegisterOrderPayment: () => ({ mutateAsync: mocks.mutateAsync, isPending: false }),
}));

import { registerOrderPayment } from '@/features/gestion/api';
import OrderDetailPage from '../[id]/page';

const ORDER = {
    id: 'order-1', number: 'O-000010', customer: 'c-1', customer_name: 'Cliente ficticio',
    status: 'confirmed', payment_status: 'pending', subtotal: '13000.00', total: '13000.00',
    total_paid: '0.00', pending_balance: '13000.00', created_at: '2026-12-10T20:00:00-03:00',
    items: [], payments: [], history: [],
};

function renderDetail(canCollectPayment: boolean, order: Record<string, unknown> = ORDER, canConfirm = false) {
    mocks.order = order;
    return render(
        <QueryClientProvider client={new QueryClient()}>
            <OrderDetailPermissionsProvider value={{ canCollectPayment, canConfirm }}>
                <OrderDetailPage params={Promise.resolve({ id: 'order-1' })} />
            </OrderDetailPermissionsProvider>
        </QueryClientProvider>,
    );
}

function openModalAndFill(amount: string, method = 'cash') {
    fireEvent.click(screen.getByRole('button', { name: 'registrar pago' }));
    fireEvent.change(screen.getByRole('spinbutton'), { target: { value: amount } });
    fireEvent.change(screen.getByRole('combobox'), { target: { value: method } });
}

describe('cobro de pedido', () => {
    beforeEach(() => {
        mocks.apiPost.mockReset();
        mocks.mutateAsync.mockReset();
    });

    it('registerOrderPayment usa la acción real con Idempotency-Key', async () => {
        mocks.apiPost.mockResolvedValue({ id: 'order-1' });
        await registerOrderPayment('order-1', { amount: '5000', method: 'debit' }, 'clave-1');
        expect(mocks.apiPost).toHaveBeenCalledWith(
            '/api/v1/sales/orders/order-1/add_payment/',
            { amount: '5000', method: 'debit' },
            { headers: { 'Idempotency-Key': 'clave-1' } },
        );
    });

    it('permiso: manage_cash y módulo de caja', () => {
        expect(canCollectOrderPayment({ permissions: { manage_cash: true }, features: {} })).toBe(true);
        expect(canCollectOrderPayment({ permissions: { manage_cash: true }, features: { cash: false } })).toBe(false);
        expect(canCollectOrderPayment({ permissions: { manage_cash: false, create_sales: true }, features: {} })).toBe(false);
        expect(canCollectOrderPayment(null)).toBe(false);
    });

    it('el layout de servidor solo invoca la regla desde un módulo sin \'use client\'', () => {
        // Regresión: invocar una función de un módulo de cliente desde el layout
        // de servidor rompe el detalle en producción (vitest no aplica ese límite).
        const src = (rel: string) => readFileSync(join(__dirname, '..', '..', '..', '..', '..', '..', rel), 'utf-8');
        const layout = src('app/app/gestion/ventas/pedidos/[id]/layout.tsx');
        expect(layout).not.toMatch(/'use client'/);
        expect(layout).toMatch(/import \{ canCollectOrderPayment, canConfirmOrder \} from '@\/features\/gestion\/order-payment-access'/);
        expect(src('features/gestion/order-payment-access.ts')).not.toMatch(/^['"]use client['"]/m);
        expect(src('features/gestion/order-permissions.tsx')).not.toMatch(/export function canCollectOrderPayment/);
    });

    it('sin permiso de caja no se ofrece cobrar', () => {
        renderDetail(false);
        expect(screen.queryByRole('button', { name: 'registrar pago' })).toBeNull();
    });

    it('cobro parcial: envía importe, método de caja y una clave; doble clic = un envío', async () => {
        let resolve!: (v: unknown) => void;
        mocks.mutateAsync.mockReturnValue(new Promise((r) => { resolve = r; }));
        renderDetail(true);
        openModalAndFill('5000', 'debit');

        const submit = screen.getByRole('button', { name: 'Registrar' });
        await act(async () => {
            fireEvent.click(submit);
            fireEvent.click(submit);
        });
        expect(mocks.mutateAsync).toHaveBeenCalledTimes(1);
        const call = mocks.mutateAsync.mock.calls[0][0];
        expect(call).toMatchObject({ id: 'order-1', payload: { amount: '5000', method: 'debit' } });
        expect(call.idempotencyKey).toMatch(/^[0-9a-f-]{36}$/);
        await act(async () => resolve({ id: 'order-1' }));
        await waitFor(() => expect(screen.queryByRole('button', { name: 'Registrar' })).toBeNull());
    });

    it('reintento tras error conserva la clave; un cobro nuevo usa otra', async () => {
        mocks.mutateAsync
            // Forma real del ApiError: message genérico, el texto útil en payload.error.
            .mockRejectedValueOnce(Object.assign(new Error('Error inesperado en la API'), {
                status: 400, payload: { error: 'No hay sesión de caja abierta' },
            }))
            .mockResolvedValueOnce({ id: 'order-1' })
            .mockResolvedValueOnce({ id: 'order-1' });
        renderDetail(true);
        openModalAndFill('13000');

        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Registrar' })); });
        expect((await screen.findByRole('alert')).textContent).toContain('No hay sesión de caja abierta');
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Registrar' })); });
        const [first, retry] = mocks.mutateAsync.mock.calls.map((c) => c[0].idempotencyKey);
        expect(retry).toBe(first);

        await waitFor(() => expect(screen.queryByRole('button', { name: 'Registrar' })).toBeNull());
        openModalAndFill('100');
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Registrar' })); });
        expect(mocks.mutateAsync.mock.calls[2][0].idempotencyKey).not.toBe(first);
    });

    it('importe mayor al saldo: muestra el rechazo de la API y deja el modal abierto para corregir', async () => {
        mocks.mutateAsync
            .mockRejectedValueOnce(Object.assign(new Error('Error inesperado en la API'), {
                status: 400,
                payload: {
                    error: 'El importe $13000.01 supera el saldo pendiente $13000.00.',
                    code: 'amount_exceeds_balance', pending_balance: '13000.00',
                },
            }))
            .mockResolvedValueOnce({ id: 'order-1' });
        renderDetail(true);
        openModalAndFill('13000.01');

        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Registrar' })); });
        const alert = await screen.findByRole('alert');
        expect(alert.textContent).toBe('El importe $13000.01 supera el saldo pendiente $13000.00.');
        expect(alert.textContent).not.toContain('Error inesperado');
        // Sigue abierto, con el importe cargado, para corregirlo.
        expect((screen.getByRole('spinbutton') as HTMLInputElement).value).toBe('13000.01');
        expect(screen.getByRole('button', { name: 'Registrar' })).toBeTruthy();

        fireEvent.change(screen.getByRole('spinbutton'), { target: { value: '13000' } });
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Registrar' })); });
        expect(mocks.mutateAsync.mock.calls[1][0].payload.amount).toBe('13000');
        await waitFor(() => expect(screen.queryByRole('button', { name: 'Registrar' })).toBeNull());
    });

    it('«Confirmar Pedido» sigue el permiso confirm_orders (la API lo exige igual)', () => {
        expect(canConfirmOrder({ permissions: { confirm_orders: true } })).toBe(true);
        expect(canConfirmOrder({ permissions: { confirm_orders: false, create_orders: true, change_order_status: true } })).toBe(false);
        expect(canConfirmOrder(null)).toBe(false);

        const draft = { ...ORDER, status: 'draft' };
        const { unmount } = renderDetail(false, draft, false);
        expect(screen.queryByRole('button', { name: 'Confirmar Pedido' })).toBeNull();
        unmount();
        renderDetail(false, draft, true);
        expect(screen.getByRole('button', { name: 'Confirmar Pedido' })).toBeTruthy();
    });

    it('pedido pagado o cancelado: no se ofrece cobrar aunque haya permiso', () => {
        const { unmount } = renderDetail(true, { ...ORDER, payment_status: 'paid' });
        expect(screen.queryByRole('button', { name: 'registrar pago' })).toBeNull();
        unmount();
        renderDetail(true, { ...ORDER, status: 'cancelled' });
        expect(screen.queryByRole('button', { name: 'registrar pago' })).toBeNull();
    });
});
