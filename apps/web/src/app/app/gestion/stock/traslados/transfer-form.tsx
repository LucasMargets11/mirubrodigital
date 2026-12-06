"use client";

import { useDeferredValue, useMemo, useRef, useState } from 'react';

import { ApiError } from '@/lib/api/client';
import { formatStockQty, newIdempotencyKey, stockApiErrorText } from '@/features/gestion/stock-locations/format';
import { useCreateStockTransfer, useStockByLocation } from '@/features/gestion/stock-locations/hooks';
import type { StockLocation, StockTransfer } from '@/features/gestion/stock-locations/types';

type Line = { productId: string; productName: string; quantity: string };

type TransferFormProps = {
    /** Ubicaciones activas (2 o más). */
    locations: StockLocation[];
    onCancel: () => void;
    onDone: (transfer: StockTransfer) => void;
};

/**
 * Firma del contenido de la operación. Mismo contenido → misma
 * idempotency_key (un reintento tras un corte no duplica el traslado);
 * contenido corregido → clave nueva (la anterior con otro contenido sería 409).
 */
export function transferSignature(originId: string, destinationId: string, lines: Line[]): string {
    const sorted = lines
        .map((line) => [line.productId, Number(line.quantity).toFixed(2)])
        .sort((a, b) => a[0].localeCompare(b[0]));
    return JSON.stringify([originId, destinationId, sorted]);
}

export function TransferForm({ locations, onCancel, onDone }: TransferFormProps) {
    const secondary = locations.find((l) => !l.is_primary);
    const primary = locations.find((l) => l.is_primary);
    const [originId, setOriginId] = useState(secondary?.id ?? locations[0]?.id ?? '');
    const [destinationId, setDestinationId] = useState(primary?.id ?? locations[1]?.id ?? '');
    const [lines, setLines] = useState<Line[]>([]);
    const [step, setStep] = useState<'edit' | 'review'>('edit');
    const [search, setSearch] = useState('');
    const [error, setError] = useState('');
    const keyRef = useRef<{ signature: string; key: string } | null>(null);
    const deferredSearch = useDeferredValue(search.trim());

    const createTransfer = useCreateStockTransfer();
    const origin = locations.find((l) => l.id === originId);
    const destination = locations.find((l) => l.id === destinationId);

    const productIds = useMemo(() => lines.map((line) => line.productId), [lines]);
    const availabilityQuery = useStockByLocation(
        { productIds, limit: 100 },
        { enabled: productIds.length > 0 },
    );
    const pickerQuery = useStockByLocation(
        { search: deferredSearch, limit: 10 },
        { enabled: deferredSearch.length >= 2 },
    );

    const entryFor = (rows: typeof availabilityQuery.data, productId: string, locationId: string) =>
        rows?.results.find((row) => row.product.id === productId)?.locations.find((entry) => entry.location_id === locationId);

    const availableInOrigin = (productId: string): number | undefined => {
        const entry = entryFor(availabilityQuery.data, productId, originId) ?? entryFor(pickerQuery.data, productId, originId);
        return entry ? Number(entry.available_quantity) : undefined;
    };

    const lineIssues = lines.map((line) => {
        const qty = Number(line.quantity);
        if (!line.quantity.trim() || !Number.isFinite(qty) || qty <= 0) return 'Ingresá una cantidad mayor a cero.';
        const available = availableInOrigin(line.productId);
        if (available !== undefined && qty > available) {
            return `Supera lo disponible en ${origin?.name}: ${formatStockQty(available)}.`;
        }
        return '';
    });
    const sameLocation = originId !== '' && originId === destinationId;
    const canReview = lines.length > 0 && !sameLocation && originId && destinationId && lineIssues.every((issue) => !issue);

    function addLine(productId: string, productName: string) {
        if (lines.some((line) => line.productId === productId)) return;
        setLines((prev) => [...prev, { productId, productName, quantity: '' }]);
        setSearch('');
    }

    async function confirm() {
        setError('');
        const signature = transferSignature(originId, destinationId, lines);
        if (!keyRef.current || keyRef.current.signature !== signature) {
            keyRef.current = { signature, key: newIdempotencyKey() };
        }
        try {
            const transfer = await createTransfer.mutateAsync({
                origin_location_id: originId,
                destination_location_id: destinationId,
                idempotency_key: keyRef.current.key,
                lines: lines.map((line) => ({ product_id: line.productId, quantity: line.quantity.trim() })),
            });
            onDone(transfer);
        } catch (err) {
            if (err instanceof ApiError) {
                // Rechazo de negocio (p. ej. Caja vendió mientras tanto): se
                // muestra tal cual, se relee el disponible y se conservan los
                // renglones para corregirlos.
                setError(stockApiErrorText(err, 'No pudimos confirmar el traslado.'));
                setStep('edit');
                void availabilityQuery.refetch();
            } else {
                setError('No hubo respuesta del servidor. Podés reintentar: es la misma operación y no se duplica.');
            }
        }
    }

    if (step === 'review') {
        return (
            <div className="space-y-4" data-testid="transfer-review">
                <p className="text-sm text-slate-700">
                    Revisá el traslado de <strong>{origin?.name}</strong> a <strong>{destination?.name}</strong>:
                </p>
                <ul className="divide-y divide-slate-100 rounded-xl border border-slate-200 text-sm">
                    {lines.map((line) => {
                        const fromEntry = entryFor(availabilityQuery.data, line.productId, originId);
                        const toEntry = entryFor(availabilityQuery.data, line.productId, destinationId);
                        const qty = Number(line.quantity);
                        return (
                            <li key={line.productId} className="px-3 py-2">
                                <span className="font-medium text-slate-900">{line.productName}</span> · {formatStockQty(qty)}
                                {fromEntry && toEntry && (
                                    <span className="block text-xs text-slate-500">
                                        {origin?.name}: {formatStockQty(fromEntry.physical_quantity)} →{' '}
                                        {formatStockQty(Number(fromEntry.physical_quantity) - qty)} · {destination?.name}:{' '}
                                        {formatStockQty(toEntry.physical_quantity)} → {formatStockQty(Number(toEntry.physical_quantity) + qty)}
                                    </span>
                                )}
                            </li>
                        );
                    })}
                </ul>
                <p className="text-xs text-slate-500">El total del negocio no cambia. Las reservas de pedidos no se mueven.</p>
                {error && (
                    <p role="alert" className="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700">
                        {error}
                    </p>
                )}
                <div className="flex justify-end gap-3">
                    <button
                        type="button"
                        onClick={() => setStep('edit')}
                        className="rounded-full border border-slate-300 px-5 py-2 text-sm font-semibold text-slate-600 hover:border-slate-900"
                    >
                        Volver
                    </button>
                    <button
                        type="button"
                        onClick={confirm}
                        disabled={createTransfer.isPending}
                        className="rounded-full bg-slate-900 px-5 py-2 text-sm font-semibold text-white hover:bg-slate-800 disabled:opacity-60"
                    >
                        {createTransfer.isPending ? 'Confirmando...' : 'Confirmar traslado'}
                    </button>
                </div>
            </div>
        );
    }

    return (
        <div className="space-y-4" data-testid="transfer-edit">
            <div className="grid gap-4 md:grid-cols-2">
                <label className="text-sm font-medium text-slate-700">
                    Origen *
                    <select
                        value={originId}
                        onChange={(event) => setOriginId(event.target.value)}
                        className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm text-slate-600 focus:border-slate-900 focus:outline-none"
                    >
                        {locations.map((location) => (
                            <option key={location.id} value={location.id}>
                                {location.name}
                            </option>
                        ))}
                    </select>
                </label>
                <label className="text-sm font-medium text-slate-700">
                    Destino *
                    <select
                        value={destinationId}
                        onChange={(event) => setDestinationId(event.target.value)}
                        className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm text-slate-600 focus:border-slate-900 focus:outline-none"
                    >
                        {locations.map((location) => (
                            <option key={location.id} value={location.id}>
                                {location.name}
                            </option>
                        ))}
                    </select>
                </label>
            </div>
            {sameLocation && <p className="text-xs text-rose-600">El origen y el destino deben ser distintos.</p>}
            <div>
                <input
                    type="search"
                    value={search}
                    onChange={(event) => setSearch(event.target.value)}
                    placeholder="Buscar producto para agregar (2 letras o más)"
                    aria-label="Buscar producto para agregar"
                    className="w-full rounded-xl border border-slate-200 px-3 py-2 text-sm focus:border-slate-900 focus:outline-none"
                />
                {deferredSearch.length >= 2 && (
                    <ul className="mt-2 max-h-48 divide-y divide-slate-100 overflow-y-auto rounded-xl border border-slate-200 text-sm">
                        {pickerQuery.isFetching && !pickerQuery.data && <li className="px-3 py-2 text-slate-500">Buscando...</li>}
                        {(pickerQuery.data?.results ?? []).map((row) => {
                            const entry = row.locations.find((e) => e.location_id === originId);
                            return (
                                <li key={row.product.id} className="flex items-center justify-between gap-3 px-3 py-2">
                                    <span>
                                        {row.product.name}
                                        <span className="block text-xs text-slate-500">
                                            Disponible en {origin?.name}: {formatStockQty(entry?.available_quantity ?? 0)}
                                        </span>
                                    </span>
                                    <button
                                        type="button"
                                        onClick={() => addLine(row.product.id, row.product.name)}
                                        disabled={lines.some((line) => line.productId === row.product.id)}
                                        className="rounded-full border border-slate-200 px-3 py-1 text-xs font-semibold text-slate-600 hover:border-slate-900 disabled:opacity-40"
                                    >
                                        Agregar
                                    </button>
                                </li>
                            );
                        })}
                        {pickerQuery.data && pickerQuery.data.results.length === 0 && (
                            <li className="px-3 py-2 text-slate-500">Sin coincidencias.</li>
                        )}
                    </ul>
                )}
            </div>
            {lines.length > 0 && (
                <ul className="space-y-2" data-testid="transfer-lines">
                    {lines.map((line, index) => {
                        const available = availableInOrigin(line.productId);
                        return (
                            <li key={line.productId} className="rounded-xl border border-slate-200 px-3 py-2">
                                <div className="flex flex-wrap items-center justify-between gap-3">
                                    <span className="text-sm font-medium text-slate-900">
                                        {line.productName}
                                        <span className="block text-xs font-normal text-slate-500">
                                            Disponible en {origin?.name}: {available === undefined ? '…' : formatStockQty(available)}
                                        </span>
                                    </span>
                                    <div className="flex items-center gap-2">
                                        <input
                                            type="number"
                                            min="0"
                                            step="0.01"
                                            inputMode="decimal"
                                            aria-label={`Cantidad de ${line.productName}`}
                                            value={line.quantity}
                                            onChange={(event) =>
                                                setLines((prev) =>
                                                    prev.map((item, i) => (i === index ? { ...item, quantity: event.target.value } : item)),
                                                )
                                            }
                                            className="w-28 rounded-xl border border-slate-200 px-3 py-1 text-sm focus:border-slate-900 focus:outline-none"
                                        />
                                        <button
                                            type="button"
                                            onClick={() => setLines((prev) => prev.filter((_, i) => i !== index))}
                                            className="text-xs font-semibold text-rose-600"
                                        >
                                            Quitar
                                        </button>
                                    </div>
                                </div>
                                {lineIssues[index] && line.quantity !== '' && (
                                    <p className="mt-1 text-xs text-rose-600">{lineIssues[index]}</p>
                                )}
                            </li>
                        );
                    })}
                </ul>
            )}
            {error && (
                <p role="alert" className="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700">
                    {error}
                </p>
            )}
            <div className="flex justify-end gap-3">
                <button
                    type="button"
                    onClick={onCancel}
                    className="rounded-full border border-slate-300 px-5 py-2 text-sm font-semibold text-slate-600 hover:border-slate-900"
                >
                    Cancelar
                </button>
                <button
                    type="button"
                    onClick={() => {
                        setError('');
                        setStep('review');
                    }}
                    disabled={!canReview}
                    className="rounded-full bg-slate-900 px-5 py-2 text-sm font-semibold text-white hover:bg-slate-800 disabled:cursor-not-allowed disabled:opacity-60"
                >
                    Revisar traslado
                </button>
            </div>
        </div>
    );
}
