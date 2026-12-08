"use client";

import { useMemo, useState } from 'react';

import { useProducts } from '@/features/gestion/hooks';
import { formatStockQty, locationLabel } from '@/features/gestion/stock-locations/format';
import { useLocatedMovements, useStockLocations } from '@/features/gestion/stock-locations/hooks';

import { movementLabels } from '../components/movement-modal';

type MovementsClientProps = {
    initialLocationId?: string;
};

export function MovementsClient({ initialLocationId = '' }: MovementsClientProps) {
    const [productId, setProductId] = useState('');
    const [locationId, setLocationId] = useState(initialLocationId);

    const locationsQuery = useStockLocations();
    const productsQuery = useProducts('', true);
    const movementsQuery = useLocatedMovements({
        productId: productId || undefined,
        locationId: locationId || undefined,
    });

    // Todas las ubicaciones, también desactivadas: es consulta histórica.
    const locations = useMemo(
        () =>
            [...(locationsQuery.data ?? [])].sort(
                (a, b) =>
                    Number(b.is_primary) - Number(a.is_primary) ||
                    Number(b.is_active) - Number(a.is_active) ||
                    a.name.localeCompare(b.name, 'es'),
            ),
        [locationsQuery.data],
    );
    const showLocationFilter = locations.length > 1;
    const movements = movementsQuery.data ?? [];

    return (
        <section className="space-y-6">
            <header>
                <h2 className="text-2xl font-semibold text-slate-900">Movimientos</h2>
                <p className="text-sm text-slate-500">Entradas, salidas, ajustes, mermas, ventas y traslados, con ubicación y usuario.</p>
            </header>
            <div className="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
                <div className="mb-4 flex flex-col gap-3 md:flex-row">
                    <select
                        value={productId}
                        onChange={(event) => setProductId(event.target.value)}
                        aria-label="Filtrar por producto"
                        className="rounded-xl border border-slate-200 px-4 py-2 text-sm text-slate-600 focus:border-slate-900 focus:outline-none"
                    >
                        <option value="">Todos los productos</option>
                        {(productsQuery.data ?? []).map((product) => (
                            <option key={product.id} value={product.id}>
                                {product.name}
                            </option>
                        ))}
                    </select>
                    {showLocationFilter && (
                        <select
                            value={locationId}
                            onChange={(event) => setLocationId(event.target.value)}
                            aria-label="Filtrar por ubicación"
                            className="rounded-xl border border-slate-200 px-4 py-2 text-sm text-slate-600 focus:border-slate-900 focus:outline-none"
                        >
                            <option value="">Todas las ubicaciones</option>
                            {locations.map((location) => (
                                <option key={location.id} value={location.id}>
                                    {locationLabel(location)}
                                </option>
                            ))}
                        </select>
                    )}
                </div>
                <div className="overflow-x-auto">
                    <table className="min-w-full divide-y divide-slate-100 text-sm" data-testid="movements-table">
                        <thead>
                            <tr className="text-left text-xs uppercase tracking-wide text-slate-500">
                                <th className="px-3 py-2">Fecha</th>
                                <th className="px-3 py-2">Producto</th>
                                <th className="px-3 py-2">Tipo</th>
                                <th className="px-3 py-2 text-right">Cantidad</th>
                                <th className="px-3 py-2">Ubicación</th>
                                <th className="px-3 py-2">Usuario</th>
                                <th className="px-3 py-2">Nota</th>
                            </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100">
                            {movementsQuery.isLoading && (
                                <tr>
                                    <td colSpan={7} className="px-3 py-6 text-center text-slate-500">
                                        Cargando movimientos...
                                    </td>
                                </tr>
                            )}
                            {!movementsQuery.isLoading && movements.length === 0 && (
                                <tr>
                                    <td colSpan={7} className="px-3 py-6 text-center text-slate-500">
                                        No hay movimientos para este filtro.
                                    </td>
                                </tr>
                            )}
                            {movements.map((movement) => (
                                <tr key={movement.id}>
                                    <td className="px-3 py-3 text-slate-500">
                                        {new Date(movement.created_at).toLocaleString('es-AR', { dateStyle: 'medium', timeStyle: 'short' })}
                                    </td>
                                    <td className="px-3 py-3 font-medium text-slate-900">{movement.product.name}</td>
                                    <td className="px-3 py-3 text-slate-600">{movementLabels[movement.movement_type]}</td>
                                    <td className="px-3 py-3 text-right font-semibold text-slate-900">
                                        {movement.movement_type === 'ADJUST' ? '= ' : movement.movement_type === 'IN' ? '+' : '−'}
                                        {formatStockQty(movement.quantity)}
                                    </td>
                                    <td className="px-3 py-3 text-slate-600">{movement.location_name ?? 'Principal (anterior a ubicaciones)'}</td>
                                    <td className="px-3 py-3 text-slate-500">{movement.created_by_name ?? '—'}</td>
                                    <td className="px-3 py-3 text-slate-500">{movement.note || '—'}</td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </div>
                <p className="mt-3 text-xs text-slate-400">Se muestran los últimos 200 movimientos del filtro.</p>
            </div>
        </section>
    );
}
