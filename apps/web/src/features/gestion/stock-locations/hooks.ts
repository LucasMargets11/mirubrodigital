import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import {
    createLocatedMovement,
    createStockLocation,
    createStockTransfer,
    deactivateStockLocation,
    fetchLocatedMovements,
    fetchStockByLocation,
    fetchStockLocations,
    fetchStockTransfer,
    fetchStockTransfers,
    reactivateStockLocation,
    renameStockLocation,
} from './api';
import type { LocatedMovementPayload, StockByLocationParams, StockTransferPayload } from './types';

// Bajo las mismas raíces que `features/gestion/hooks.ts`: una venta, compra o
// movimiento que invalida ['gestion', 'stock'] también refresca el inventario.
export const stockByLocationKey = ['gestion', 'stock', 'by-location'];
export const stockLocationsKey = ['gestion', 'stock-locations'];
export const stockTransfersKey = ['gestion', 'stock-transfers'];
export const locatedMovementsKey = ['gestion', 'movements', 'located'];

function invalidateStock(queryClient: ReturnType<typeof useQueryClient>) {
    queryClient.invalidateQueries({ queryKey: ['gestion', 'stock'] });
    queryClient.invalidateQueries({ queryKey: ['gestion', 'movements'] });
    queryClient.invalidateQueries({ queryKey: ['gestion', 'inventory', 'valuation'] });
}

export function useStockByLocation(params: StockByLocationParams, options?: { enabled?: boolean }) {
    return useQuery({
        queryKey: [...stockByLocationKey, params],
        queryFn: () => fetchStockByLocation(params),
        placeholderData: keepPreviousData,
        enabled: options?.enabled ?? true,
    });
}

export function useStockLocations() {
    return useQuery({
        queryKey: stockLocationsKey,
        queryFn: () => fetchStockLocations(),
    });
}

export function useCreateStockLocation() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (name: string) => createStockLocation(name),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: stockLocationsKey });
            invalidateStock(queryClient);
        },
    });
}

export function useRenameStockLocation() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: ({ id, name }: { id: string; name: string }) => renameStockLocation(id, name),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: stockLocationsKey });
            queryClient.invalidateQueries({ queryKey: stockTransfersKey });
            invalidateStock(queryClient);
        },
    });
}

export function useDeactivateStockLocation() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (id: string) => deactivateStockLocation(id),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: stockLocationsKey });
            invalidateStock(queryClient);
        },
    });
}

// Bloque RL: misma invalidación que la desactivación. Todos los selectores
// (entradas, compras, traslados, filtros) leen `stockLocationsKey`, así que la
// ubicación reactivada vuelve a ofrecerse sin recargar.
export function useReactivateStockLocation() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (id: string) => reactivateStockLocation(id),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: stockLocationsKey });
            invalidateStock(queryClient);
        },
    });
}

export function useStockTransfers(locationId?: string) {
    return useQuery({
        queryKey: [...stockTransfersKey, { locationId }],
        queryFn: () => fetchStockTransfers({ locationId, limit: 100 }),
    });
}

export function useStockTransfer(id?: string) {
    return useQuery({
        queryKey: [...stockTransfersKey, 'detail', id],
        queryFn: () => fetchStockTransfer(id as string),
        enabled: Boolean(id),
    });
}

export function useCreateStockTransfer() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (payload: StockTransferPayload) => createStockTransfer(payload),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: stockTransfersKey });
            invalidateStock(queryClient);
        },
    });
}

export function useLocatedMovements(params: { productId?: string; locationId?: string }) {
    return useQuery({
        queryKey: [...locatedMovementsKey, params],
        queryFn: () => fetchLocatedMovements({ ...params, limit: 200 }),
    });
}

export function useCreateLocatedMovement() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (payload: LocatedMovementPayload) => createLocatedMovement(payload),
        onSuccess: () => invalidateStock(queryClient),
    });
}
