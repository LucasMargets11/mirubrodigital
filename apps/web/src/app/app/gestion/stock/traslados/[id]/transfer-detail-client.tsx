"use client";

import Link from 'next/link';

import { formatStockQty } from '@/features/gestion/stock-locations/format';
import { useStockTransfer } from '@/features/gestion/stock-locations/hooks';

export function TransferDetailClient({ id }: { id: string }) {
    const transferQuery = useStockTransfer(id);
    const transfer = transferQuery.data;

    return (
        <section className="space-y-6">
            <Link href="/app/gestion/stock/traslados" className="text-sm font-semibold text-slate-600 hover:text-slate-900">
                ← Volver a Traslados
            </Link>
            {transferQuery.isLoading && <p className="text-sm text-slate-500">Cargando traslado...</p>}
            {transferQuery.isError && <p className="text-sm text-rose-600">No encontramos ese traslado.</p>}
            {transfer && (
                <div className="rounded-2xl border border-slate-200 bg-white p-6 shadow-sm">
                    <h2 className="text-xl font-semibold text-slate-900">
                        {transfer.origin_location_name} → {transfer.destination_location_name}
                    </h2>
                    <dl className="mt-3 grid gap-2 text-sm text-slate-600 md:grid-cols-3">
                        <div>
                            <dt className="text-xs uppercase text-slate-400">Fecha</dt>
                            <dd>{new Date(transfer.created_at).toLocaleString('es-AR', { dateStyle: 'medium', timeStyle: 'short' })}</dd>
                        </div>
                        <div>
                            <dt className="text-xs uppercase text-slate-400">Usuario</dt>
                            <dd>{transfer.created_by_name ?? '—'}</dd>
                        </div>
                        <div>
                            <dt className="text-xs uppercase text-slate-400">Número</dt>
                            <dd className="font-mono text-xs">{transfer.id.slice(0, 8)}</dd>
                        </div>
                    </dl>
                    <table className="mt-6 min-w-full divide-y divide-slate-100 text-sm">
                        <thead>
                            <tr className="text-left text-xs uppercase tracking-wide text-slate-500">
                                <th className="px-3 py-2">Producto</th>
                                <th className="px-3 py-2 text-right">Cantidad</th>
                                <th className="px-3 py-2">Efecto</th>
                            </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100">
                            {transfer.lines.map((line) => (
                                <tr key={line.id}>
                                    <td className="px-3 py-3 font-medium text-slate-900">{line.product.name}</td>
                                    <td className="px-3 py-3 text-right font-semibold">{formatStockQty(line.quantity)}</td>
                                    <td className="px-3 py-3 text-slate-500">
                                        −{formatStockQty(line.quantity)} en {transfer.origin_location_name} · +{formatStockQty(line.quantity)} en{' '}
                                        {transfer.destination_location_name}
                                    </td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </div>
            )}
        </section>
    );
}
