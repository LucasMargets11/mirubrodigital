/**
 * Creación → apertura del detalle, con la respuesta real de la API
 * (fixture con las mismas claves que prueba test_order_create_contract.py).
 *
 * Antes: POST /sales/orders/ devolvía solo los campos de entrada (sin id) y la
 * web navegaba a /pedidos/undefined; el detalle leía tax_amount/total_amount
 * (inexistentes) y mostraba $NaN.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { ORDER_DETAIL_RESPONSE, orderFixture } from '@/features/gestion/__tests__/order-contract.fixture';
import type { Order } from '@/features/gestion/types';

const mocks = vi.hoisted(() => ({
    push: vi.fn(),
    back: vi.fn(),
    createOrder: vi.fn(),
    order: null as unknown,
    params: { id: '' },
}));

// El runner de pruebas usa React 18 (sin use()); Next trae su propio React.
// La página solo usa use(params) para leer el id ya resuelto.
vi.mock('react', async () => {
    const actual = await vi.importActual<typeof import('react')>('react');
    return { ...actual, use: () => mocks.params };
});

vi.mock('next/navigation', () => ({
    useRouter: () => ({ push: mocks.push, back: mocks.back, replace: vi.fn() }),
    usePathname: () => '/app/gestion/ventas/pedidos/nuevo',
    useSearchParams: () => new URLSearchParams(),
}));

vi.mock('@/app/app/gestion/ventas/sale-customer-picker', () => ({
    isConsumerFinal: (s: { kind?: string } | null) => !!s && s.kind === 'consumer_final',
    SaleCustomerPicker: ({ onChange }: { onChange: (v: unknown) => void }) => (
        <button type="button" onClick={() => onChange({ id: ORDER_DETAIL_RESPONSE.customer, name: 'Cliente ficticio' })}>
            elegir cliente ficticio
        </button>
    ),
}));

const idleMutation = { mutate: vi.fn(), mutateAsync: vi.fn(), isPending: false };

vi.mock('@/features/gestion/hooks', () => ({
    useCommercialSettingsQuery: () => ({ data: undefined, isLoading: false }),
    useProducts: (search: string) => ({
        data: search.length >= 2
            ? [{ id: 'p-a', name: 'Producto A (ficticio)', sku: 'DEMO-A', price: '1500.00', stock_quantity: '10', sellable_quantity: '10' }]
            : [],
        isLoading: false,
        isError: false,
    }),
    useCreateOrder: () => ({ mutateAsync: mocks.createOrder, isPending: false }),
    useOrder: () => ({ data: mocks.order, isLoading: false, error: null }),
    useConfirmOrder: () => idleMutation,
    useCancelOrder: () => idleMutation,
    useMarkOrderPreparation: () => idleMutation,
    useMarkOrderReady: () => idleMutation,
    useDeliverOrder: () => idleMutation,
    useRegisterOrderPayment: () => idleMutation,
}));

import { NewOrderClient } from '../new-order-client';
import OrderDetailPage from '../[id]/page';

function renderDetail(order: Order) {
    mocks.order = order;
    mocks.params = { id: order.id };
    return render(
        <QueryClientProvider client={new QueryClient()}>
            <OrderDetailPage params={Promise.resolve({ id: order.id })} />
        </QueryClientProvider>,
    );
}

describe('pedido: crear → abrir detalle', () => {
    beforeEach(() => {
        mocks.push.mockReset();
        mocks.createOrder.mockReset();
        mocks.order = null;
    });

    it('navega al detalle con el id que devuelve la API, nunca a /undefined', async () => {
        mocks.createOrder.mockResolvedValue(orderFixture());
        render(<NewOrderClient />);

        fireEvent.click(screen.getByText('elegir cliente ficticio'));
        fireEvent.change(screen.getByLabelText('Buscar productos'), { target: { value: 'Producto' } });
        fireEvent.click(await screen.findByLabelText('Agregar Producto A (ficticio) al carrito'));
        await act(async () => {
            fireEvent.click(screen.getByRole('button', { name: 'Crear pedido' }));
        });

        await waitFor(() => expect(mocks.createOrder).toHaveBeenCalledTimes(1));
        expect(mocks.createOrder.mock.calls[0][0]).toMatchObject({
            customer: ORDER_DETAIL_RESPONSE.customer,
            items: [{ product_id: 'p-a', quantity: 1 }],
        });
        await waitFor(() => expect(mocks.push).toHaveBeenCalledWith(`/app/gestion/ventas/pedidos/${ORDER_DETAIL_RESPONSE.id}`));
        expect(mocks.push.mock.calls.flat().join(' ')).not.toContain('undefined');
    });

    it('el detalle abierto con esa respuesta muestra subtotal, total y pagado reales, sin impuestos ni NaN', async () => {
        const { container } = renderDetail(orderFixture());
        const summary = await screen.findByTestId('order-summary');

        expect(summary.textContent).toContain('Subtotal$3600.00');
        expect(summary.textContent).toContain('Total$3600.00');
        expect(summary.textContent).toContain('Pagado$0.00');
        expect(summary.textContent).not.toMatch(/impuesto/i);
        expect(container.textContent).not.toContain('NaN');
        expect(container.textContent).toContain('Pedido #O-000042');
        // Pie de la tabla de ítems: total del pedido.
        expect(container.querySelector('tfoot')?.textContent).toContain('$3600.00');
    });

    it('con descuentos y recargos de pedido, el total es el de la API', async () => {
        renderDetail(orderFixture({ discount_total: '200.00', surcharge_total: '50.00', total: '3450.00', pending_balance: '3450.00' }));
        const summary = await screen.findByTestId('order-summary');
        expect(summary.textContent).toContain('Descuentos-$200.00');
        expect(summary.textContent).toContain('Recargos$50.00');
        expect(summary.textContent).toContain('Total$3450.00');
    });

    it('si falta un importe se ve «—», no $0.00 ni $NaN', async () => {
        const { container } = renderDetail(orderFixture({ total: undefined }));
        const summary = await screen.findByTestId('order-summary');
        expect(summary.textContent).toContain('Total—');
        expect(container.textContent).not.toContain('NaN');
    });
});
