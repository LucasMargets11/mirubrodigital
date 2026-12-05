/**
 * Bloque RL — reactivar una ubicación vuelve a ofrecerla en los selectores.
 *
 * Hooks reales de react-query con la capa HTTP reemplazada: la reactivación
 * invalida `stockLocationsKey`, que es la misma consulta que leen entradas,
 * compras y traslados (filtrada con `activeLocations`).
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { describe, expect, it, vi } from 'vitest';

import type { StockLocation } from '@/features/gestion/stock-locations/types';

const server = vi.hoisted(() => ({
    depotActive: false,
    posts: [] as string[],
}));

vi.mock('@/lib/api/client', async (importOriginal) => {
    const original = await importOriginal<typeof import('@/lib/api/client')>();
    return {
        ...original,
        apiGet: vi.fn(async () => [
            { id: 'local', name: 'Local', is_primary: true, is_active: true, created_at: '', updated_at: '' },
            { id: 'depot', name: 'Depósito', is_primary: false, is_active: server.depotActive, created_at: '', updated_at: '' },
        ]),
        apiPost: vi.fn(async (url: string) => {
            server.posts.push(url);
            server.depotActive = true;
            return { id: 'depot', name: 'Depósito', is_primary: false, is_active: true, created_at: '', updated_at: '' };
        }),
    };
});

import { activeLocations } from '@/features/gestion/stock-locations/format';
import { useReactivateStockLocation, useStockLocations } from '@/features/gestion/stock-locations/hooks';

describe('Reactivación de ubicaciones', () => {
    it('tras reactivar, el selector de ubicaciones activas vuelve a incluir el depósito sin recargar', async () => {
        const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
        const wrapper = ({ children }: { children: ReactNode }) => (
            <QueryClientProvider client={client}>{children}</QueryClientProvider>
        );
        const { result } = renderHook(
            () => ({ locations: useStockLocations(), reactivate: useReactivateStockLocation() }),
            { wrapper },
        );
        await waitFor(() => expect(result.current.locations.data).toBeDefined());
        const names = () => activeLocations(result.current.locations.data as StockLocation[]).map((l) => l.name);
        expect(names()).toEqual(['Local']);

        await act(async () => {
            await result.current.reactivate.mutateAsync('depot');
        });
        expect(server.posts).toEqual(['/api/v1/inventory/locations/depot/reactivate/']);
        await waitFor(() => expect(names()).toEqual(['Local', 'Depósito']));
    });
});
