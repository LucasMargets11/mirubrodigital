/**
 * Bloque E — Stock por ubicación: Inventario, movimientos, ubicaciones y traslados.
 * Componentes con los hooks de datos reemplazados por respuestas fijas.
 */
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiError } from '@/lib/api/client';
import type {
    StockByLocationParams,
    StockByLocationResponse,
    StockLocation,
} from '@/features/gestion/stock-locations/types';

const state = vi.hoisted(() => ({
    locations: [] as unknown[],
    byLocation: (() => ({})) as (params: unknown) => unknown,
    byLocationCalls: [] as unknown[],
    refetch: vi.fn(),
    createMovement: vi.fn(),
    createTransfer: vi.fn(),
    createLocation: vi.fn(),
    reactivateLocation: vi.fn(),
    products: [] as unknown[],
}));

vi.mock('next/navigation', () => ({
    useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
    usePathname: () => '/app/gestion/stock',
}));

vi.mock('@/features/gestion/hooks', () => ({
    useProducts: () => ({ data: state.products, isFetching: false, isError: false }),
    useProductCategories: () => ({ data: [] }),
}));

vi.mock('@/features/gestion/stock-locations/hooks', () => ({
    useStockLocations: () => ({ data: state.locations, isLoading: false, isError: false }),
    useStockByLocation: (params: StockByLocationParams, options?: { enabled?: boolean }) => {
        state.byLocationCalls.push(params);
        const enabled = options?.enabled ?? true;
        return {
            data: enabled ? state.byLocation(params) : undefined,
            isLoading: false,
            isError: false,
            isFetching: false,
            refetch: state.refetch,
        };
    },
    useCreateLocatedMovement: () => ({ mutateAsync: state.createMovement, isPending: false }),
    useCreateStockTransfer: () => ({ mutateAsync: state.createTransfer, isPending: false }),
    useCreateStockLocation: () => ({ mutateAsync: state.createLocation, isPending: false }),
    useRenameStockLocation: () => ({ mutateAsync: vi.fn(), isPending: false }),
    useDeactivateStockLocation: () => ({ mutateAsync: vi.fn(), isPending: false }),
    useReactivateStockLocation: () => ({ mutateAsync: state.reactivateLocation, isPending: false }),
}));

import { StockClient } from '../stock-client';
import { MovementModal, allowedMovementTypes } from '../components/movement-modal';
import { LocationsClient } from '../ubicaciones/locations-client';
import { TransferForm, transferSignature } from '../traslados/transfer-form';

const LOCAL: StockLocation = {
    id: '11111111-1111-4111-8111-111111111111', name: 'Local', is_primary: true, is_active: true, created_at: '', updated_at: '',
};
const DEPOSITO: StockLocation = {
    id: '22222222-2222-4222-8222-222222222222', name: 'Depósito', is_primary: false, is_active: true, created_at: '', updated_at: '',
};
const LATA_ID = '33333333-3333-4333-8333-333333333333';
const product = { id: LATA_ID, name: 'Lata 4 L', sku: 'LATA', barcode: null, stock_min: '0.00', is_active: true, category: null };

function entry(location: StockLocation | { id: null; name: string; is_primary: boolean }, physical: string, reserved = '0.00') {
    const available = (Number(physical) - Number(reserved)).toFixed(2);
    return {
        location_id: location.id,
        location_name: location.name,
        is_primary: location.is_primary,
        physical_quantity: physical,
        reserved_quantity: reserved,
        available_quantity: available,
        sellable_quantity: Number(available) > 0 ? available : '0.00',
    };
}

function response(columns: Array<StockLocation | { id: null; name: string; is_primary: boolean }>, entries: ReturnType<typeof entry>[], total: string, locationId: string | null = null): StockByLocationResponse {
    return {
        count: 1,
        next: null,
        previous: null,
        location_id: locationId,
        locations: columns.map((c) => ({ id: c.id, name: c.name, is_primary: c.is_primary })),
        results: [{ product, business_physical_quantity: total, primary_status: 'ok', locations: entries }],
    };
}

beforeEach(() => {
    state.locations = [];
    state.byLocationCalls = [];
    state.products = [product];
    state.refetch.mockReset();
    state.createMovement.mockReset();
    state.createTransfer.mockReset();
    state.createLocation.mockReset();
});

describe('Inventario por ubicación', () => {
    it('con una sola ubicación mantiene la tabla simple, con decimales y faltante de reserva', () => {
        state.locations = [LOCAL];
        state.byLocation = () => response([LOCAL], [entry(LOCAL, '2.50', '3.00')], '2.50');
        render(<StockClient canManage canReceive />);
        expect(screen.queryByLabelText('Filtrar por ubicación')).toBeNull();
        const row = screen.getByTestId('row-Lata 4 L');
        expect(within(row).getByText('2,5')).toBeTruthy();
        expect(within(row).getByText('Faltante de reserva')).toBeTruthy();
        expect(within(row).getByText('-0,5')).toBeTruthy();
    });

    it('con Depósito elegido se lee «10 en Depósito» y «13 en total»', () => {
        state.locations = [LOCAL, DEPOSITO];
        state.byLocation = (params) => {
            const { locationId } = params as StockByLocationParams;
            return locationId === DEPOSITO.id
                ? response([DEPOSITO], [entry(DEPOSITO, '10.00')], '13.00', DEPOSITO.id)
                : response([LOCAL, DEPOSITO], [entry(LOCAL, '3.00'), entry(DEPOSITO, '10.00')], '13.00');
        };
        render(<StockClient canManage canReceive />);
        // «Todas»: una columna por ubicación y el total del negocio.
        expect(screen.getByTestId('cell-Local').textContent).toContain('3');
        expect(screen.getByTestId('cell-Depósito').textContent).toContain('10');
        expect(screen.getByTestId('business-total').textContent).toBe('13en total');

        fireEvent.change(screen.getByLabelText('Filtrar por ubicación'), { target: { value: DEPOSITO.id } });
        expect(screen.getByTestId('filtered-physical').textContent).toBe('10en Depósito');
        expect(screen.getByTestId('business-total').textContent).toBe('13en total');
        expect(state.byLocationCalls.some((p) => (p as StockByLocationParams).locationId === DEPOSITO.id)).toBe(true);
    });

    it('solo lectura no ofrece registrar movimientos', () => {
        state.locations = [LOCAL];
        state.byLocation = () => response([LOCAL], [entry(LOCAL, '3.00')], '3.00');
        render(<StockClient canManage={false} canReceive={false} />);
        expect(screen.queryByText('Registrar movimiento')).toBeNull();
        expect(screen.queryByText('Registrar entrada')).toBeNull();
        expect(screen.getByText(/no registrar movimientos/)).toBeTruthy();
    });
});

describe('Movimiento con ubicación', () => {
    it('Usuario de depósito (solo receive_stock) registra una entrada en Depósito y ve el destino antes de guardar', async () => {
        expect(allowedMovementTypes(true, false)).toEqual(['IN']);
        state.createMovement.mockResolvedValue({});
        const onSaved = vi.fn();
        render(
            <MovementModal open onClose={vi.fn()} canReceive canManage={false} locations={[LOCAL, DEPOSITO]}
                initialProductId={LATA_ID} onSaved={onSaved} />,
        );
        const typeSelect = screen.getByDisplayValue('Entrada') as HTMLSelectElement;
        expect(Array.from(typeSelect.options).map((o) => o.value)).toEqual(['IN']);
        fireEvent.change(screen.getByDisplayValue('Local (principal)'), { target: { value: DEPOSITO.id } });
        fireEvent.change(screen.getByRole('spinbutton'), { target: { value: '10' } });
        expect(screen.getByTestId('movement-summary').textContent).toContain('Entrada de 10 en Depósito.');
        await act(async () => {
            fireEvent.click(screen.getByText('Registrar'));
        });
        expect(state.createMovement).toHaveBeenCalledWith({
            product_id: LATA_ID, movement_type: 'IN', quantity: '10', note: undefined, location_id: DEPOSITO.id,
        });
        expect(onSaved).toHaveBeenCalledWith(expect.stringContaining('Depósito'));
    });

    it('ajuste a 0 se envía como conteo absoluto; sin ubicaciones no se manda la columna virtual', async () => {
        state.createMovement.mockResolvedValue({});
        render(
            <MovementModal open onClose={vi.fn()} canReceive canManage locations={[]} initialProductId={LATA_ID} onSaved={vi.fn()} />,
        );
        expect(screen.queryByText('Ubicación *')).toBeNull();
        fireEvent.change(screen.getByDisplayValue('Entrada'), { target: { value: 'ADJUST' } });
        fireEvent.change(screen.getByRole('spinbutton'), { target: { value: '0' } });
        expect(screen.getByTestId('movement-summary').textContent).toContain('El físico en Local principal queda en 0.');
        await act(async () => {
            fireEvent.click(screen.getByText('Registrar'));
        });
        const payload = state.createMovement.mock.calls[0][0];
        expect(payload).toMatchObject({ movement_type: 'ADJUST', quantity: '0' });
        expect(payload.location_id).toBeUndefined();
    });

    it('muestra el rechazo del servidor tal cual', async () => {
        state.createMovement.mockRejectedValue(
            new ApiError('x', 400, { location_id: ['La ubicación «Depósito» está desactivada.'] }),
        );
        render(
            <MovementModal open onClose={vi.fn()} canReceive canManage locations={[LOCAL, DEPOSITO]} initialProductId={LATA_ID} onSaved={vi.fn()} />,
        );
        fireEvent.change(screen.getByRole('spinbutton'), { target: { value: '1' } });
        await act(async () => {
            fireEvent.click(screen.getByText('Registrar'));
        });
        expect(screen.getByRole('alert').textContent).toBe('La ubicación «Depósito» está desactivada.');
    });
});

describe('Ubicaciones', () => {
    it('sin manage_stock_locations no hay acciones; negocio sin principal muestra la virtual', () => {
        state.locations = [];
        render(<LocationsClient canManageLocations={false} />);
        expect(screen.queryByText('Nueva ubicación')).toBeNull();
        expect(screen.getByText('Local principal')).toBeTruthy();
        expect(screen.getByText(/Se crea con el primer uso/)).toBeTruthy();
    });

    it('el responsable crea el primer depósito', async () => {
        state.locations = [LOCAL];
        state.createLocation.mockResolvedValue({ ...DEPOSITO });
        render(<LocationsClient canManageLocations />);
        expect(screen.queryByText('Desactivar')).toBeNull(); // la principal no se desactiva
        fireEvent.click(screen.getByText('Nueva ubicación'));
        fireEvent.change(screen.getByPlaceholderText('Depósito'), { target: { value: 'Depósito' } });
        await act(async () => {
            fireEvent.click(screen.getByText('Guardar'));
        });
        expect(state.createLocation).toHaveBeenCalledWith('Depósito');
        expect(screen.getByRole('status').textContent).toContain('Se creó «Depósito»');
    });

    it('bloque RL: «Reactivar» solo en inactivas y con permiso; conserva el historial', async () => {
        const inactive = { ...DEPOSITO, is_active: false };
        state.locations = [LOCAL, inactive];
        const { unmount } = render(<LocationsClient canManageLocations={false} />);
        expect(screen.queryByText('Reactivar')).toBeNull();
        expect(screen.getByText('Desactivada')).toBeTruthy();
        // Sin permiso igual se consulta el historial de la inactiva.
        const links = screen.getAllByText('Historial') as HTMLAnchorElement[];
        expect(links.map((a) => a.getAttribute('href'))).toContain(`/app/gestion/stock/movimientos?location=${DEPOSITO.id}`);
        unmount();

        state.reactivateLocation.mockResolvedValue({ ...DEPOSITO, is_active: true });
        render(<LocationsClient canManageLocations />);
        // Una sola: la activa principal no la ofrece; la inactiva no ofrece «Desactivar».
        expect(screen.getAllByText('Reactivar')).toHaveLength(1);
        expect(screen.queryByText('Desactivar')).toBeNull();
        fireEvent.click(screen.getByText('Reactivar'));
        const dialog = screen.getByRole('dialog');
        expect(dialog.textContent).toContain('No se mueve stock');
        await act(async () => {
            fireEvent.click(within(dialog).getByRole('button', { name: 'Reactivar' }));
        });
        expect(state.reactivateLocation).toHaveBeenCalledWith(DEPOSITO.id);
        expect(screen.getByRole('status').textContent).toContain('«Depósito» volvió a estar activa');
    });
});

describe('Traslado', () => {
    it('misma operación → misma clave; contenido corregido → clave nueva', () => {
        const a = transferSignature('o', 'd', [{ productId: 'p', productName: 'P', quantity: '2' }]);
        expect(a).toBe(transferSignature('o', 'd', [{ productId: 'p', productName: 'P', quantity: '2.00' }]));
        expect(a).not.toBe(transferSignature('o', 'd', [{ productId: 'p', productName: 'P', quantity: '1' }]));
    });

    it('rechazo por venta concurrente: muestra el mensaje, relee el disponible y conserva los renglones', async () => {
        let available = '10.00';
        state.byLocation = (params) => {
            const p = params as StockByLocationParams;
            if (!p.productIds && !p.search) return undefined;
            return response(
                [DEPOSITO, LOCAL],
                [entry(DEPOSITO, available), entry(LOCAL, '3.00')],
                (Number(available) + 3).toFixed(2),
            );
        };
        state.createTransfer
            .mockRejectedValueOnce(new ApiError('x', 400, { detail: 'Stock insuficiente en el origen para Lata 4 L: disponible 1.00, solicitado 2.00.' }))
            .mockResolvedValueOnce({ id: 't1' });
        const onDone = vi.fn();
        render(<TransferForm locations={[LOCAL, DEPOSITO]} onCancel={vi.fn()} onDone={onDone} />);

        fireEvent.change(screen.getByLabelText('Buscar producto para agregar'), { target: { value: 'Lata' } });
        await waitFor(() => expect(screen.getByText('Agregar')).toBeTruthy());
        fireEvent.click(screen.getByText('Agregar'));
        fireEvent.change(screen.getByLabelText('Cantidad de Lata 4 L'), { target: { value: '2' } });
        expect(screen.getByTestId('transfer-lines').textContent).toContain('Disponible en Depósito: 10');
        fireEvent.click(screen.getByText('Revisar traslado'));
        expect(screen.getByTestId('transfer-review').textContent).toContain('Depósito: 10 → 8');
        expect(screen.getByTestId('transfer-review').textContent).toContain('Local: 3 → 5');

        available = '1.00'; // Caja vendió mientras tanto
        await act(async () => {
            fireEvent.click(screen.getByText('Confirmar traslado'));
        });
        const firstKey = state.createTransfer.mock.calls[0][0].idempotency_key;
        expect(screen.getByRole('alert').textContent).toContain('Stock insuficiente en el origen');
        expect(state.refetch).toHaveBeenCalled();
        expect((screen.getByLabelText('Cantidad de Lata 4 L') as HTMLInputElement).value).toBe('2');
        expect(screen.getByText('Supera lo disponible en Depósito: 1.')).toBeTruthy();

        fireEvent.change(screen.getByLabelText('Cantidad de Lata 4 L'), { target: { value: '1' } });
        fireEvent.click(screen.getByText('Revisar traslado'));
        await act(async () => {
            fireEvent.click(screen.getByText('Confirmar traslado'));
        });
        const second = state.createTransfer.mock.calls[1][0];
        expect(second.idempotency_key).not.toBe(firstKey);
        expect(second).toMatchObject({
            origin_location_id: DEPOSITO.id,
            destination_location_id: LOCAL.id,
            lines: [{ product_id: LATA_ID, quantity: '1' }],
        });
        expect(onDone).toHaveBeenCalledWith({ id: 't1' });
    });

    it('un corte de red reintenta con la misma clave', async () => {
        state.byLocation = (params) =>
            (params as StockByLocationParams).productIds || (params as StockByLocationParams).search
                ? response([DEPOSITO, LOCAL], [entry(DEPOSITO, '10.00'), entry(LOCAL, '3.00')], '13.00')
                : undefined;
        state.createTransfer.mockRejectedValueOnce(new TypeError('Failed to fetch')).mockResolvedValueOnce({ id: 't2' });
        render(<TransferForm locations={[LOCAL, DEPOSITO]} onCancel={vi.fn()} onDone={vi.fn()} />);
        fireEvent.change(screen.getByLabelText('Buscar producto para agregar'), { target: { value: 'Lata' } });
        await waitFor(() => expect(screen.getByText('Agregar')).toBeTruthy());
        fireEvent.click(screen.getByText('Agregar'));
        fireEvent.change(screen.getByLabelText('Cantidad de Lata 4 L'), { target: { value: '2' } });
        fireEvent.click(screen.getByText('Revisar traslado'));
        await act(async () => {
            fireEvent.click(screen.getByText('Confirmar traslado'));
        });
        expect(screen.getByRole('alert').textContent).toContain('misma operación');
        await act(async () => {
            fireEvent.click(screen.getByText('Confirmar traslado'));
        });
        expect(state.createTransfer.mock.calls[1][0].idempotency_key).toBe(state.createTransfer.mock.calls[0][0].idempotency_key);
    });
});
