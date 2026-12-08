"use client";

import { useDeferredValue, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { ShoppingCart } from 'lucide-react';

import { StockStatusSelect } from '@/components/app/stock-status-select';
import { SortableHeader } from '@/components/ui/sortable-header';
import { useProductCategories } from '@/features/gestion/hooks';
import { activeLocations, formatStockQty } from '@/features/gestion/stock-locations/format';
import { useStockByLocation, useStockLocations } from '@/features/gestion/stock-locations/hooks';
import type {
    PrimaryStockStatus,
    StockByLocationEntry,
    StockByLocationRow,
} from '@/features/gestion/stock-locations/types';
import { ReportsPagination } from '@/modules/reports/components/pagination';

import { MovementModal } from './components/movement-modal';

const PAGE_SIZE = 25;

type StockClientProps = {
    /** `manage_stock`: salidas, ajustes y mermas. */
    canManage: boolean;
    /** `receive_stock`: entradas. */
    canReceive?: boolean;
    canManagePurchases?: boolean;
    initialStatus?: string;
    initialAction?: 'movement';
    initialProductId?: string;
};

const statusBadges: Record<PrimaryStockStatus, { className: string; label: string }> = {
    ok: { className: 'bg-emerald-100 text-emerald-700', label: 'En orden' },
    low: { className: 'bg-amber-100 text-amber-700', label: 'Stock bajo' },
    out: { className: 'bg-rose-100 text-rose-700', label: 'Sin stock' },
};

/**
 * Disponible = físico − reservado (bloque A). Stock conserva la diferencia
 * real: si el físico quedó por debajo de lo reservado se muestra en negativo
 * y se explica el faltante (Caja, en cambio, muestra 0 vendibles).
 */
function AvailableText({ entry }: { entry: StockByLocationEntry }) {
    const available = Number(entry.available_quantity);
    if (available < 0) {
        return (
            <span
                className="font-semibold text-rose-600"
                title={`Faltan ${formatStockQty(Math.abs(available))} para cubrir las reservas de pedidos`}
            >
                {formatStockQty(available)}
                <span className="block text-xs font-normal">Faltante de reserva</span>
            </span>
        );
    }
    return <span className="font-semibold text-slate-900">{formatStockQty(available)}</span>;
}

/** Celda de una ubicación en la vista «Todas»: físico y, debajo, reservado y disponible. */
function LocationBreakdownCell({ entry }: { entry: StockByLocationEntry }) {
    const reserved = Number(entry.reserved_quantity);
    const available = Number(entry.available_quantity);
    return (
        <td className="px-3 py-3 text-center" data-testid={`cell-${entry.location_name}`}>
            <span className="block text-base font-semibold text-slate-900">{formatStockQty(entry.physical_quantity)}</span>
            <span className="block text-xs text-slate-500">físico</span>
            {(reserved !== 0 || available < 0) && (
                <span className={`block text-xs ${available < 0 ? 'text-rose-600' : 'text-slate-500'}`}>
                    {formatStockQty(reserved)} reservado · {formatStockQty(available)} disponible
                    {available < 0 ? ' (faltante de reserva)' : ''}
                </span>
            )}
        </td>
    );
}

export function StockClient({
    canManage,
    canReceive = canManage,
    canManagePurchases = false,
    initialStatus = '',
    initialAction,
    initialProductId,
}: StockClientProps) {
    const [search, setSearch] = useState('');
    const deferredSearch = useDeferredValue(search.trim());
    const [statusFilter, setStatusFilter] = useState(initialStatus ?? '');
    const [categoryFilter, setCategoryFilter] = useState<string | null | undefined>(undefined);
    const [locationFilter, setLocationFilter] = useState('');
    const [ordering, setOrdering] = useState<'name' | '-name'>('name');
    const [offset, setOffset] = useState(0);
    const [modal, setModal] = useState<{ productId?: string; locationId?: string } | null>(null);
    const [feedback, setFeedback] = useState('');

    const locationsQuery = useStockLocations();
    const locations = useMemo(() => activeLocations(locationsQuery.data), [locationsQuery.data]);
    const multiLocation = locations.length > 1;
    // Un filtro de una ubicación que dejó de estar activa vuelve a «Todas».
    const effectiveLocation = multiLocation && locations.some((l) => l.id === locationFilter) ? locationFilter : '';

    useEffect(() => {
        setOffset(0);
    }, [deferredSearch, statusFilter, categoryFilter, effectiveLocation, ordering]);

    const stockQuery = useStockByLocation({
        search: deferredSearch || undefined,
        category: categoryFilter,
        status: statusFilter || undefined,
        locationId: effectiveLocation || undefined,
        limit: PAGE_SIZE,
        offset,
        ordering,
    });
    const categoriesQuery = useProductCategories('');
    const categories = categoriesQuery.data ?? [];
    const data = stockQuery.data;
    const rows: StockByLocationRow[] = data?.results ?? [];
    const columns = data?.locations ?? [];
    const filteredName = effectiveLocation ? columns[0]?.name : undefined;
    const primaryName = locations.find((l) => l.is_primary)?.name ?? columns.find((c) => c.is_primary)?.name ?? 'Local principal';
    const canRegister = canReceive || canManage;

    useEffect(() => {
        if (initialAction === 'movement' && canRegister) {
            setModal({ productId: initialProductId });
        }
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, []);

    const colSpan = multiLocation ? (effectiveLocation ? 7 : columns.length + 4) : 7;

    return (
        <section className="space-y-6">
            <header className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
                <div>
                    <h2 className="text-2xl font-semibold text-slate-900">Inventario</h2>
                    <p className="text-sm text-slate-500">
                        {multiLocation
                            ? 'Cantidades por ubicación y total físico del negocio.'
                            : 'Disponibilidad por producto y alertas preventivas.'}
                    </p>
                </div>
                {canRegister ? (
                    <div className="flex flex-wrap items-center gap-2">
                        {canManagePurchases && (
                            <Link
                                href="/app/gestion/stock/reponer"
                                className="inline-flex items-center gap-2 rounded-full bg-orange-500 px-5 py-2 text-sm font-semibold text-white hover:bg-orange-600"
                            >
                                <ShoppingCart className="h-4 w-4" />
                                Reponer stock
                            </Link>
                        )}
                        <button
                            type="button"
                            onClick={() => setModal({ locationId: effectiveLocation || undefined })}
                            className="rounded-full bg-slate-900 px-5 py-2 text-sm font-semibold text-white hover:bg-slate-800"
                        >
                            {canManage ? 'Registrar movimiento' : 'Registrar entrada'}
                        </button>
                    </div>
                ) : null}
            </header>
            {!canRegister && (
                <p className="rounded-2xl border border-slate-200 bg-white px-4 py-3 text-sm text-slate-600">
                    Tu rol puede monitorear el inventario pero no registrar movimientos.
                </p>
            )}
            {feedback && (
                <p role="status" className="rounded-2xl border border-emerald-200 bg-emerald-50 px-4 py-2 text-sm text-emerald-700">
                    {feedback}
                </p>
            )}
            <div className="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
                <div className="mb-4 flex flex-col gap-3 md:flex-row md:items-center">
                    <input
                        type="search"
                        value={search}
                        onChange={(event) => setSearch(event.target.value)}
                        placeholder="Buscar producto"
                        className="flex-1 rounded-xl border border-slate-200 px-4 py-2 text-sm focus:border-slate-900 focus:outline-none"
                    />
                    <div className="flex flex-wrap gap-2">
                        {multiLocation && (
                            <select
                                value={effectiveLocation}
                                onChange={(event) => setLocationFilter(event.target.value)}
                                className="rounded-xl border border-slate-200 px-4 py-2 text-sm focus:border-slate-900 focus:outline-none"
                                aria-label="Filtrar por ubicación"
                            >
                                <option value="">Todas las ubicaciones</option>
                                {locations.map((location) => (
                                    <option key={location.id} value={location.id}>
                                        {location.name}
                                    </option>
                                ))}
                            </select>
                        )}
                        <select
                            value={categoryFilter === null ? 'null' : categoryFilter ?? ''}
                            onChange={(e) => {
                                const val = e.target.value;
                                setCategoryFilter(val === '' ? undefined : val === 'null' ? null : val);
                            }}
                            className="rounded-xl border border-slate-200 px-4 py-2 text-sm focus:border-slate-900 focus:outline-none"
                            aria-label="Filtrar por categoría"
                        >
                            <option value="">Todas las categorías</option>
                            <option value="null">Sin categoría</option>
                            {categories.map((cat) => (
                                <option key={cat.id} value={cat.id}>
                                    {cat.name}
                                </option>
                            ))}
                        </select>
                        <StockStatusSelect value={statusFilter} onValueChange={setStatusFilter} className="w-full md:w-60" />
                    </div>
                </div>
                {multiLocation && (
                    <p className="mb-3 text-xs text-slate-500">
                        {filteredName
                            ? `Cantidades en ${filteredName}. «Total del negocio» suma todas las ubicaciones.`
                            : '«Total físico del negocio» suma todas las ubicaciones; no es lo disponible para vender en Caja.'}{' '}
                        El estado se calcula sobre {primaryName}, la ubicación de venta.
                    </p>
                )}
                <div className="overflow-x-auto">
                    <table className="min-w-full divide-y divide-slate-100 text-sm" data-testid="inventory-table">
                        <thead>
                            <tr className="text-left text-xs uppercase tracking-wide text-slate-500">
                                <SortableHeader
                                    label="Producto"
                                    sortKey="product"
                                    activeSortKey="product"
                                    sortDir={ordering === 'name' ? 'asc' : 'desc'}
                                    onToggleSort={() => setOrdering((prev) => (prev === 'name' ? '-name' : 'name'))}
                                />
                                {!multiLocation && (
                                    <>
                                        <th className="px-3 py-2 text-center">Físico</th>
                                        <th className="px-3 py-2 text-center">Reservado</th>
                                        <th className="px-3 py-2 text-center">Disponible</th>
                                    </>
                                )}
                                {multiLocation && effectiveLocation && (
                                    <>
                                        <th className="px-3 py-2 text-center">Físico en {filteredName}</th>
                                        <th className="px-3 py-2 text-center">Reservado en {filteredName}</th>
                                        <th className="px-3 py-2 text-center">Disponible en {filteredName}</th>
                                        <th className="px-3 py-2 text-center">Total del negocio</th>
                                    </>
                                )}
                                {multiLocation && !effectiveLocation && (
                                    <>
                                        {columns.map((column) => (
                                            <th key={column.id ?? column.name} className="px-3 py-2 text-center">
                                                {column.name}
                                            </th>
                                        ))}
                                        <th className="px-3 py-2 text-center">Total físico del negocio</th>
                                    </>
                                )}
                                {!multiLocation && <th className="px-3 py-2 text-center">Stock mínimo</th>}
                                <th className="px-3 py-2">{multiLocation ? `Estado (${primaryName})` : 'Estado'}</th>
                                <th className="px-3 py-2" />
                            </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100">
                            {stockQuery.isLoading && (
                                <tr>
                                    <td colSpan={colSpan} className="px-3 py-6 text-center text-slate-500">
                                        Cargando inventario...
                                    </td>
                                </tr>
                            )}
                            {stockQuery.isError && (
                                <tr>
                                    <td colSpan={colSpan} className="px-3 py-6 text-center text-rose-600">
                                        No pudimos cargar el inventario.
                                    </td>
                                </tr>
                            )}
                            {!stockQuery.isLoading && !stockQuery.isError && rows.length === 0 && (
                                <tr>
                                    <td colSpan={colSpan} className="px-3 py-6 text-center text-slate-500">
                                        {categoryFilter !== undefined ? 'No hay productos en esta categoría.' : 'No hay registros para mostrar.'}
                                    </td>
                                </tr>
                            )}
                            {rows.map((row) => {
                                const single = row.locations[0];
                                const badge = statusBadges[row.primary_status];
                                return (
                                    <tr key={row.product.id} data-testid={`row-${row.product.name}`}>
                                        <td className="px-3 py-3">
                                            <p className="font-medium text-slate-900">{row.product.name}</p>
                                            <p className="text-xs text-slate-400">SKU {row.product.sku || '—'}</p>
                                        </td>
                                        {!multiLocation && single && (
                                            <>
                                                <td className="px-3 py-3 text-center font-semibold text-slate-900">
                                                    {formatStockQty(single.physical_quantity)}
                                                </td>
                                                <td className="px-3 py-3 text-center text-slate-500">{formatStockQty(single.reserved_quantity)}</td>
                                                <td className="px-3 py-3 text-center">
                                                    <AvailableText entry={single} />
                                                </td>
                                            </>
                                        )}
                                        {multiLocation && effectiveLocation && single && (
                                            <>
                                                <td className="px-3 py-3 text-center" data-testid="filtered-physical">
                                                    <span className="block text-base font-semibold text-slate-900">
                                                        {formatStockQty(single.physical_quantity)}
                                                    </span>
                                                    <span className="block text-xs text-slate-500">en {single.location_name}</span>
                                                </td>
                                                <td className="px-3 py-3 text-center text-slate-500">{formatStockQty(single.reserved_quantity)}</td>
                                                <td className="px-3 py-3 text-center">
                                                    <AvailableText entry={single} />
                                                </td>
                                                <td className="px-3 py-3 text-center" data-testid="business-total">
                                                    <span className="block font-semibold text-slate-700">
                                                        {formatStockQty(row.business_physical_quantity)}
                                                    </span>
                                                    <span className="block text-xs text-slate-500">en total</span>
                                                </td>
                                            </>
                                        )}
                                        {multiLocation && !effectiveLocation && (
                                            <>
                                                {row.locations.map((entry) => (
                                                    <LocationBreakdownCell key={entry.location_id ?? entry.location_name} entry={entry} />
                                                ))}
                                                <td className="px-3 py-3 text-center" data-testid="business-total">
                                                    <span className="block text-base font-semibold text-slate-700">
                                                        {formatStockQty(row.business_physical_quantity)}
                                                    </span>
                                                    <span className="block text-xs text-slate-500">en total</span>
                                                </td>
                                            </>
                                        )}
                                        {!multiLocation && (
                                            <td className="px-3 py-3 text-center text-slate-500">{formatStockQty(row.product.stock_min)}</td>
                                        )}
                                        <td className="px-3 py-3">
                                            <span className={`rounded-full px-3 py-1 text-xs font-semibold ${badge.className}`}>{badge.label}</span>
                                        </td>
                                        <td className="px-3 py-3">
                                            {canRegister ? (
                                                <button
                                                    type="button"
                                                    onClick={() => setModal({ productId: row.product.id, locationId: effectiveLocation || undefined })}
                                                    className="rounded-full border border-slate-200 px-3 py-1 text-xs font-semibold text-slate-600 hover:border-slate-900 hover:text-slate-900"
                                                >
                                                    {canManage ? 'Ajustar' : 'Entrada'}
                                                </button>
                                            ) : null}
                                        </td>
                                    </tr>
                                );
                            })}
                        </tbody>
                    </table>
                </div>
                {data && data.count > PAGE_SIZE && (
                    <div className="mt-4">
                        <ReportsPagination
                            count={data.count}
                            limit={PAGE_SIZE}
                            offset={offset}
                            onChange={setOffset}
                            disabled={stockQuery.isFetching}
                        />
                    </div>
                )}
                <p className="mt-4 text-sm text-slate-500">
                    ¿Buscás quién movió qué?{' '}
                    <Link href="/app/gestion/stock/movimientos" className="font-semibold text-slate-900 underline">
                        Ver movimientos
                    </Link>
                </p>
            </div>
            <MovementModal
                open={modal !== null}
                onClose={() => setModal(null)}
                canReceive={canReceive}
                canManage={canManage}
                locations={locations}
                initialProductId={modal?.productId}
                initialLocationId={modal?.locationId}
                onSaved={setFeedback}
            />
        </section>
    );
}
