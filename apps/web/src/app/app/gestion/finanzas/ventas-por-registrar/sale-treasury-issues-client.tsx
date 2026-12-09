"use client";

import { useState } from 'react';
import Link from 'next/link';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { AlertCircle, CheckCircle2, Loader2 } from 'lucide-react';

import { ApiError } from '@/lib/api/client';
import {
    listSaleTreasuryIssues,
    recoverSaleTreasuryIssue,
    type SaleTreasuryIssue,
} from '@/lib/api/treasury';
import { Button } from '@/components/ui/button';
import { Currency } from '../components/currency';
import { EmptyState } from '../components/empty-state';

type Filter = 'open' | 'resolved';

type Notice = { saleId: string; kind: 'ok' | 'error'; text: string };

function formatDate(value: string) {
    return new Date(value).toLocaleString('es-AR', { dateStyle: 'short', timeStyle: 'short' });
}

/**
 * T2.1: ventas cuyo cobro no se registró en Tesorería al crearlas porque
 * faltaba una cuenta válida para algún medio. «Registrar en Tesorería» vuelve
 * a intentar con las mismas líneas de pago, todo o nada; no cambia la venta,
 * los pagos, el stock ni la caja.
 */
export function SaleTreasuryIssuesClient({ canManage }: { canManage: boolean }) {
    const queryClient = useQueryClient();
    const [filter, setFilter] = useState<Filter>('open');
    const [notice, setNotice] = useState<Notice | null>(null);

    const { data, isLoading, isError } = useQuery({
        queryKey: ['treasury', 'sale-issues', filter],
        queryFn: () => listSaleTreasuryIssues(filter),
    });

    const recover = useMutation({
        mutationFn: (saleId: string) => recoverSaleTreasuryIssue(saleId),
        onSuccess: (issue) => {
            setNotice({
                saleId: issue.sale_id,
                kind: 'ok',
                text: issue.written
                    ? `Venta #${issue.sale_number} registrada en Tesorería (${issue.written} movimiento${issue.written === 1 ? '' : 's'}).`
                    : `Venta #${issue.sale_number} ya estaba registrada: no se agregó ningún movimiento.`,
            });
            queryClient.invalidateQueries({ queryKey: ['treasury'] });
        },
        onError: (error, saleId) => {
            const text =
                error instanceof ApiError && error.status === 409
                    ? `${error.message} No se registró ningún movimiento: corregí las cuentas en Ajustes y volvé a intentar.`
                    : error instanceof Error
                      ? error.message
                      : 'No se pudo registrar la venta.';
            setNotice({ saleId, kind: 'error', text });
            queryClient.invalidateQueries({ queryKey: ['treasury', 'sale-issues'] });
        },
    });

    return (
        <div className="space-y-4">
            <div className="rounded-xl border border-slate-200 bg-white p-4 text-sm text-slate-600">
                <p>
                    Ventas cobradas cuyo ingreso no se pudo registrar en Tesorería porque algún medio de pago no tenía una
                    cuenta válida. Corregí las cuentas en{' '}
                    <Link href="/app/gestion/finanzas/configuracion" className="font-medium text-slate-900 underline">
                        Ajustes
                    </Link>{' '}
                    y registralas acá. Se usan las líneas de pago originales: la venta, los pagos, el stock y la caja no
                    cambian.
                </p>
            </div>

            <div className="flex items-center gap-2" role="tablist" aria-label="Estado">
                {(['open', 'resolved'] as Filter[]).map((value) => (
                    <button
                        key={value}
                        type="button"
                        role="tab"
                        aria-selected={filter === value}
                        onClick={() => {
                            setFilter(value);
                            setNotice(null);
                        }}
                        className={`rounded-full px-3 py-1 text-sm ${filter === value ? 'bg-slate-900 text-white' : 'bg-slate-100 text-slate-700'}`}
                    >
                        {value === 'open' ? `Pendientes${data && filter === 'open' ? ` (${data.open_count})` : ''}` : 'Registradas'}
                    </button>
                ))}
            </div>

            {isLoading && (
                <div className="flex justify-center p-12">
                    <Loader2 className="h-8 w-8 animate-spin text-slate-400" />
                </div>
            )}

            {/* Una venta recuperada sale de «Pendientes» al refrescar: el aviso
                se muestra arriba cuando su fila ya no está en la lista. */}
            {notice && data && !data.results.some((issue) => issue.sale_id === notice.saleId) && (
                <p
                    role="status"
                    className={`rounded-xl border p-3 text-sm ${notice.kind === 'ok' ? 'border-emerald-200 bg-emerald-50 text-emerald-800' : 'border-red-200 bg-red-50 text-red-700'}`}
                >
                    {notice.text}
                </p>
            )}

            {isError && <p className="text-sm text-red-600">No pudimos cargar las ventas.</p>}

            {data && data.results.length === 0 && (
                <EmptyState
                    title={filter === 'open' ? 'No hay ventas por registrar' : 'Todavía no se recuperó ninguna venta'}
                    description={
                        filter === 'open'
                            ? 'Todas las ventas cobradas tienen su ingreso registrado en Tesorería.'
                            : 'Acá aparecen las ventas que se registraron después de corregir las cuentas.'
                    }
                />
            )}

            {data && data.results.length > 0 && (
                <ul className="space-y-3">
                    {data.results.map((issue) => (
                        <IssueRow
                            key={issue.sale_id}
                            issue={issue}
                            canManage={canManage}
                            pending={recover.isPending && recover.variables === issue.sale_id}
                            notice={notice?.saleId === issue.sale_id ? notice : null}
                            onRecover={() => {
                                setNotice(null);
                                recover.mutate(issue.sale_id);
                            }}
                        />
                    ))}
                </ul>
            )}
        </div>
    );
}

function IssueRow({
    issue,
    canManage,
    pending,
    notice,
    onRecover,
}: {
    issue: SaleTreasuryIssue;
    canManage: boolean;
    pending: boolean;
    notice: Notice | null;
    onRecover: () => void;
}) {
    const open = issue.resolved_at === null;
    const lastAttempt = issue.attempts[issue.attempts.length - 1];
    return (
        <li className="rounded-xl border border-slate-200 bg-white p-4">
            <div className="flex flex-wrap items-start justify-between gap-3">
                <div className="space-y-1">
                    <p className="font-medium text-slate-900">
                        <Link href={`/app/gestion/ventas/${issue.sale_id}`} className="hover:underline">
                            Venta #{issue.sale_number}
                        </Link>{' '}
                        · <Currency amount={issue.total} />
                        {issue.sale_status === 'cancelled' && <span className="ml-2 text-xs text-slate-500">(anulada)</span>}
                    </p>
                    <p className="text-sm text-slate-500">{formatDate(issue.sale_created_at)}</p>
                    <p className="text-sm text-slate-700">
                        {issue.payments.map((p) => `${p.method_label} $${p.amount}`).join(' + ')}
                    </p>
                    {open ? (
                        <>
                            <p className="flex items-center gap-1 text-sm text-amber-700">
                                <AlertCircle className="h-4 w-4" aria-hidden />
                                {issue.detail}
                                {issue.pending_to_register && Number(issue.pending_to_register) > 0
                                    ? ` Falta registrar $${issue.pending_to_register}.`
                                    : ''}
                            </p>
                            {issue.postings.length > 0 && (
                                <p className="text-xs text-slate-500">
                                    Ya registrado: {issue.postings.map((t) => `${t.account} $${t.amount}`).join(' · ')}.
                                    Al registrar solo se agregan los cobros pendientes.
                                </p>
                            )}
                        </>
                    ) : (
                        <p className="flex items-center gap-1 text-sm text-emerald-700">
                            <CheckCircle2 className="h-4 w-4" aria-hidden />
                            Registrada el {formatDate(issue.resolved_at as string)}
                            {issue.resolved_by ? ` por ${issue.resolved_by}` : ''}:{' '}
                            {issue.postings.map((t) => `${t.account} $${t.amount}`).join(' · ')}
                        </p>
                    )}
                    {lastAttempt && open && (
                        <p className="text-xs text-slate-500">
                            Último intento: {formatDate(lastAttempt.at)} por {lastAttempt.by || '—'} · sin movimientos
                        </p>
                    )}
                </div>
                {open && canManage && (
                    <Button type="button" onClick={onRecover} disabled={pending}>
                        {pending ? 'Registrando…' : 'Registrar en Tesorería'}
                    </Button>
                )}
            </div>
            {notice && (
                <p role="status" className={`mt-3 text-sm ${notice.kind === 'ok' ? 'text-emerald-700' : 'text-red-600'}`}>
                    {notice.text}
                </p>
            )}
        </li>
    );
}
