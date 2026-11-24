/**
 * IMP-1 — un producto importado con precio pendiente se ve como tal y la
 * activación rechazada por el servidor muestra el motivo.
 */
import { act, fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import { ApiError } from '@/lib/api/client';

const state = vi.hoisted(() => ({
    products: [] as unknown[],
    update: vi.fn(),
}));

vi.mock('next/navigation', () => ({
    useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
    usePathname: () => '/app/gestion/productos',
    useSearchParams: () => new URLSearchParams(),
}));

vi.mock('@/features/gestion/hooks', () => ({
    useProducts: () => ({ data: state.products, isLoading: false, isFetching: false, isError: false }),
    useProductCategories: () => ({ data: [], isLoading: false }),
    useCreateProduct: () => ({ mutateAsync: vi.fn(), isPending: false }),
    useUpdateProduct: () => ({ mutateAsync: state.update, isPending: false }),
}));

import { ProductsClient } from '../products-client';

const base = {
    category: null, barcode: '', cost: '0.00', stock_min: '0.00', created_at: '', updated_at: '',
};

describe('Productos con precio pendiente (IMP-1)', () => {
    it('muestra «Precio pendiente» en lugar de $0 y el motivo si no se puede activar', async () => {
        state.products = [
            { ...base, id: 'p1', name: 'Sellador ficticio - multiuso - blanco', sku: 'SEL 25 T', price: '0.00', is_active: false, price_pending: true, cost_pending: true },
            { ...base, id: 'p2', name: 'Rodillo', sku: '0001', price: '1500.00', is_active: true, price_pending: false },
        ];
        const message = 'Cargá el precio de venta antes de activar el producto: está pendiente desde la importación.';
        state.update.mockRejectedValue(new ApiError('Bad Request', 400, { is_active: [message] }));

        render(<ProductsClient canManage canViewCost />);
        expect(screen.getAllByText('Precio pendiente')).toHaveLength(1);
        expect(screen.queryByText(/\$\s?0,00/)).toBeNull();

        await act(async () => {
            fireEvent.click(screen.getByText('Activar'));
        });
        expect(state.update).toHaveBeenCalledWith({ id: 'p1', payload: { is_active: true } });
        expect(screen.getByText(message)).toBeTruthy();
    });
});
