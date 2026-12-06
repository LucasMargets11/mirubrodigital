"use client";

import { useState } from 'react';
import Link from 'next/link';

import { Modal } from '@/components/ui/modal';
import { stockApiErrorText } from '@/features/gestion/stock-locations/format';
import {
    useCreateStockLocation,
    useDeactivateStockLocation,
    useReactivateStockLocation,
    useRenameStockLocation,
    useStockLocations,
} from '@/features/gestion/stock-locations/hooks';
import type { StockLocation } from '@/features/gestion/stock-locations/types';

type LocationsClientProps = {
    /** `manage_stock_locations`: alta, renombrado, desactivación y reactivación. */
    canManageLocations: boolean;
};

type Dialog =
    | { kind: 'create' }
    | { kind: 'rename'; location: StockLocation }
    | { kind: 'deactivate'; location: StockLocation }
    | { kind: 'reactivate'; location: StockLocation };

export function LocationsClient({ canManageLocations }: LocationsClientProps) {
    const locationsQuery = useStockLocations();
    const createLocation = useCreateStockLocation();
    const renameLocation = useRenameStockLocation();
    const deactivateLocation = useDeactivateStockLocation();
    const reactivateLocation = useReactivateStockLocation();

    const [dialog, setDialog] = useState<Dialog | null>(null);
    const [name, setName] = useState('');
    const [error, setError] = useState('');
    const [feedback, setFeedback] = useState('');

    const locations = locationsQuery.data ?? [];
    const activeCount = locations.filter((l) => l.is_active).length;

    function open(next: Dialog) {
        setDialog(next);
        setError('');
        setName(next.kind === 'rename' ? next.location.name : '');
    }

    async function submit() {
        if (!dialog) return;
        setError('');
        try {
            if (dialog.kind === 'create') {
                const created = await createLocation.mutateAsync(name);
                setFeedback(`Se creó «${created.name}». Ya podés registrar entradas ahí y trasladar entre ubicaciones.`);
            } else if (dialog.kind === 'rename') {
                const renamed = await renameLocation.mutateAsync({ id: dialog.location.id, name });
                setFeedback(`La ubicación ahora se llama «${renamed.name}».`);
            } else if (dialog.kind === 'reactivate') {
                const reopened = await reactivateLocation.mutateAsync(dialog.location.id);
                setFeedback(
                    `«${reopened.name}» volvió a estar activa. Ya aparece en entradas, compras y traslados; su historial se conserva.`,
                );
            } else {
                const closed = await deactivateLocation.mutateAsync(dialog.location.id);
                setFeedback(`«${closed.name}» quedó desactivada. Su historial sigue en Movimientos y Traslados.`);
            }
            setDialog(null);
        } catch (err) {
            setError(stockApiErrorText(err, 'No pudimos guardar el cambio.'));
        }
    }

    const pending = createLocation.isPending || renameLocation.isPending || deactivateLocation.isPending ||
        reactivateLocation.isPending;

    return (
        <section className="space-y-6">
            <header className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
                <div>
                    <h2 className="text-2xl font-semibold text-slate-900">Ubicaciones</h2>
                    <p className="text-sm text-slate-500">
                        Dónde está físicamente la mercadería. Caja vende siempre desde la ubicación principal.
                    </p>
                </div>
                {canManageLocations && (
                    <button
                        type="button"
                        onClick={() => open({ kind: 'create' })}
                        className="rounded-full bg-slate-900 px-5 py-2 text-sm font-semibold text-white hover:bg-slate-800"
                    >
                        Nueva ubicación
                    </button>
                )}
            </header>
            {feedback && (
                <p role="status" className="rounded-2xl border border-emerald-200 bg-emerald-50 px-4 py-2 text-sm text-emerald-700">
                    {feedback}
                </p>
            )}
            <div className="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
                {locationsQuery.isLoading && <p className="text-sm text-slate-500">Cargando ubicaciones...</p>}
                {locationsQuery.isError && <p className="text-sm text-rose-600">No pudimos cargar las ubicaciones.</p>}
                {!locationsQuery.isLoading && !locationsQuery.isError && (
                    <table className="min-w-full divide-y divide-slate-100 text-sm" data-testid="locations-table">
                        <thead>
                            <tr className="text-left text-xs uppercase tracking-wide text-slate-500">
                                <th className="px-3 py-2">Nombre</th>
                                <th className="px-3 py-2">Rol</th>
                                <th className="px-3 py-2">Estado</th>
                                <th className="px-3 py-2" />
                            </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100">
                            {locations.length === 0 && (
                                <tr>
                                    <td className="px-3 py-3 font-medium text-slate-900">Local principal</td>
                                    <td className="px-3 py-3 text-slate-600">Principal (venta)</td>
                                    <td className="px-3 py-3 text-slate-500" colSpan={2}>
                                        Se crea con el primer uso (primera venta, entrada o nueva ubicación).
                                    </td>
                                </tr>
                            )}
                            {locations.map((location) => (
                                <tr key={location.id}>
                                    <td className="px-3 py-3 font-medium text-slate-900">{location.name}</td>
                                    <td className="px-3 py-3 text-slate-600">{location.is_primary ? 'Principal (venta)' : 'Depósito / secundaria'}</td>
                                    <td className="px-3 py-3">
                                        <span
                                            className={`rounded-full px-3 py-1 text-xs font-semibold ${
                                                location.is_active ? 'bg-emerald-100 text-emerald-700' : 'bg-slate-100 text-slate-500'
                                            }`}
                                        >
                                            {location.is_active ? 'Activa' : 'Desactivada'}
                                        </span>
                                    </td>
                                    <td className="px-3 py-3 text-right">
                                        <div className="flex flex-wrap justify-end gap-2">
                                            <Link
                                                href={`/app/gestion/stock/movimientos?location=${location.id}`}
                                                className="rounded-full border border-slate-200 px-3 py-1 text-xs font-semibold text-slate-600 hover:border-slate-900 hover:text-slate-900"
                                            >
                                                Historial
                                            </Link>
                                            {canManageLocations && (
                                                <button
                                                    type="button"
                                                    onClick={() => open({ kind: 'rename', location })}
                                                    className="rounded-full border border-slate-200 px-3 py-1 text-xs font-semibold text-slate-600 hover:border-slate-900 hover:text-slate-900"
                                                >
                                                    Renombrar
                                                </button>
                                            )}
                                            {canManageLocations && !location.is_primary && location.is_active && (
                                                <button
                                                    type="button"
                                                    onClick={() => open({ kind: 'deactivate', location })}
                                                    className="rounded-full border border-rose-200 px-3 py-1 text-xs font-semibold text-rose-600 hover:border-rose-500"
                                                >
                                                    Desactivar
                                                </button>
                                            )}
                                            {canManageLocations && !location.is_active && (
                                                <button
                                                    type="button"
                                                    onClick={() => open({ kind: 'reactivate', location })}
                                                    className="rounded-full border border-emerald-200 px-3 py-1 text-xs font-semibold text-emerald-700 hover:border-emerald-500"
                                                >
                                                    Reactivar
                                                </button>
                                            )}
                                        </div>
                                    </td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                )}
                {activeCount === 1 && canManageLocations && (
                    <p className="mt-4 text-sm text-slate-500">
                        Con una sola ubicación, Inventario y Caja funcionan como siempre. Creá un depósito para registrar entradas
                        ahí y trasladar al Local.
                    </p>
                )}
            </div>
            <Modal
                open={dialog !== null}
                onClose={() => setDialog(null)}
                title={
                    dialog?.kind === 'create'
                        ? 'Nueva ubicación'
                        : dialog?.kind === 'rename'
                          ? 'Renombrar ubicación'
                          : dialog?.kind === 'reactivate'
                            ? 'Reactivar ubicación'
                            : 'Desactivar ubicación'
                }
            >
                <div className="space-y-4">
                    {dialog?.kind === 'deactivate' ? (
                        <p className="text-sm text-slate-700">
                            «{dialog.location.name}» deja de aparecer en entradas, compras y traslados. Solo se puede desactivar con
                            todo su stock y sus reservas en 0. El historial se conserva y se puede
                            reactivar más tarde.
                        </p>
                    ) : dialog?.kind === 'reactivate' ? (
                        <p className="text-sm text-slate-700">
                            «{dialog.location.name}» vuelve a aparecer en entradas, compras y traslados, con el mismo nombre e
                            historial. No se mueve stock: si necesitás anular una compra que ingresó ahí, primero devolvé las
                            unidades con un traslado. Caja sigue vendiendo desde la ubicación principal.
                        </p>
                    ) : (
                        <label className="block text-sm font-medium text-slate-700">
                            Nombre *
                            <input
                                value={name}
                                onChange={(event) => setName(event.target.value)}
                                maxLength={120}
                                placeholder="Depósito"
                                className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm focus:border-slate-900 focus:outline-none"
                            />
                        </label>
                    )}
                    {dialog?.kind === 'rename' && dialog.location.is_primary && (
                        <p className="text-xs text-slate-500">Sigue siendo la ubicación principal: Caja vende desde acá.</p>
                    )}
                    {error && (
                        <p role="alert" className="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700">
                            {error}
                        </p>
                    )}
                    <div className="flex justify-end gap-3">
                        <button
                            type="button"
                            onClick={() => setDialog(null)}
                            className="rounded-full border border-slate-300 px-5 py-2 text-sm font-semibold text-slate-600 hover:border-slate-900 hover:text-slate-900"
                        >
                            Cancelar
                        </button>
                        <button
                            type="button"
                            onClick={submit}
                            disabled={pending}
                            className={`rounded-full px-5 py-2 text-sm font-semibold text-white disabled:opacity-60 ${
                                dialog?.kind === 'deactivate' ? 'bg-rose-600 hover:bg-rose-700' : 'bg-slate-900 hover:bg-slate-800'
                            }`}
                        >
                            {pending
                                ? 'Guardando...'
                                : dialog?.kind === 'deactivate'
                                  ? 'Desactivar'
                                  : dialog?.kind === 'reactivate'
                                    ? 'Reactivar'
                                    : 'Guardar'}
                        </button>
                    </div>
                </div>
            </Modal>
        </section>
    );
}
