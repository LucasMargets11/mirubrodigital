/**
 * Bloque F — Caja: ubicación de venta y stock en otras ubicaciones.
 */
import { fireEvent, render, screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import type { PosProduct } from '@/types/pos-cash';
import { CategoryProductBrowser } from '../components/CategoryProductBrowser';
import { OfflineProductCatalogPanel } from '../offline/OfflineProductCatalogPanel';
import { offlineProductToPosProduct, type PosOfflineCatalog } from '../offline/offline-catalog';
import type { OfflineProduct } from '../offline/types';
import { posCanAddProduct, posHasSellableStock, posLocationStockState } from '../stock-availability';

function product(overrides: Partial<PosProduct> = {}): PosProduct {
    return {
        id: 'prod-lata',
        name: 'Lata 4 L',
        sku: 'LATA4',
        price: '1000.00',
        stock_quantity: '4.00',
        reserved_quantity: '1.00',
        available_quantity: '3.00',
        sellable_quantity: '3.00',
        stock_min: '0.00',
        category_id: null,
        is_active: true,
        ...overrides,
    };
}

const MULTI = {
    sale_location_name: 'Local',
    others: [
        { location_id: 'dep-1', location_name: 'Depósito', physical_quantity: '8.00' },
        { location_id: 'dep-2', location_name: 'Depósito 2', physical_quantity: '0.00' },
    ],
};

describe('Caja con varias ubicaciones', () => {
    it('nombra la ubicación de venta y muestra las demás como físico, sin tocar el carrito', () => {
        const onAdd = vi.fn();
        render(<CategoryProductBrowser products={[product({ location_stock: MULTI })]} onAdd={onAdd} allowSellWithoutStock={false} />);
        expect(screen.getByTestId('sale-location-label').textContent).toBe('Disponible en Local: 3');
        expect(screen.queryByText(/Depósito: 8/)).toBeNull();

        fireEvent.click(screen.getByText('Ver otras ubicaciones'));
        const list = screen.getByRole('list', { name: 'Stock de Lata 4 L en otras ubicaciones' });
        expect(within(list).getByText('Depósito: 8 físicas')).toBeTruthy();
        // Cero confirmado, no «sin datos».
        expect(within(list).getByText('Depósito 2: 0 físicas')).toBeTruthy();
        expect(within(list).getByText(/sin descontar reservas/)).toBeTruthy();
        expect(onAdd).not.toHaveBeenCalled();

        fireEvent.click(screen.getByLabelText('Agregar Lata 4 L al carrito'));
        expect(onAdd).toHaveBeenCalledTimes(1);
    });

    it('lo de otras ubicaciones no habilita la venta: sin vendibles en Local sigue sin agregarse', () => {
        const onAdd = vi.fn();
        const sinVendibles = product({ stock_quantity: '4.00', reserved_quantity: '4.00', sellable_quantity: '0.00', location_stock: MULTI });
        expect(posHasSellableStock(sinVendibles)).toBe(false);
        expect(posCanAddProduct(sinVendibles, false)).toBe(false);
        render(<CategoryProductBrowser products={[sinVendibles]} onAdd={onAdd} allowSellWithoutStock={false} />);
        expect((screen.getByLabelText('Agregar Lata 4 L al carrito') as HTMLButtonElement).disabled).toBe(true);
        // La consulta sigue disponible para avisarle al cliente.
        fireEvent.click(screen.getByText('Ver otras ubicaciones'));
        expect(screen.getByText('Depósito: 8 físicas')).toBeTruthy();
        expect(onAdd).not.toHaveBeenCalled();
    });

    it('una sola ubicación conserva la vista compacta', () => {
        render(<CategoryProductBrowser products={[product({ location_stock: null })]} onAdd={vi.fn()} allowSellWithoutStock={false} />);
        expect(screen.queryByTestId('sale-location-label')).toBeNull();
        expect(screen.queryByText('Ver otras ubicaciones')).toBeNull();
    });
});

describe('Snapshot offline', () => {
    const base: OfflineProduct = {
        id: 'prod-lata', name: 'Lata 4 L', sku: 'LATA4', barcode: '', category_id: null,
        price: '1000.00', stock_min: '0.00', current_stock: '4.00', available_stock: '3.00', is_active: true,
    };

    it('distingue snapshot anterior (sin dato), una ubicación y varias', () => {
        const old = offlineProductToPosProduct(base);
        expect('location_stock' in old).toBe(false);
        expect(posLocationStockState(old)).toBe('unknown');
        expect(posLocationStockState(offlineProductToPosProduct({ ...base, location_stock: null }))).toBe('single');
        const multi = offlineProductToPosProduct({ ...base, location_stock: MULTI });
        expect(posLocationStockState(multi)).toBe('multi');
        expect(multi.sellable_quantity).toBe('3.00');
    });

    function catalog(products: PosProduct[]): PosOfflineCatalog {
        return {
            isOffline: true,
            status: 'offline-ready',
            snapshot: null,
            savedAt: null,
            products,
            categories: [],
            paymentMethods: [],
            canBuildCart: true,
        };
    }

    it('con un snapshot anterior avisa «sin información» y no inventa ceros', () => {
        render(
            <OfflineProductCatalogPanel catalog={catalog([offlineProductToPosProduct(base)])} onAdd={vi.fn()}
                searchQuery="" selectedCategoryId={null} onCategorySelect={vi.fn()} allowSellWithoutStock={false} />,
        );
        expect(screen.getByTestId('offline-no-location-info').textContent).toContain('sin información de depósitos');
        expect(screen.queryByText('Ver otras ubicaciones')).toBeNull();
    });

    it('con un snapshot nuevo muestra el desglose y no el aviso', () => {
        render(
            <OfflineProductCatalogPanel catalog={catalog([offlineProductToPosProduct({ ...base, location_stock: MULTI })])}
                onAdd={vi.fn()} searchQuery="" selectedCategoryId={null} onCategorySelect={vi.fn()} allowSellWithoutStock={false} />,
        );
        expect(screen.queryByTestId('offline-no-location-info')).toBeNull();
        expect(screen.getByTestId('sale-location-label').textContent).toBe('Disponible en Local: 3');
    });
});
