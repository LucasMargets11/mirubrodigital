"use client";

import { FormEvent, useEffect, useMemo, useRef, useState } from 'react';

import { Modal } from '@/components/ui/modal';
import { ApiError } from '@/lib/api/client';

import { useCreateCashPayment } from '../hooks';
import { formatCurrency, getMethodLabel, getSaleBalanceValue, newPaymentMethodOptions, unavailableNewPaymentMethods } from '../utils';
import type { CashPaymentMethod, SalesWithBalance } from '../types';

/**
 * Estado de cada fila de cobro.
 * - draft: editable, todavía no enviada (o corregida después de un rechazo).
 * - uncertain: se envió y no se sabe si quedó registrada (respuesta perdida,
 *   corte de red, error del servidor). Se bloquea: clave y contenido quedan
 *   fijos hasta verificarla reenviando lo mismo con la misma clave.
 * - confirmed: el servidor la registró (201) o la reconoció (200 duplicate).
 * - rejected: el servidor la rechazó sin escribir (4xx): se puede corregir.
 * - conflict: 409, la clave ya pertenece a otro cobro. Requiere revisión: no
 *   se genera otra clave automáticamente.
 */
type RowStatus = 'draft' | 'uncertain' | 'confirmed' | 'rejected' | 'conflict';

type PaymentInput = {
    id: string;
    method: CashPaymentMethod;
    amount: string;
    reference: string;
    /** Clave de idempotencia del cobro (client_payment_id). */
    key: string;
    status: RowStatus;
    message?: string;
    /** Caja con la que se envió (para verificar el mismo envío). */
    sentSessionId?: string;
    sentAt?: string;
};

type CollectPaymentModalProps = {
    open: boolean;
    onClose: () => void;
    sale: SalesWithBalance | null;
    sessionId?: string;
    canManage: boolean;
};

// UUID v4 (el servidor valida client_payment_id como UUID). Sin
// crypto.randomUUID (contexto no seguro), se arma uno v4 equivalente.
const generateId = () => {
    if (typeof crypto !== 'undefined' && 'randomUUID' in crypto) {
        return crypto.randomUUID();
    }
    return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (char) => {
        const random = (Math.random() * 16) | 0;
        return (char === 'x' ? random : (random & 0x3) | 0x8).toString(16);
    });
};

const createPaymentInput = (overrides?: Partial<Pick<PaymentInput, 'method' | 'amount' | 'reference'>>): PaymentInput => ({
    id: generateId(),
    key: generateId(),
    status: 'draft',
    method: overrides?.method ?? 'cash',
    amount: overrides?.amount ?? '0',
    reference: overrides?.reference ?? '',
});

const LOCKED: RowStatus[] = ['uncertain', 'confirmed', 'conflict'];
const isLocked = (row: PaymentInput) => LOCKED.includes(row.status);
const isSendable = (row: PaymentInput) => (row.status === 'draft' || row.status === 'rejected') && Number(row.amount) > 0;

/** Clasifica el resultado de un envío fallido. */
export function classifyPaymentError(err: unknown): 'conflict' | 'rejected' | 'uncertain' {
    if (err instanceof ApiError) {
        if (err.status === 409) return 'conflict';
        if (err.status >= 500 || err.status === 408 || err.status === 0) return 'uncertain';
        if (err.status >= 400) return 'rejected';
    }
    // Error de red o respuesta perdida: el servidor pudo haberlo registrado.
    return 'uncertain';
}

// ── Persistencia local de cobros sin resolver ─────────────────────────────
// Un cobro incierto o en conflicto se guarda en este navegador por venta: si
// se cierra la ventana, al reabrirla vuelve para verificarlo. Se borra al
// confirmarse, al rechazarse sin escrituras o al descartarlo explícitamente.
type StoredAttempt = Pick<PaymentInput, 'key' | 'method' | 'amount' | 'reference' | 'status' | 'message' | 'sentSessionId' | 'sentAt'>;

export const unresolvedStorageKey = (saleId: string) => `mirubro:caja:cobro-sin-resolver:${saleId}`;

function readStoredAttempts(saleId: string): StoredAttempt[] {
    try {
        const raw = window.localStorage.getItem(unresolvedStorageKey(saleId));
        const parsed = raw ? JSON.parse(raw) : [];
        return Array.isArray(parsed) ? parsed : [];
    } catch {
        return [];
    }
}

function writeStoredAttempts(saleId: string, rows: PaymentInput[]) {
    const unresolved: StoredAttempt[] = rows
        .filter((row) => row.status === 'uncertain' || row.status === 'conflict')
        .map(({ key, method, amount, reference, status, message, sentSessionId, sentAt }) => ({
            key, method, amount, reference, status, message, sentSessionId, sentAt,
        }));
    try {
        if (unresolved.length) {
            window.localStorage.setItem(unresolvedStorageKey(saleId), JSON.stringify(unresolved));
        } else {
            window.localStorage.removeItem(unresolvedStorageKey(saleId));
        }
    } catch {
        // Sin almacenamiento (modo privado): la fila sigue visible mientras la
        // ventana esté abierta; al cerrar se advierte en pantalla.
    }
}

const UNCERTAIN_MESSAGE =
    'No sabemos si este cobro quedó registrado. Verificalo antes de modificarlo: se reenvía el mismo cobro y, si ya estaba registrado, no se duplica.';
const CONFLICT_MESSAGE =
    'Esta clave ya corresponde a otro cobro (otro medio o importe). Revisá los pagos de la venta antes de seguir; no se genera otra clave automáticamente.';

export function CollectPaymentModal({ open, onClose, sale, sessionId, canManage }: CollectPaymentModalProps) {
    const mutation = useCreateCashPayment();
    const [payments, setPayments] = useState<PaymentInput[]>([]);
    const [error, setError] = useState('');
    const [busy, setBusy] = useState(false);
    const lastMethodRef = useRef<CashPaymentMethod>('cash');
    const saleId = sale?.id;

    const serverBalance = sale ? Math.max(getSaleBalanceValue(sale), 0) : 0;
    const saleBalanceRef = useRef(serverBalance);
    saleBalanceRef.current = serverBalance;

    // Saldo visible: el de la venta menos lo confirmado en esta ventana (la
    // tabla se refresca aparte; esta venta puede ser una copia anterior).
    const confirmedTotal = useMemo(
        () => payments.filter((row) => row.status === 'confirmed').reduce((sum, row) => sum + Number(row.amount || 0), 0),
        [payments],
    );
    const saleBalance = Math.max(serverBalance - confirmedTotal, 0);

    const enteredTotal = useMemo(
        () => payments.filter((row) => row.status === 'draft' || row.status === 'rejected').reduce((sum, row) => sum + Number(row.amount || 0), 0),
        [payments],
    );
    const hasUnresolved = payments.some((row) => row.status === 'uncertain' || row.status === 'conflict');

    const isZeroTotal = enteredTotal <= 0.009;
    const isOverBalance = enteredTotal - saleBalance > 0.009;
    const disableSubmit = busy || mutation.isPending || !canManage || isZeroTotal || isOverBalance || hasUnresolved;
    const inlineWarning = isOverBalance ? 'Los pagos superan el saldo pendiente.' : '';
    const remainingAfterPayments = Math.max(saleBalance - enteredTotal, 0);
    const canCollectAll = saleBalance > 0 && !hasUnresolved;

    // Se inicializa al abrir (o al cambiar de venta), no cuando la venta se
    // refresca: un refresco no debe borrar filas enviadas ni inciertas.
    useEffect(() => {
        if (!open || !saleId) {
            setPayments([]);
            setError('');
            return;
        }
        const restored = readStoredAttempts(saleId).map<PaymentInput>((stored) => ({
            id: generateId(),
            ...stored,
            message: stored.status === 'conflict' ? CONFLICT_MESSAGE : UNCERTAIN_MESSAGE,
        }));
        if (restored.length) {
            // Un cobro sin resolver vuelve antes que cualquier cobro nuevo.
            setPayments(restored);
        } else {
            const balance = saleBalanceRef.current;
            setPayments([createPaymentInput({ method: lastMethodRef.current, amount: balance > 0 ? balance.toString() : '' })]);
        }
        setError('');
    }, [open, saleId]);

    if (!sale) {
        return null;
    }

    // Cada transición de estado se guarda en el acto (no en un efecto): si la
    // ventana se cierra en el mismo ciclo, lo guardado coincide con lo último
    // que se supo del cobro.
    const commit = (updater: (prev: PaymentInput[]) => PaymentInput[]) => {
        setPayments((prev) => {
            const next = updater(prev);
            writeStoredAttempts(sale.id, next);
            return next;
        });
    };

    const updateRow = (id: string, patch: Partial<PaymentInput>) => {
        commit((prev) => prev.map((row) => (row.id === id ? { ...row, ...patch } : row)));
    };

    const handleChange = (id: string, key: 'method' | 'amount' | 'reference', value: string) => {
        setPayments((prev) =>
            prev.map((row) => {
                if (row.id !== id || isLocked(row)) {
                    return row; // incierto, confirmado o en conflicto: no se edita
                }
                const next = { ...row, [key]: key === 'method' ? (value as CashPaymentMethod) : value };
                // Rechazo confirmado (sin escrituras): al corregir se arma un
                // envío nuevo con su propia clave.
                return row.status === 'rejected' ? { ...next, status: 'draft' as RowStatus, key: generateId(), message: undefined } : next;
            })
        );
    };

    const handleRemove = (id: string) => {
        setPayments((prev) => {
            const row = prev.find((entry) => entry.id === id);
            if (!row || isLocked(row) || prev.length === 1) return prev;
            return prev.filter((entry) => entry.id !== id);
        });
    };

    const handleDiscardConflict = (id: string) => {
        // Acción explícita después de revisar: quita el intento en conflicto.
        commit((prev) => prev.filter((entry) => entry.id !== id));
    };

    const handleAddRow = () => {
        setPayments((prev) => {
            const fallbackMethod = prev[prev.length - 1]?.method ?? lastMethodRef.current;
            return [...prev, createPaymentInput({ method: fallbackMethod, amount: '0' })];
        });
    };

    const handleCollectAll = () => {
        if (saleBalance <= 0 || hasUnresolved) {
            return;
        }
        setPayments((prev) => {
            const editable = prev.filter((row) => !isLocked(row));
            if (editable.length === 0) {
                return [...prev, createPaymentInput({ method: lastMethodRef.current, amount: saleBalance.toString() })];
            }
            const firstEditable = editable[0].id;
            return prev.map((row) => (isLocked(row) ? row : { ...row, amount: row.id === firstEditable ? saleBalance.toString() : '0' }));
        });
    };

    const handleCompleteRemaining = (id: string) => {
        setPayments((prev) => {
            const index = prev.findIndex((entry) => entry.id === id);
            if (index === -1 || isLocked(prev[index])) {
                return prev;
            }
            const previousSum = prev
                .slice(0, index)
                .filter((row) => row.status === 'draft' || row.status === 'rejected')
                .reduce((sum, entry) => sum + Number(entry.amount || 0), 0);
            const remaining = Math.max(saleBalance - previousSum, 0);
            return prev.map((entry, idx) => (idx === index ? { ...entry, amount: remaining.toString() } : entry));
        });
    };

    /** Envía una fila. Devuelve true si quedó registrada. */
    const send = async (row: PaymentInput, session: string): Promise<boolean> => {
        const sentAt = row.sentAt ?? new Date().toISOString();
        // Antes de esperar la respuesta: si se pierde, la fila ya figura como
        // incierta (y queda guardada) con su clave y su contenido.
        updateRow(row.id, { status: 'uncertain', sentSessionId: session, sentAt, message: UNCERTAIN_MESSAGE });
        try {
            await mutation.mutateAsync({
                sale_id: sale.id,
                session_id: session,
                method: row.method,
                amount: Number(row.amount),
                reference: row.reference,
                client_payment_id: row.key,
            });
            updateRow(row.id, { status: 'confirmed', message: undefined });
            return true;
        } catch (err) {
            const outcome = classifyPaymentError(err);
            if (outcome === 'conflict') {
                updateRow(row.id, { status: 'conflict', message: CONFLICT_MESSAGE });
            } else if (outcome === 'rejected') {
                updateRow(row.id, { status: 'rejected', message: (err as ApiError).message || 'El cobro fue rechazado.' });
            } else {
                updateRow(row.id, { status: 'uncertain', message: UNCERTAIN_MESSAGE });
            }
            return false;
        }
    };

    const handleVerify = async (row: PaymentInput) => {
        setError('');
        setBusy(true);
        try {
            // Mismo contenido, misma clave y la caja del envío original.
            await send(row, row.sentSessionId ?? sessionId ?? '');
        } finally {
            setBusy(false);
        }
    };

    const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
        event.preventDefault();
        setError('');

        if (!canManage) {
            setError('No tenés permiso para registrar cobros.');
            return;
        }
        if (!sessionId) {
            setError('Necesitás abrir la caja antes de cobrar.');
            return;
        }
        if (hasUnresolved) {
            setError('Hay un cobro sin verificar: resolvelo antes de registrar otro.');
            return;
        }
        const toSend = payments.filter(isSendable);
        if (toSend.length === 0 || isZeroTotal) {
            setError('Ingresá al menos un pago.');
            return;
        }
        if (isOverBalance) {
            setError('Los pagos superan el saldo pendiente.');
            return;
        }

        setBusy(true);
        let allConfirmed = true;
        try {
            for (const row of toSend) {
                const ok = await send(row, sessionId);
                if (!ok) {
                    allConfirmed = false;
                    break; // no se siguen enviando cobros mientras uno no esté resuelto
                }
            }
        } finally {
            setBusy(false);
        }
        if (allConfirmed) {
            lastMethodRef.current = toSend[0].method;
            onClose();
        }
    };

    const handleClose = () => {
        onClose();
    };

    return (
        <Modal open={open} title={`Cobrar venta #${sale.number}`} onClose={handleClose}>
            <form className="space-y-4" onSubmit={handleSubmit}>
                <div className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
                    <div className="rounded-2xl bg-slate-50 p-4 text-sm">
                        <p className="text-slate-500">Total venta</p>
                        <p className="text-xl font-semibold text-slate-900">{formatCurrency(sale.total)}</p>
                        <div className="mt-2 flex flex-wrap gap-4 text-xs uppercase tracking-wide text-slate-500">
                            <span>Pagado {formatCurrency(Number(sale.paid_total ?? '0') + confirmedTotal)}</span>
                            <span data-testid="collect-balance">Saldo {formatCurrency(saleBalance)}</span>
                        </div>
                    </div>
                    {canCollectAll ? (
                        <button
                            type="button"
                            onClick={handleCollectAll}
                            className="rounded-full border border-emerald-200 px-4 py-2 text-sm font-semibold text-emerald-700 hover:border-emerald-500 hover:text-emerald-900"
                        >
                            Cobrar todo
                        </button>
                    ) : null}
                </div>
                {payments.map((payment, index) => {
                    const locked = isLocked(payment);
                    const previousSum = payments
                        .slice(0, index)
                        .filter((row) => row.status === 'draft' || row.status === 'rejected')
                        .reduce((sum, entry) => sum + Number(entry.amount || 0), 0);
                    const remainingForSplit = Math.max(saleBalance - previousSum, 0);
                    const tone =
                        payment.status === 'confirmed'
                            ? 'border-emerald-200 bg-emerald-50'
                            : payment.status === 'uncertain' || payment.status === 'conflict'
                              ? 'border-amber-300 bg-amber-50'
                              : 'border-slate-100';

                    return (
                        <div key={payment.id} className={`rounded-2xl border p-4 ${tone}`} data-testid={`payment-row-${payment.status}`}>
                            <p className="text-xs font-semibold uppercase tracking-wide text-slate-400">
                                Pago {index + 1}
                                {payment.status === 'confirmed' ? ' · Registrado' : ''}
                                {payment.status === 'uncertain' ? ' · Sin verificar' : ''}
                                {payment.status === 'conflict' ? ' · Requiere revisión' : ''}
                            </p>
                            <div className="mt-3 grid gap-3 md:grid-cols-2">
                                <label className="block text-sm text-slate-600">
                                    Medio
                                    <select
                                        value={payment.method}
                                        disabled={locked}
                                        onChange={(event) => handleChange(payment.id, 'method', event.target.value as CashPaymentMethod)}
                                        className="mt-1 w-full rounded-2xl border border-slate-200 px-4 py-2 text-base text-slate-700 disabled:bg-slate-100"
                                    >
                                        {newPaymentMethodOptions.map((option) => (
                                            <option key={option.value} value={option.value}>
                                                {option.label}
                                            </option>
                                        ))}
                                        {unavailableNewPaymentMethods.has(payment.method) ? (
                                            // CAJA-1: una fila guardada de antes con «Cuenta corriente»
                                            // se muestra tal cual, sin convertirla; no se puede elegir.
                                            <option value={payment.method} disabled>
                                                {getMethodLabel(payment.method)} (no disponible)
                                            </option>
                                        ) : null}
                                    </select>
                                </label>
                                <label className="block text-sm text-slate-600">
                                    Monto
                                    <input
                                        type="number"
                                        min="0"
                                        step="0.01"
                                        value={payment.amount}
                                        disabled={locked}
                                        onChange={(event) => handleChange(payment.id, 'amount', event.target.value)}
                                        className="mt-1 w-full rounded-2xl border border-slate-200 px-4 py-2 text-base text-slate-700 disabled:bg-slate-100"
                                    />
                                </label>
                                <label className="md:col-span-2 block text-sm text-slate-600">
                                    Referencia
                                    <input
                                        type="text"
                                        value={payment.reference}
                                        disabled={locked}
                                        onChange={(event) => handleChange(payment.id, 'reference', event.target.value)}
                                        placeholder="# de comprobante, banco, etc."
                                        className="mt-1 w-full rounded-2xl border border-slate-200 px-4 py-2 text-base text-slate-700 disabled:bg-slate-100"
                                    />
                                </label>
                            </div>
                            {payment.message ? (
                                <p role="status" className={`mt-3 text-sm ${payment.status === 'rejected' ? 'text-rose-600' : 'text-amber-800'}`}>
                                    {payment.message}
                                </p>
                            ) : null}
                            {payment.status === 'uncertain' ? (
                                <div className="mt-3 space-y-1">
                                    <button
                                        type="button"
                                        onClick={() => handleVerify(payment)}
                                        disabled={busy || !canManage}
                                        className="rounded-full bg-amber-600 px-4 py-2 text-sm font-semibold text-white disabled:bg-slate-400"
                                    >
                                        {busy ? 'Verificando...' : 'Verificar cobro'}
                                    </button>
                                    <p className="text-xs text-amber-800">
                                        Si cerrás esta ventana, el cobro queda guardado en este equipo para verificarlo al volver a abrirla.
                                    </p>
                                </div>
                            ) : null}
                            {payment.status === 'conflict' ? (
                                <button
                                    type="button"
                                    onClick={() => handleDiscardConflict(payment.id)}
                                    className="mt-3 text-xs font-semibold text-amber-800 underline"
                                >
                                    Ya revisé los pagos: descartar este intento
                                </button>
                            ) : null}
                            {payments.length > 1 && !locked ? (
                                <button
                                    type="button"
                                    onClick={() => handleRemove(payment.id)}
                                    className="mt-3 text-xs font-semibold text-rose-600"
                                >
                                    Eliminar pago
                                </button>
                            ) : null}
                            {payments.length > 1 && index === payments.length - 1 && !locked ? (
                                <button
                                    type="button"
                                    onClick={() => handleCompleteRemaining(payment.id)}
                                    disabled={remainingForSplit <= 0}
                                    className="mt-2 text-xs font-semibold text-emerald-600 disabled:text-slate-400"
                                >
                                    Completar resto
                                </button>
                            ) : null}
                        </div>
                    );
                })}
                {!hasUnresolved ? (
                    <button
                        type="button"
                        onClick={handleAddRow}
                        className="text-sm font-semibold text-slate-600 hover:text-slate-900"
                    >
                        + Agregar pago
                    </button>
                ) : null}
                <div className="rounded-2xl bg-slate-50 p-4 text-sm">
                    <div className="flex items-center justify-between">
                        <span className="text-slate-500">Suma de pagos a registrar</span>
                        <span className="font-semibold text-slate-900">{formatCurrency(enteredTotal)}</span>
                    </div>
                    <div className="flex items-center justify-between">
                        <span className="text-slate-500">Saldo luego de cobrar</span>
                        <span className="font-semibold text-slate-900">{formatCurrency(remainingAfterPayments)}</span>
                    </div>
                </div>
                {inlineWarning ? <p className="text-sm text-rose-600">{inlineWarning}</p> : null}
                {hasUnresolved ? (
                    <p className="text-sm text-amber-800">Hay un cobro sin verificar: resolvelo antes de registrar otro.</p>
                ) : null}
                {error ? <p className="text-sm text-rose-600">{error}</p> : null}
                <div className="flex items-center justify-end gap-2 pt-2">
                    <button
                        type="button"
                        onClick={handleClose}
                        className="rounded-full border border-slate-200 px-4 py-2 text-sm font-semibold text-slate-600 hover:border-slate-900 hover:text-slate-900"
                    >
                        {hasUnresolved ? 'Cerrar (queda guardado)' : 'Cancelar'}
                    </button>
                    <button
                        type="submit"
                        disabled={disableSubmit}
                        className="rounded-full bg-slate-900 px-5 py-2 text-sm font-semibold text-white disabled:cursor-not-allowed disabled:bg-slate-400"
                    >
                        {busy || mutation.isPending ? 'Registrando...' : 'Registrar cobro'}
                    </button>
                </div>
            </form>
        </Modal>
    );
}
