"use client";

import { useMemo, useState } from 'react';
import Link from 'next/link';

import { Modal } from '@/components/ui/modal';
import { activeLocations, formatStockQty, locationLabel } from '@/features/gestion/stock-locations/format';
import { useStockLocations, useStockTransfers } from '@/features/gestion/stock-locations/hooks';
import type { StockTransfer } from '@/features/gestion/stock-locations/types';

import { TransferForm } from './transfer-form';

type TransfersClientProps = {
    /** `transfer_stock`. */
    canTransfer: boolean;
};

export function TransfersClient({ canTransfer }: TransfersClientProps) {
    const [locationId, setLocationId] = useState('');
    const [formOpen, setFormOpen] = useState(false);
    const [done, setDone] = useState<StockTransfer | null>(null);

    const locationsQuery = useStockLocations();
    const transfersQuery = useStockTransfers(locationId || undefined);
    const active = useMemo(() => activeLocations(locationsQuery.data), [locationsQuery.data]);
    const allLocations = locationsQuery.data ?? [];
    const canCreate = canTransfer && active.length >= 2;
    const transfers = transfersQuery.data ?? [];

    return (
        <section className="space-y-6">
            <header className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
                <div>
                    <h2 className="text-2xl font-semibold text-slate-900">Traslados</h2>
                    <p className="text-sm text-slate-500">Movimientos de mercadería entre ubicaciones del negocio.</p>
                </div>
                {canCreate && (
                    <button
                        type="button"
                        onClick={() => {
                            setDone(null);
                            setFormOpen(true);
                        }}
                        className="rounded-full bg-slate-900 px-5 py-2 text-sm font-semibold text-white hover:bg-slate-800"
                    >
                        Nuevo traslado
                    </button>
                )}
            </header>
            {canTransfer && active.length < 2 && !locationsQuery.isLoading && (
                <p className="rounded-2xl border border-slate-200 bg-white px-4 py-3 text-sm text-slate-600">
                    Para trasladar necesitás dos ubicaciones activas.{' '}
                    <Link href="/app/gestion/stock/ubicaciones" className="font-semibold text-slate-900 underline">
                        Crear un depósito
                    </Link>
                </p>
            )}
            {done && (
                <p role="status" className="rounded-2xl border border-emerald-200 bg-emerald-50 px-4 py-2 text-sm text-emerald-700">
                    Traslado confirmado de {done.origin_location_name} a {done.destination_location_name}.{' '}
                    <Link href={`/app/gestion/stock/traslados/${done.id}`} className="font-semibold underline">
                        Ver detalle
                    </Link>
                </p>
            )}
            <div className="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
                {allLocations.length > 1 && (
                    <div className="mb-4">
                        <select
                            value={locationId}
                            onChange={(event) => setLocationId(event.target.value)}
                            aria-label="Filtrar por ubicación"
                            className="rounded-xl border border-slate-200 px-4 py-2 text-sm text-slate-600 focus:border-slate-900 focus:outline-none"
                        >
                            <option value="">Todas las ubicaciones</option>
                            {allLocations.map((location) => (
                                <option key={location.id} value={location.id}>
                                    {locationLabel(location)}
                                </option>
                            ))}
                        </select>
                    </div>
                )}
                <div className="overflow-x-auto">
                    <table className="min-w-full divide-y divide-slate-100 text-sm" data-testid="transfers-table">
                        <thead>
                            <tr className="text-left text-xs uppercase tracking-wide text-slate-500">
                                <th className="px-3 py-2">Fecha</th>
                                <th className="px-3 py-2">Origen → destino</th>
                                <th className="px-3 py-2">Productos</th>
                                <th className="px-3 py-2">Usuario</th>
                                <th className="px-3 py-2" />
                            </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100">
                            {transfersQuery.isLoading && (
                                <tr>
                                    <td colSpan={5} className="px-3 py-6 text-center text-slate-500">
                                        Cargando traslados...
                                    </td>
                                </tr>
                            )}
                            {!transfersQuery.isLoading && transfers.length === 0 && (
                                <tr>
                                    <td colSpan={5} className="px-3 py-6 text-center text-slate-500">
                                        Todavía no hay traslados.
                                    </td>
                                </tr>
                            )}
                            {transfers.map((transfer) => (
                                <tr key={transfer.id}>
                                    <td className="px-3 py-3 text-slate-500">
                                        {new Date(transfer.created_at).toLocaleString('es-AR', { dateStyle: 'medium', timeStyle: 'short' })}
                                    </td>
                                    <td className="px-3 py-3 font-medium text-slate-900">
                                        {transfer.origin_location_name} → {transfer.destination_location_name}
                                    </td>
                                    <td className="px-3 py-3 text-slate-600">
                                        {transfer.lines.map((line) => `${line.product.name} × ${formatStockQty(line.quantity)}`).join(' · ')}
                                    </td>
                                    <td className="px-3 py-3 text-slate-500">{transfer.created_by_name ?? '—'}</td>
                                    <td className="px-3 py-3 text-right">
                                        <Link
                                            href={`/app/gestion/stock/traslados/${transfer.id}`}
                                            className="rounded-full border border-slate-200 px-3 py-1 text-xs font-semibold text-slate-600 hover:border-slate-900 hover:text-slate-900"
                                        >
                                            Ver
                                        </Link>
                                    </td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </div>
            </div>
            <Modal open={formOpen} onClose={() => setFormOpen(false)} title="Nuevo traslado">
                {formOpen && (
                    <TransferForm
                        locations={active}
                        onCancel={() => setFormOpen(false)}
                        onDone={(transfer) => {
                            setDone(transfer);
                            setFormOpen(false);
                        }}
                    />
                )}
            </Modal>
        </section>
    );
}
