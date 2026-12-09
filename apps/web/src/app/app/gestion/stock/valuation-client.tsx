"use client";

import { useDeferredValue, useMemo, useState } from 'react';

import { useInventoryValuation } from '@/features/gestion/hooks';
import type { InventoryValuationFilters, InventoryValuationItem } from '@/features/gestion/types';
import { activeLocations, formatStockQty } from '@/features/gestion/stock-locations/format';
import { useStockLocations } from '@/features/gestion/stock-locations/hooks';
import { ReportsPagination } from '@/modules/reports/components/pagination';

const PAGE_SIZE = 25;

const statusOptions = [
    { value: '', label: 'Todos los estados' },
    { value: 'ok', label: 'En orden' },
    { value: 'low', label: 'Stock bajo' },
    { value: 'out', label: 'Sin stock' },
];

const sortOptions = [
    { value: 'sale_value_desc', label: 'Mayor valor a precio' },
    { value: 'profit_desc', label: 'Mayor diferencia precio − costo' },
    { value: 'qty_desc', label: 'Mayor cantidad' },
    { value: 'name_asc', label: 'Nombre (A-Z)' },
];

const activeOptions = [
    { value: 'all', label: 'Activos e inactivos' },
    { value: 'true', label: 'Solo activos' },
    { value: 'false', label: 'Solo inactivos' },
];

const activeScopeText: Record<string, string> = {
    all: 'activos e inactivos',
    true: 'solo activos',
    false: 'solo inactivos',
};

const statusStyles: Record<string, string> = {
    ok: 'bg-emerald-100 text-emerald-700',
    low: 'bg-amber-100 text-amber-700',
    out: 'bg-rose-100 text-rose-700',
};

const statusLabels: Record<string, string> = {
    ok: 'En orden',
    low: 'Stock bajo',
    out: 'Sin stock',
};

/** Solo formatea lo que manda el servidor: los importes no se recalculan acá. */
export function formatCurrency(value?: string | null) {
    if (value === null || value === undefined) {
        return '—';
    }
    const numeric = Number(value);
    if (Number.isNaN(numeric)) {
        return '—';
    }
    return new Intl.NumberFormat('es-AR', {
        style: 'currency',
        currency: 'ARS',
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    }).format(numeric);
}

function formatMargin(value?: string | null) {
    if (value === null || value === undefined) {
        return '—';
    }
    const numeric = Number(value);
    if (Number.isNaN(numeric)) {
        return '—';
    }
    return `${(numeric * 100).toFixed(1)}%`;
}

function RowFlags({ item, canViewCost }: { item: InventoryValuationItem; canViewCost: boolean }) {
    const flags: { label: string; className: string }[] = [];
    if (item.negative_stock) flags.push({ label: 'Stock negativo', className: 'bg-rose-100 text-rose-700' });
    if (canViewCost && item.missing_cost) flags.push({ label: 'Sin costo', className: 'bg-amber-100 text-amber-800' });
    if (item.missing_price) flags.push({ label: 'Sin precio', className: 'bg-amber-100 text-amber-800' });
    if (!item.is_active) flags.push({ label: 'Inactivo', className: 'bg-slate-100 text-slate-600' });
    if (flags.length === 0) return null;
    return (
        <span className="mt-1 flex flex-wrap gap-1">
            {flags.map((flag) => (
                <span key={flag.label} className={`rounded-full px-2 py-0.5 text-[11px] font-semibold ${flag.className}`}>
                    {flag.label}
                </span>
            ))}
        </span>
    );
}

type StockValuationClientProps = {
    canViewCost: boolean;
};

export function StockValuationClient({ canViewCost }: StockValuationClientProps) {
    const [filters, setFilters] = useState<InventoryValuationFilters>({
        search: '',
        status: '',
        sort: 'sale_value_desc',
        hideZero: true,
        active: 'all',
        locationId: '',
    });
    const [offset, setOffset] = useState(0);
    const deferredSearch = useDeferredValue(filters.search ?? '');

    const locationsQuery = useStockLocations();
    const locations = useMemo(() => activeLocations(locationsQuery.data), [locationsQuery.data]);
    const multiLocation = locations.length > 1;
    const effectiveLocation =
        multiLocation && locations.some((location) => location.id === filters.locationId) ? filters.locationId ?? '' : '';

    // Sin costos no se ordena por diferencia precio − costo.
    const effectiveSort = !canViewCost && filters.sort === 'profit_desc' ? 'sale_value_desc' : filters.sort ?? 'sale_value_desc';

    const valuationQuery = useInventoryValuation({
        ...filters,
        sort: effectiveSort,
        search: deferredSearch,
        locationId: effectiveLocation || undefined,
        limit: PAGE_SIZE,
        offset,
    });
    const data = valuationQuery.data;
    const items = data?.items ?? [];
    const totals = data?.totals;
    const anomalies = data?.anomalies;
    const itemsCount = totals?.items_count ?? 0;
    const breakdown = data?.scope.type === 'business' && (data?.by_location.length ?? 0) > 1 ? data.by_location : [];
    const availableSortOptions = canViewCost ? sortOptions : sortOptions.filter((option) => option.value !== 'profit_desc');
    const columnCount = canViewCost ? 9 : 5;

    const handleFilterChange = <K extends keyof InventoryValuationFilters>(key: K, value: InventoryValuationFilters[K]) => {
        setOffset(0);
        setFilters((prev) => ({ ...prev, [key]: value }));
    };

    const selectedName = locations.find((location) => location.id === effectiveLocation)?.name;
    const scopeTitle = selectedName ?? 'Todo el negocio';
    const scopeDetail = selectedName
        ? `Solo el stock físico de ${selectedName}.`
        : multiLocation
          ? `Suma de todas las ubicaciones activas: ${locations.map((location) => location.name).join(' + ')}.`
          : null;
    const filterParts = [`Productos ${activeScopeText[filters.active ?? 'all']}`];
    if (filters.hideZero) filterParts.push('sin los que están en cero');
    if (filters.status) filterParts.push(`estado «${statusLabels[filters.status] ?? filters.status}»`);
    if (deferredSearch.trim()) filterParts.push(`búsqueda «${deferredSearch.trim()}»`);

    const cards = [{ label: 'Valor a precio de venta', value: formatCurrency(totals?.total_sale_value) }];
    if (canViewCost) {
        cards.push(
            { label: 'Valor a costo', value: formatCurrency(totals?.total_cost_value) },
            { label: 'Diferencia precio − costo', value: formatCurrency(totals?.total_potential_profit) },
        );
    }

    const anomalyLines: string[] = [];
    if (anomalies) {
        if (anomalies.negative_items_count > 0) {
            const costPart = canViewCost && anomalies.negative_cost_value ? ` y ${formatCurrency(anomalies.negative_cost_value)} a costo` : '';
            anomalyLines.push(
                `${anomalies.negative_items_count} producto(s) con stock negativo: restan ${formatCurrency(anomalies.negative_sale_value)} a precio${costPart}. Revisá un conteo o ajuste.`,
            );
        }
        if (canViewCost && (anomalies.missing_cost_items_count ?? 0) > 0) {
            anomalyLines.push(`${anomalies.missing_cost_items_count} producto(s) con existencias y costo en cero: suman 0 al valor a costo.`);
        }
        if (anomalies.missing_price_items_count > 0) {
            anomalyLines.push(`${anomalies.missing_price_items_count} producto(s) con existencias y precio en cero: suman 0 al valor a precio.`);
        }
        if (anomalies.inactive_with_stock_count > 0) {
            anomalyLines.push(`${anomalies.inactive_with_stock_count} producto(s) inactivo(s) todavía tienen existencias.`);
        }
    }

    return (
        <section className="space-y-5">
            <header className="space-y-3">
                <div className="flex flex-col gap-3 md:flex-row md:items-end md:justify-between">
                    <div>
                        <h2 className="text-2xl font-semibold text-slate-900">Valorización del inventario</h2>
                        <p className="text-sm text-slate-500">
                            Stock físico (incluye lo reservado) a precio de venta y costo actuales del catálogo. Es una foto
                            de hoy: no es ganancia realizada ni una valuación histórica.
                        </p>
                    </div>
                    {multiLocation && (
                        <select
                            value={effectiveLocation}
                            onChange={(event) => handleFilterChange('locationId', event.target.value)}
                            className="rounded-2xl border border-slate-200 px-4 py-2 text-sm text-slate-700 focus:border-slate-900 focus:outline-none md:w-64"
                            aria-label="Alcance de la valorización"
                        >
                            <option value="">Todo el negocio</option>
                            {locations.map((location) => (
                                <option key={location.id} value={location.id}>
                                    {location.name}
                                </option>
                            ))}
                        </select>
                    )}
                </div>
                {!canViewCost && (
                    <p className="rounded-2xl border border-slate-200 bg-white px-4 py-3 text-sm text-slate-600">
                        Tu rol no permite ver costos. Solo mostramos el valor a precio de venta.
                    </p>
                )}
            </header>

            <div className="rounded-2xl border border-slate-200 bg-slate-50 px-4 py-3 text-sm text-slate-600" data-testid="valuation-scope">
                <p>
                    <span className="font-semibold text-slate-900">Alcance: {scopeTitle}.</span>
                    {scopeDetail ? ` ${scopeDetail}` : ''}
                </p>
                <p className="text-xs text-slate-500">
                    Totales de los {itemsCount} productos filtrados (todas las páginas). {filterParts.join(' · ')}.
                </p>
            </div>

            <div className="grid gap-4 md:grid-cols-3">
                {cards.map((card) => (
                    <article key={card.label} className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
                        <p className="text-xs uppercase tracking-wide text-slate-400">{card.label}</p>
                        <p className="mt-2 text-3xl font-semibold text-slate-900" data-testid={`card-${card.label}`}>
                            {card.value}
                        </p>
                    </article>
                ))}
            </div>

            {anomalyLines.length > 0 && (
                <div className="rounded-2xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900" role="status">
                    <p className="font-semibold">Revisá antes de usar estos números</p>
                    <ul className="mt-1 list-disc space-y-0.5 pl-5">
                        {anomalyLines.map((line) => (
                            <li key={line}>{line}</li>
                        ))}
                    </ul>
                </div>
            )}

            {breakdown.length > 0 && (
                <div className="rounded-3xl border border-slate-200 bg-white p-5 shadow-sm">
                    <h3 className="text-sm font-semibold text-slate-900">Desglose por ubicación</h3>
                    <div className="mt-3 overflow-x-auto">
                        <table className="min-w-full divide-y divide-slate-100 text-sm" aria-label="Desglose por ubicación">
                            <thead>
                                <tr className="text-left text-xs uppercase tracking-wide text-slate-500">
                                    <th className="px-3 py-2">Ubicación</th>
                                    <th className="px-3 py-2 text-right">Valor a precio</th>
                                    {canViewCost ? <th className="px-3 py-2 text-right">Valor a costo</th> : null}
                                </tr>
                            </thead>
                            <tbody className="divide-y divide-slate-100">
                                {breakdown.map((entry) => (
                                    <tr key={entry.location_id} data-testid={`breakdown-${entry.location_name}`}>
                                        <td className="px-3 py-2">
                                            <button
                                                type="button"
                                                onClick={() => handleFilterChange('locationId', entry.location_id)}
                                                className="font-medium text-slate-900 underline-offset-2 hover:underline"
                                            >
                                                {entry.location_name}
                                            </button>
                                            {entry.is_primary ? <span className="ml-2 text-xs text-slate-400">principal</span> : null}
                                        </td>
                                        <td className="px-3 py-2 text-right">{formatCurrency(entry.total_sale_value)}</td>
                                        {canViewCost ? <td className="px-3 py-2 text-right">{formatCurrency(entry.total_cost_value)}</td> : null}
                                    </tr>
                                ))}
                                <tr className="font-semibold text-slate-900" data-testid="breakdown-total">
                                    <td className="px-3 py-2">Todo el negocio</td>
                                    <td className="px-3 py-2 text-right">{formatCurrency(totals?.total_sale_value)}</td>
                                    {canViewCost ? <td className="px-3 py-2 text-right">{formatCurrency(totals?.total_cost_value)}</td> : null}
                                </tr>
                            </tbody>
                        </table>
                    </div>
                </div>
            )}

            <div className="rounded-3xl border border-slate-200 bg-white p-5 shadow-sm">
                {valuationQuery.isError ? (
                    <p className="mb-3 rounded-2xl border border-rose-200 bg-rose-50 px-4 py-2 text-sm text-rose-700">
                        No pudimos calcular la valorización. Intentá nuevamente.
                    </p>
                ) : null}
                <div className="grid gap-3 md:grid-cols-4">
                    <input
                        type="search"
                        value={filters.search ?? ''}
                        onChange={(event) => handleFilterChange('search', event.target.value)}
                        placeholder="Buscar por nombre o SKU"
                        className="rounded-2xl border border-slate-200 px-4 py-2 text-sm focus:border-slate-900 focus:outline-none md:col-span-2"
                    />
                    <select
                        value={filters.status ?? ''}
                        onChange={(event) => handleFilterChange('status', event.target.value)}
                        className="rounded-2xl border border-slate-200 px-4 py-2 text-sm text-slate-600 focus:border-slate-900 focus:outline-none"
                        aria-label="Estado"
                    >
                        {statusOptions.map((option) => (
                            <option key={option.value} value={option.value}>
                                {option.label}
                            </option>
                        ))}
                    </select>
                    <select
                        value={filters.active ?? 'all'}
                        onChange={(event) => handleFilterChange('active', event.target.value as InventoryValuationFilters['active'])}
                        className="rounded-2xl border border-slate-200 px-4 py-2 text-sm text-slate-600 focus:border-slate-900 focus:outline-none"
                        aria-label="Productos activos o inactivos"
                    >
                        {activeOptions.map((option) => (
                            <option key={option.value} value={option.value}>
                                {option.label}
                            </option>
                        ))}
                    </select>
                </div>
                <div className="mt-3 flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
                    <label className="flex items-center gap-2 text-sm text-slate-500">
                        <input
                            type="checkbox"
                            checked={filters.hideZero ?? false}
                            onChange={(event) => handleFilterChange('hideZero', event.target.checked)}
                            className="size-4 rounded border-slate-300 text-slate-900 focus:ring-slate-500"
                        />
                        Ocultar productos en cero
                    </label>
                    <select
                        value={effectiveSort}
                        onChange={(event) => handleFilterChange('sort', event.target.value as InventoryValuationFilters['sort'])}
                        className="rounded-2xl border border-slate-200 px-4 py-2 text-sm text-slate-600 focus:border-slate-900 focus:outline-none md:w-64"
                        aria-label="Orden"
                    >
                        {availableSortOptions.map((option) => (
                            <option key={option.value} value={option.value}>
                                {option.label}
                            </option>
                        ))}
                    </select>
                </div>
                <p className="mt-3 text-xs uppercase tracking-wide text-slate-400">{itemsCount} productos</p>
                <div className="mt-4 overflow-x-auto">
                    <table className="min-w-full divide-y divide-slate-100 text-sm" aria-label="Valorización por producto">
                        <thead>
                            <tr className="text-left text-xs uppercase tracking-wide text-slate-500">
                                <th className="px-3 py-2">Producto</th>
                                <th className="px-3 py-2">{selectedName ? `Stock en ${selectedName}` : 'Stock físico'}</th>
                                <th className="px-3 py-2">Precio</th>
                                <th className="px-3 py-2">Valor a precio</th>
                                {canViewCost ? <th className="px-3 py-2">Costo</th> : null}
                                {canViewCost ? <th className="px-3 py-2">Valor a costo</th> : null}
                                {canViewCost ? <th className="px-3 py-2">Diferencia</th> : null}
                                {canViewCost ? <th className="px-3 py-2">Margen</th> : null}
                                <th className="px-3 py-2">Estado</th>
                            </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100">
                            {valuationQuery.isLoading && (
                                <tr>
                                    <td colSpan={columnCount} className="px-3 py-6 text-center text-slate-500">
                                        Calculando valorización...
                                    </td>
                                </tr>
                            )}
                            {!valuationQuery.isLoading && items.length === 0 && (
                                <tr>
                                    <td colSpan={columnCount} className="px-3 py-6 text-center text-slate-500">
                                        No encontramos productos que coincidan con los filtros.
                                    </td>
                                </tr>
                            )}
                            {items.map((item) => (
                                <tr key={item.product_id} data-testid={`row-${item.product_id}`}>
                                    <td className="px-3 py-3">
                                        <p className="font-medium text-slate-900">{item.name}</p>
                                        <p className="text-xs text-slate-400">SKU {item.sku || '—'}</p>
                                        <RowFlags item={item} canViewCost={canViewCost} />
                                    </td>
                                    <td className={`px-3 py-3 font-semibold ${item.negative_stock ? 'text-rose-700' : 'text-slate-900'}`}>
                                        {formatStockQty(item.qty)}
                                    </td>
                                    <td className="px-3 py-3 text-slate-600">{formatCurrency(item.price)}</td>
                                    <td className="px-3 py-3 font-semibold text-slate-900">{formatCurrency(item.sale_value)}</td>
                                    {canViewCost ? <td className="px-3 py-3 text-slate-600">{formatCurrency(item.cost)}</td> : null}
                                    {canViewCost ? <td className="px-3 py-3 font-semibold text-slate-900">{formatCurrency(item.cost_value)}</td> : null}
                                    {canViewCost ? <td className="px-3 py-3 text-slate-700">{formatCurrency(item.potential_profit)}</td> : null}
                                    {canViewCost ? <td className="px-3 py-3 text-slate-600">{formatMargin(item.margin_pct)}</td> : null}
                                    <td className="px-3 py-3">
                                        <span className={`rounded-full px-3 py-1 text-xs font-semibold ${statusStyles[item.status] ?? 'bg-slate-100 text-slate-600'}`}>
                                            {statusLabels[item.status] ?? item.status}
                                        </span>
                                    </td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </div>
                {data && data.pagination.count > PAGE_SIZE && (
                    <div className="mt-4">
                        <ReportsPagination
                            count={data.pagination.count}
                            limit={PAGE_SIZE}
                            offset={offset}
                            onChange={setOffset}
                            disabled={valuationQuery.isFetching}
                        />
                    </div>
                )}
            </div>
        </section>
    );
}
