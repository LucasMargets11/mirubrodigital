/**
 * Bloque VAL — Valorización física por ubicación.
 * El hook de datos se reemplaza por respuestas fijas; los importes vienen del
 * servidor y la pantalla solo los formatea.
 */
import { fireEvent, render, screen, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import type { InventoryValuationFilters, InventoryValuationResponse } from '@/features/gestion/types';
import type { StockLocation } from '@/features/gestion/stock-locations/types';

const state = vi.hoisted(() => ({
    locations: [] as unknown[],
    respond: (() => undefined) as (filters: unknown) => unknown,
    calls: [] as unknown[],
}));

vi.mock('next/navigation', () => ({
    useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
    usePathname: () => '/app/gestion/stock/valorizacion',
}));

vi.mock('@/features/gestion/hooks', () => ({
    useInventoryValuation: (filters: InventoryValuationFilters) => {
        state.calls.push(filters);
        return { data: state.respond(filters), isLoading: false, isError: false, isFetching: false };
    },
}));

vi.mock('@/features/gestion/stock-locations/hooks', () => ({
    useStockLocations: () => ({ data: state.locations, isLoading: false, isError: false }),
}));

import { StockValuationClient } from '../valuation-client';

const LOCAL: StockLocation = {
    id: '11111111-1111-4111-8111-111111111111', name: 'Local', is_primary: true, is_active: true, created_at: '', updated_at: '',
};
const DEPOSITO: StockLocation = {
    id: '22222222-2222-4222-8222-222222222222', name: 'Depósito', is_primary: false, is_active: true, created_at: '', updated_at: '',
};
const LATA = '33333333-3333-4333-8333-333333333333';

function money(value: string) {
    return new Intl.NumberFormat('es-AR', {
        style: 'currency', currency: 'ARS', minimumFractionDigits: 2, maximumFractionDigits: 2,
    }).format(Number(value));
}

function response(
    scope: 'business' | StockLocation,
    qty: string,
    cost: string,
    sale: string,
    extra: Partial<InventoryValuationResponse> = {},
): InventoryValuationResponse {
    const byLocation = scope === 'business'
        ? [
            { location_id: LOCAL.id, location_name: 'Local', is_primary: true, total_cost_value: '300.00', total_sale_value: '450.00', total_potential_profit: '150.00' },
            { location_id: DEPOSITO.id, location_name: 'Depósito', is_primary: false, total_cost_value: '1000.00', total_sale_value: '1500.00', total_potential_profit: '500.00' },
        ]
        : [{ location_id: scope.id, location_name: scope.name, is_primary: scope.is_primary, total_cost_value: cost, total_sale_value: sale, total_potential_profit: null }];
    return {
        scope: {
            type: scope === 'business' ? 'business' : 'location',
            location_id: scope === 'business' ? null : scope.id,
            location_name: scope === 'business' ? null : scope.name,
            active_locations_count: 2,
        },
        totals: { total_cost_value: cost, total_sale_value: sale, total_potential_profit: '0.00', items_count: 1 },
        by_location: byLocation,
        anomalies: {
            negative_items_count: 0, negative_sale_value: '0.00', negative_cost_value: '0.00',
            missing_cost_items_count: 0, missing_price_items_count: 0, inactive_with_stock_count: 0,
        },
        pagination: { count: 1, limit: 25, offset: 0 },
        items: [{
            product_id: LATA, name: 'Lata 4 L', sku: 'LATA', is_active: true, qty, price: '150.00', sale_value: sale,
            stock_min: '0.00', status: 'ok', negative_stock: false, missing_price: false,
            cost: '100.00', cost_value: cost, potential_profit: '0.00', margin_pct: '0.3333', missing_cost: false,
        }],
        ...extra,
    };
}

function lastCall() {
    return state.calls[state.calls.length - 1] as InventoryValuationFilters;
}

describe('Valorización por ubicación', () => {
    beforeEach(() => {
        state.calls = [];
        state.locations = [DEPOSITO, LOCAL];
        state.respond = (filters) => {
            const f = filters as InventoryValuationFilters;
            if (f.locationId === LOCAL.id) return response(LOCAL, '3.00', '300.00', '450.00');
            if (f.locationId === DEPOSITO.id) return response(DEPOSITO, '10.00', '1000.00', '1500.00');
            return response('business', '13.00', '1300.00', '1950.00');
        };
    });

    it('arranca en «Todo el negocio» con desglose y totales del servidor', () => {
        render(<StockValuationClient canViewCost />);
        const selector = screen.getByLabelText('Alcance de la valorización') as HTMLSelectElement;
        expect(selector.value).toBe('');
        expect(within(selector).getAllByRole('option').map((o) => o.textContent)).toEqual(['Todo el negocio', 'Local', 'Depósito']);
        expect(lastCall().locationId).toBeUndefined();
        expect(lastCall()).toMatchObject({ active: 'all', hideZero: true, limit: 25, offset: 0 });

        const scope = screen.getByTestId('valuation-scope');
        expect(scope.textContent).toContain('Alcance: Todo el negocio.');
        expect(scope.textContent).toContain('Local + Depósito');
        expect(scope.textContent).toContain('todas las páginas');

        expect(screen.getByTestId('card-Valor a costo').textContent).toBe(money('1300.00'));
        expect(screen.getByTestId('card-Valor a precio de venta').textContent).toBe(money('1950.00'));
        const local = screen.getByTestId('breakdown-Local');
        expect(local.textContent).toContain(money('300.00'));
        expect(local.textContent).toContain(money('450.00'));
        expect(screen.getByTestId('breakdown-Depósito').textContent).toContain(money('1500.00'));
        expect(screen.getByTestId('breakdown-total').textContent).toContain(money('1950.00'));
        expect(screen.getByText('Stock físico')).toBeTruthy();
        expect(screen.getByText(/no es ganancia realizada/)).toBeTruthy();
    });

    it('con una ubicación muestra una vista simple de esa ubicación', () => {
        render(<StockValuationClient canViewCost />);
        fireEvent.change(screen.getByLabelText('Alcance de la valorización'), { target: { value: DEPOSITO.id } });
        expect(lastCall().locationId).toBe(DEPOSITO.id);
        expect(screen.getByTestId('valuation-scope').textContent).toContain('Alcance: Depósito.');
        expect(screen.queryByTestId('breakdown-total')).toBeNull();
        expect(screen.getByText('Stock en Depósito')).toBeTruthy();
        expect(screen.getByTestId('card-Valor a costo').textContent).toBe(money('1000.00'));
        expect(within(screen.getByTestId(`row-${LATA}`)).getByText('10')).toBeTruthy();
    });

    it('elegir una ubicación desde el desglose cambia el alcance', () => {
        render(<StockValuationClient canViewCost />);
        fireEvent.click(within(screen.getByTestId('breakdown-Local')).getByRole('button', { name: 'Local' }));
        expect(lastCall().locationId).toBe(LOCAL.id);
        expect(screen.getByTestId('card-Valor a precio de venta').textContent).toBe(money('450.00'));
    });

    it('negocio con una sola ubicación: sin selector ni desglose', () => {
        state.locations = [LOCAL];
        state.respond = () => response(LOCAL, '3.00', '300.00', '450.00', {
            scope: { type: 'business', location_id: null, location_name: null, active_locations_count: 1 },
        });
        render(<StockValuationClient canViewCost />);
        expect(screen.queryByLabelText('Alcance de la valorización')).toBeNull();
        expect(screen.queryByTestId('breakdown-total')).toBeNull();
        expect(screen.getByTestId('valuation-scope').textContent).toContain('Alcance: Todo el negocio.');
    });

    it('señala stock negativo, costo y precio faltantes', () => {
        state.respond = () => {
            const data = response('business', '-2.00', '-200.00', '-300.00');
            data.items[0] = { ...data.items[0], negative_stock: true, missing_cost: true, missing_price: true, is_active: false };
            data.anomalies = {
                negative_items_count: 1, negative_sale_value: '-300.00', negative_cost_value: '-200.00',
                missing_cost_items_count: 2, missing_price_items_count: 1, inactive_with_stock_count: 1,
            };
            return data;
        };
        render(<StockValuationClient canViewCost />);
        const banner = screen.getByRole('status');
        expect(banner.textContent).toContain('1 producto(s) con stock negativo');
        expect(banner.textContent).toContain(money('-300.00'));
        expect(banner.textContent).toContain('2 producto(s) con existencias y costo en cero');
        expect(banner.textContent).toContain('precio en cero');
        expect(banner.textContent).toContain('inactivo(s)');
        const row = screen.getByTestId(`row-${LATA}`);
        expect(within(row).getByText('Stock negativo')).toBeTruthy();
        expect(within(row).getByText('Sin costo')).toBeTruthy();
        expect(within(row).getByText('Sin precio')).toBeTruthy();
        expect(within(row).getByText('-2')).toBeTruthy();
    });

    it('sin permiso de costos no muestra columnas, tarjetas ni avisos de costo', () => {
        state.respond = () => {
            const data = response('business', '13.00', '1300.00', '1950.00');
            data.totals.total_cost_value = null;
            data.anomalies.missing_cost_items_count = null;
            return data;
        };
        render(<StockValuationClient canViewCost={false} />);
        expect(screen.queryByTestId('card-Valor a costo')).toBeNull();
        expect(screen.queryByText('Valor a costo')).toBeNull();
        expect(screen.queryByText('Sin costo')).toBeNull();
        expect(screen.getByText(/Tu rol no permite ver costos/)).toBeTruthy();
        const sort = screen.getByLabelText('Orden');
        expect(within(sort).queryByText('Mayor diferencia precio − costo')).toBeNull();
    });

    it('cambiar un filtro vuelve a la primera página', () => {
        state.respond = () => response('business', '13.00', '1300.00', '1950.00', {
            pagination: { count: 60, limit: 25, offset: 0 },
        });
        render(<StockValuationClient canViewCost />);
        fireEvent.click(screen.getByRole('button', { name: /siguiente/i }));
        expect(lastCall().offset).toBe(25);
        fireEvent.click(screen.getByLabelText('Ocultar productos en cero'));
        expect(lastCall()).toMatchObject({ offset: 0, hideZero: false });
    });
});
