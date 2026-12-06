"use client";

import { useDeferredValue, useEffect, useId, useMemo, useState } from 'react';

import { Modal } from '@/components/ui/modal';
import { useProducts } from '@/features/gestion/hooks';
import { formatStockQty, stockApiErrorText } from '@/features/gestion/stock-locations/format';
import { useCreateLocatedMovement } from '@/features/gestion/stock-locations/hooks';
import type { StockLocation, StockMovementType } from '@/features/gestion/stock-locations/types';

export const movementLabels: Record<StockMovementType, string> = {
    IN: 'Entrada',
    OUT: 'Salida',
    ADJUST: 'Ajuste (conteo)',
    WASTE: 'Merma',
};

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

type MovementModalProps = {
    open: boolean;
    onClose: () => void;
    /** `receive_stock`: entradas. */
    canReceive: boolean;
    /** `manage_stock`: salidas, ajustes y mermas. */
    canManage: boolean;
    /** Ubicaciones activas, principal primero. Vacío = negocio sin principal materializada. */
    locations: StockLocation[];
    initialProductId?: string;
    initialLocationId?: string;
    onSaved: (message: string) => void;
};

/** Permisos efectivos de B: IN con receive_stock; OUT/ADJUST/WASTE con manage_stock. */
export function allowedMovementTypes(canReceive: boolean, canManage: boolean): StockMovementType[] {
    const types: StockMovementType[] = [];
    if (canReceive) types.push('IN');
    if (canManage) types.push('OUT', 'ADJUST', 'WASTE');
    return types;
}

export function movementSummary(type: StockMovementType, quantity: string, locationName: string): string {
    const qty = formatStockQty(quantity);
    if (type === 'ADJUST') {
        return `El físico en ${locationName} queda en ${qty}.`;
    }
    return `${movementLabels[type]} de ${qty} en ${locationName}.`;
}

export function MovementModal({
    open,
    onClose,
    canReceive,
    canManage,
    locations,
    initialProductId,
    initialLocationId,
    onSaved,
}: MovementModalProps) {
    const types = allowedMovementTypes(canReceive, canManage);
    const primary = locations.find((location) => location.is_primary) ?? locations[0];
    const showLocation = locations.length > 1;

    const [productId, setProductId] = useState('');
    const [movementType, setMovementType] = useState<StockMovementType>(types[0] ?? 'IN');
    const [quantity, setQuantity] = useState('');
    const [note, setNote] = useState('');
    const [locationId, setLocationId] = useState('');
    const [productSearch, setProductSearch] = useState('');
    const [errors, setErrors] = useState<Record<string, string>>({});
    const [serverError, setServerError] = useState('');

    const deferredSearch = useDeferredValue(productSearch.trim());
    const searchEnabled = deferredSearch.length >= 2;
    const baseProducts = useProducts('', false, undefined, { enabled: open });
    const searchProducts = useProducts(deferredSearch, false, undefined, { enabled: open && searchEnabled });
    const createMovement = useCreateLocatedMovement();
    const productSelectId = useId();

    useEffect(() => {
        if (!open) return;
        setProductId(initialProductId ?? '');
        setMovementType(types[0] ?? 'IN');
        setQuantity('');
        setNote('');
        setLocationId(initialLocationId && locations.some((l) => l.id === initialLocationId) ? initialLocationId : primary?.id ?? '');
        setProductSearch('');
        setErrors({});
        setServerError('');
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [open]);

    const options = useMemo(() => {
        const list = searchEnabled && searchProducts.data ? searchProducts.data : baseProducts.data ?? [];
        const term = productSearch.trim().toLowerCase();
        const filtered = !searchEnabled && term
            ? list.filter((p) => p.name.toLowerCase().includes(term) || (p.sku ?? '').toLowerCase().includes(term))
            : list;
        const selected = (baseProducts.data ?? []).concat(searchProducts.data ?? []).find((p) => p.id === productId);
        return selected && !filtered.some((p) => p.id === selected.id) ? [selected, ...filtered] : filtered;
    }, [searchEnabled, searchProducts.data, baseProducts.data, productSearch, productId]);

    const location = locations.find((l) => l.id === locationId) ?? primary;
    const locationName = location?.name ?? 'Local principal';
    const quantityNumber = Number(quantity);
    const quantityValid =
        quantity.trim() !== '' && Number.isFinite(quantityNumber) && (movementType === 'ADJUST' ? quantityNumber >= 0 : quantityNumber > 0);

    async function handleSubmit() {
        const nextErrors: Record<string, string> = {};
        if (!UUID_RE.test(productId)) nextErrors.product_id = 'Seleccioná un producto';
        if (!quantityValid) {
            nextErrors.quantity = movementType === 'ADJUST' ? 'Ingresá la cantidad contada (puede ser 0)' : 'Ingresá una cantidad mayor a cero';
        }
        setErrors(nextErrors);
        if (Object.keys(nextErrors).length > 0) return;
        setServerError('');
        try {
            await createMovement.mutateAsync({
                product_id: productId,
                movement_type: movementType,
                quantity: quantity.trim(),
                note: note || undefined,
                // La «Local principal» virtual (id null) nunca viaja: omitir = principal.
                location_id: location?.id || undefined,
            });
            onSaved(`${movementSummary(movementType, quantity, locationName)} Registrado.`);
            onClose();
        } catch (error) {
            setServerError(stockApiErrorText(error, 'No pudimos registrar el movimiento.'));
        }
    }

    return (
        <Modal open={open} onClose={onClose} title="Movimiento de inventario">
            <div className="space-y-4">
                <div className="text-sm font-medium text-slate-700">
                    <label htmlFor={productSelectId}>Producto *</label>
                    <input
                        type="search"
                        value={productSearch}
                        onChange={(event) => setProductSearch(event.target.value)}
                        placeholder="Buscar por nombre o SKU"
                        aria-label="Buscar producto"
                        className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm focus:border-slate-900 focus:outline-none"
                    />
                    <select
                        id={productSelectId}
                        value={productId}
                        onChange={(event) => setProductId(event.target.value)}
                        className="mt-2 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm text-slate-600 focus:border-slate-900 focus:outline-none"
                    >
                        <option value="">{options.length === 0 ? 'Sin coincidencias' : 'Seleccioná un producto'}</option>
                        {options.map((product) => (
                            <option key={product.id} value={product.id}>
                                {product.name}
                                {product.sku ? ` · SKU ${product.sku}` : ''}
                            </option>
                        ))}
                    </select>
                    {errors.product_id && <span className="text-xs text-rose-600">{errors.product_id}</span>}
                </div>
                <div className="grid gap-4 md:grid-cols-2">
                    <label className="text-sm font-medium text-slate-700">
                        Tipo *
                        <select
                            value={movementType}
                            onChange={(event) => setMovementType(event.target.value as StockMovementType)}
                            className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm text-slate-600 focus:border-slate-900 focus:outline-none"
                        >
                            {types.map((value) => (
                                <option key={value} value={value}>
                                    {movementLabels[value]}
                                </option>
                            ))}
                        </select>
                    </label>
                    <label className="text-sm font-medium text-slate-700">
                        {movementType === 'ADJUST' ? 'Cantidad contada *' : 'Cantidad *'}
                        <input
                            type="number"
                            min="0"
                            step="0.01"
                            inputMode="decimal"
                            value={quantity}
                            onChange={(event) => setQuantity(event.target.value)}
                            className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm focus:border-slate-900 focus:outline-none"
                        />
                        {errors.quantity && <span className="text-xs text-rose-600">{errors.quantity}</span>}
                    </label>
                </div>
                {showLocation && (
                    <label className="block text-sm font-medium text-slate-700">
                        Ubicación *
                        <select
                            value={locationId}
                            onChange={(event) => setLocationId(event.target.value)}
                            className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm text-slate-600 focus:border-slate-900 focus:outline-none"
                        >
                            {locations.map((option) => (
                                <option key={option.id} value={option.id}>
                                    {option.is_primary ? `${option.name} (principal)` : option.name}
                                </option>
                            ))}
                        </select>
                    </label>
                )}
                {movementType === 'ADJUST' && (
                    <p className="text-xs text-slate-500">
                        El ajuste fija el físico contado en {locationName}; no suma ni resta. Las reservas de pedidos no cambian.
                    </p>
                )}
                <label className="block text-sm font-medium text-slate-700">
                    Nota
                    <textarea
                        value={note}
                        onChange={(event) => setNote(event.target.value)}
                        className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm focus:border-slate-900 focus:outline-none"
                        rows={2}
                    />
                </label>
                {quantityValid && (
                    <p
                        data-testid="movement-summary"
                        className="rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-sm text-slate-700"
                    >
                        {movementSummary(movementType, quantity, locationName)}
                        {showLocation && location && !location.is_primary && (
                            <span className="block text-xs text-amber-700">
                                No es la ubicación de venta: Caja vende desde {primary?.name}.
                            </span>
                        )}
                    </p>
                )}
                {serverError && (
                    <p role="alert" className="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700">
                        {serverError}
                    </p>
                )}
                <div className="flex justify-end gap-3">
                    <button
                        type="button"
                        onClick={onClose}
                        className="rounded-full border border-slate-300 px-5 py-2 text-sm font-semibold text-slate-600 hover:border-slate-900 hover:text-slate-900"
                    >
                        Cancelar
                    </button>
                    <button
                        type="button"
                        onClick={handleSubmit}
                        disabled={createMovement.isPending}
                        className="rounded-full bg-slate-900 px-5 py-2 text-sm font-semibold text-white hover:bg-slate-800 disabled:cursor-not-allowed disabled:opacity-60"
                    >
                        {createMovement.isPending ? 'Guardando...' : 'Registrar'}
                    </button>
                </div>
            </div>
        </Modal>
    );
}
