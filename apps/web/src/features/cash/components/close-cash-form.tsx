"use client";

import { FormEvent, useEffect, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';

import { ApiError } from '@/lib/api/client';

import { useCloseCashSession } from '../hooks';
import { formatCurrency, toNumber } from '../utils';
import type { CashSession } from '../types';

type CloseCashFormProps = {
    session: CashSession | null | undefined;
    canManage: boolean;
};

type PendingSnapshot = { count: number; total: string };

function pendingChangedMessage(payload: unknown): string | null {
    const data = payload as { code?: string; pending_sales_count?: string | number; pending_sales_total?: string } | undefined;
    if (data?.code !== 'PENDING_SALES_CHANGED') {
        return null;
    }
    const count = Number(data.pending_sales_count ?? 0);
    const total = formatCurrency(toNumber(data.pending_sales_total ?? '0'));
    return `Las ventas pendientes cambiaron (ahora ${count} por ${total}). No se cobró nada ni se cerró la caja: revisá y volvé a decidir.`;
}

export function CloseCashForm({ session, canManage }: CloseCashFormProps) {
    const router = useRouter();
    const mutation = useCloseCashSession();
    const [countedCash, setCountedCash] = useState('');
    const [note, setNote] = useState('');
    const [error, setError] = useState('');
    const [success, setSuccess] = useState('');
    // CAJA-1: cobrar pendientes al cerrar es siempre una decisión explícita.
    // Empieza desmarcado y vuelve a desmarcarse si cambian las ventas
    // pendientes (otra venta o un cobro desde otra pantalla): la confirmación
    // vale solo para la cantidad y el importe que el usuario vio.
    const [collectPending, setCollectPending] = useState(false);
    const [confirming, setConfirming] = useState<PendingSnapshot | null>(null);
    const timeoutRef = useRef<NodeJS.Timeout | null>(null);

    const pendingCount = session?.totals?.pending_sales_count ?? 0;
    const pendingTotal = String(session?.totals?.pending_sales_total ?? '0');
    const hasPending = pendingCount > 0;

    useEffect(() => {
        setError('');
        setSuccess('');
    }, [session?.id]);

    useEffect(() => {
        setCollectPending(false);
        setConfirming(null);
    }, [session?.id, pendingCount, pendingTotal]);

    useEffect(() => {
        return () => {
            if (timeoutRef.current) {
                clearTimeout(timeoutRef.current);
            }
        };
    }, []);

    if (!session) {
        return (
            <div className="rounded-3xl border border-dashed border-slate-300 bg-white p-6 text-sm text-slate-500">
                Necesitás tener una caja abierta para registrar el cierre.
            </div>
        );
    }

    const totals = session.totals;
    const willCollect = collectPending && hasPending;
    const pendingTotalValue = toNumber(pendingTotal);
    const baseExpectedCash = toNumber(totals?.cash_expected_total ?? session.expected_cash_total ?? '0');
    // Si se cobran las pendientes, el servidor las registra en efectivo antes de
    // calcular el esperado: la pantalla muestra el mismo número.
    const expectedCash = willCollect ? baseExpectedCash + pendingTotalValue : baseExpectedCash;
    const totalCollected = toNumber(totals?.payments_total ?? '0');
    const countedValue = toNumber(countedCash || 0);
    const difference = countedValue - expectedCash;
    const salesLabel = pendingCount === 1 ? '1 venta' : `${pendingCount} ventas`;

    const submitClose = async (snapshot: PendingSnapshot | null) => {
        try {
            const response = await mutation.mutateAsync({
                sessionId: session.id,
                payload: snapshot
                    ? {
                        closing_cash_counted: countedValue,
                        note,
                        collect_pending_sales: true,
                        confirmed_pending_count: snapshot.count,
                        confirmed_pending_total: snapshot.total,
                    }
                    : { closing_cash_counted: countedValue, note },
            });
            const summary = response.collection_summary;
            const successMessage = summary && summary.collected_count > 0
                ? `Cierre realizado. Cobros registrados en efectivo: ${summary.collected_count} (${formatCurrency(summary.total_collected)}).`
                : 'Cierre realizado. Las ventas pendientes siguen pendientes.';
            setConfirming(null);
            setSuccess(hasPending || summary ? successMessage : 'Cierre realizado.');
            setError(summary && summary.errors.length ? summary.errors.join(' · ') : '');
            setCountedCash('');
            setNote('');
            if (timeoutRef.current) {
                clearTimeout(timeoutRef.current);
            }
            timeoutRef.current = setTimeout(() => {
                router.push('/app/operacion/caja');
            }, 1200);
        } catch (err) {
            const apiError = err as ApiError;
            setConfirming(null);
            const changed = pendingChangedMessage(apiError?.payload);
            if (changed) {
                setCollectPending(false);
                setError(changed);
                return;
            }
            setError(apiError.message ?? 'No pudimos cerrar la caja.');
        }
    };

    const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
        event.preventDefault();
        setError('');
        setSuccess('');

        if (!canManage) {
            setError('Tu rol no puede cerrar la caja.');
            return;
        }

        if (countedValue < 0) {
            setError('Ingresá un monto mayor o igual a cero.');
            return;
        }

        if (willCollect) {
            // Primer paso: mostrar exactamente qué se registrará y pedir confirmación.
            setConfirming({ count: pendingCount, total: pendingTotalValue.toFixed(2) });
            return;
        }
        await submitClose(null);
    };

    return (
        <form onSubmit={handleSubmit} className="space-y-4 rounded-3xl border border-slate-200 bg-white p-6 shadow-sm">
            <header>
                <p className="text-xs font-semibold uppercase tracking-wide text-slate-400">Cierre</p>
                <h3 className="text-xl font-semibold text-slate-900">Arqueo y cierre de caja</h3>
            </header>
            <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-4">
                <div className="rounded-2xl bg-slate-50 p-4">
                    <p className="text-xs uppercase tracking-wide text-slate-400">Efectivo esperado</p>
                    <p className="text-2xl font-semibold text-slate-900">{formatCurrency(expectedCash)}</p>
                    <p className="text-xs text-slate-500">
                        {willCollect
                            ? `Incluye ${formatCurrency(pendingTotalValue)} de ventas pendientes que registrarás como cobradas en efectivo.`
                            : 'Saldo inicial + cobros en efectivo + movimientos.'}
                    </p>
                </div>
                <div className="rounded-2xl bg-slate-50 p-4">
                    <p className="text-xs uppercase tracking-wide text-slate-400">Total cobrado</p>
                    <p className="text-2xl font-semibold text-slate-900">{formatCurrency(totalCollected)}</p>
                    <p className="text-xs text-slate-500">Incluye todos los medios registrados.</p>
                </div>
                <div className="rounded-2xl bg-slate-50 p-4">
                    <p className="text-xs uppercase tracking-wide text-slate-400">Contado</p>
                    <p className="text-2xl font-semibold text-slate-900">{formatCurrency(countedValue)}</p>
                    <p className="text-xs text-slate-500">Ingresá el efectivo real.</p>
                </div>
                <div className="rounded-2xl bg-slate-50 p-4">
                    <p className="text-xs uppercase tracking-wide text-slate-400">Diferencia</p>
                    <p className={`text-2xl font-semibold ${difference === 0 ? 'text-slate-900' : difference > 0 ? 'text-emerald-600' : 'text-rose-600'}`}>
                        {formatCurrency(difference)}
                    </p>
                    <p className="text-xs text-slate-500">Se registrará en el cierre.</p>
                </div>
            </div>
            <label className="block text-sm text-slate-600">
                Efectivo contado
                <input
                    type="number"
                    min="0"
                    step="0.01"
                    value={countedCash}
                    disabled={Boolean(confirming)}
                    onChange={(event) => setCountedCash(event.target.value)}
                    className="mt-1 w-full rounded-2xl border border-slate-200 px-4 py-2 text-base text-slate-700"
                    required
                />
            </label>
            <label className="block text-sm text-slate-600">
                Nota
                <textarea
                    value={note}
                    disabled={Boolean(confirming)}
                    onChange={(event) => setNote(event.target.value)}
                    placeholder="Explicá diferencias, retiros, etc."
                    className="mt-1 w-full rounded-2xl border border-slate-200 px-4 py-2 text-base text-slate-700"
                    rows={4}
                />
            </label>
            <div className="rounded-2xl border border-slate-200 bg-slate-50 px-4 py-3 text-sm text-slate-700">
                <label className="flex items-start gap-3">
                    <input
                        type="checkbox"
                        className="mt-1 h-5 w-5 rounded border-slate-300"
                        checked={willCollect}
                        disabled={!canManage || !hasPending || mutation.isPending || Boolean(confirming)}
                        onChange={(event) => setCollectPending(event.target.checked)}
                    />
                    <div>
                        <p className="font-semibold">Cobrar ventas pendientes al cerrar</p>
                        <p className="text-xs text-slate-500">
                            {hasPending
                                ? `Pendientes: ${salesLabel} — ${formatCurrency(pendingTotalValue)}. Si no lo marcás, la deuda queda pendiente.`
                                : 'No hay ventas pendientes en esta sesión.'}
                        </p>
                    </div>
                </label>
                {willCollect && !confirming ? (
                    <p className="mt-3 rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800" role="note">
                        Se registrará el saldo de {salesLabel} como cobrado en <strong>efectivo</strong>, por{' '}
                        <strong>{formatCurrency(pendingTotalValue)}</strong>. Marcalo solo si ese dinero está en la caja.
                    </p>
                ) : null}
            </div>
            {confirming ? (
                <div className="space-y-3 rounded-2xl border border-amber-300 bg-amber-50 px-4 py-3 text-sm text-amber-900" role="alertdialog" aria-label="Confirmar cobro de pendientes">
                    <p className="font-semibold">Confirmá el cobro antes de cerrar</p>
                    <p>
                        {confirming.count === 1 ? 'Se registrará ' : 'Se registrarán '}
                        <strong>{confirming.count === 1 ? '1 cobro' : `${confirming.count} cobros`}</strong> en{' '}
                        <strong>efectivo</strong> por <strong>{formatCurrency(toNumber(confirming.total))}</strong>, uno por cada venta pendiente,
                        y luego se cerrará la caja.
                    </p>
                    <p>
                        Estás confirmando que <strong>recibiste ese dinero</strong>. Si no lo recibiste, volvé y desmarcá la opción: la deuda queda pendiente.
                    </p>
                    <div className="flex flex-wrap items-center justify-end gap-2">
                        <button
                            type="button"
                            onClick={() => setConfirming(null)}
                            disabled={mutation.isPending}
                            className="rounded-full border border-amber-300 bg-white px-4 py-2 text-sm font-semibold text-amber-900 disabled:opacity-60"
                        >
                            Volver
                        </button>
                        <button
                            type="button"
                            onClick={() => submitClose(confirming)}
                            disabled={mutation.isPending}
                            className="rounded-full bg-amber-700 px-4 py-2 text-sm font-semibold text-white disabled:bg-amber-400"
                        >
                            {mutation.isPending ? 'Cerrando...' : `Recibí ${formatCurrency(toNumber(confirming.total))}: cobrar y cerrar`}
                        </button>
                    </div>
                </div>
            ) : null}
            {error ? (
                <p className="rounded-2xl border border-rose-200 bg-rose-50 px-4 py-2 text-sm text-rose-700">{error}</p>
            ) : null}
            {success ? (
                <p className="rounded-2xl border border-emerald-200 bg-emerald-50 px-4 py-2 text-sm text-emerald-700">{success}</p>
            ) : null}
            {!confirming ? (
                <div className="flex items-center justify-end">
                    <button
                        type="submit"
                        disabled={mutation.isPending || !canManage}
                        className="rounded-full bg-slate-900 px-5 py-2 text-sm font-semibold text-white disabled:cursor-not-allowed disabled:bg-slate-400"
                    >
                        {mutation.isPending ? 'Cerrando...' : willCollect ? 'Revisar cobro y cerrar' : 'Cerrar caja'}
                    </button>
                </div>
            ) : null}
        </form>
    );
}
