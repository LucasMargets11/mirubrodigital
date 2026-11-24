"use client";

import { FormEvent, useMemo, useState } from 'react';

import { Modal } from '@/components/ui/modal';
import { stockApiErrorText } from '@/features/gestion/stock-locations/format';

import { useCashRegisters, useOpenCashSession } from '../hooks';
import { formatCurrency } from '../utils';
import type { CashRegister } from '../types';

type OpenCashModalProps = {
    open: boolean;
    onClose: () => void;
    canManage: boolean;
};

export function OpenCashModal({ open, onClose, canManage }: OpenCashModalProps) {
    const mutation = useOpenCashSession();
    const registersQuery = useCashRegisters(open);
    const registers = registersQuery.data ?? [];

    const [selectedRegister, setSelectedRegister] = useState<string>('');
    const [openingAmount, setOpeningAmount] = useState<string>('0');
    const [openedByName, setOpenedByName] = useState<string>('');
    const [error, setError] = useState<string>('');

    const activeRegisters: CashRegister[] = useMemo(() => registers.filter((register) => register.is_active), [registers]);
    // Misma regla que el POS, resuelta en el servidor: 0 activas → sin caja;
    // 1 → esa (no hace falta mandarla); varias → hay que elegir.
    const singleRegister = activeRegisters.length === 1 ? activeRegisters[0] : null;
    const mustChoose = activeRegisters.length > 1;

    const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
        event.preventDefault();
        setError('');

        if (!canManage) {
            setError('Tu rol no puede abrir la caja.');
            return;
        }

        const amountValue = Number(openingAmount || 0);
        if (Number.isNaN(amountValue) || amountValue < 0) {
            setError('Ingresá un importe válido.');
            return;
        }

        if (mustChoose && !selectedRegister) {
            setError('Elegí la caja en la que vas a trabajar.');
            return;
        }

        try {
            await mutation.mutateAsync({
                ...(mustChoose ? { register_id: selectedRegister } : {}),
                opening_cash_amount: amountValue,
                // El servidor no acepta null: sin nombre, el campo se omite.
                ...(openedByName.trim() ? { opened_by_name: openedByName.trim() } : {}),
            });
            setOpeningAmount('0');
            setSelectedRegister('');
            setOpenedByName('');
            onClose();
        } catch (err) {
            setError(stockApiErrorText(err, 'No pudimos abrir la caja.'));
        }
    };

    return (
        <Modal open={open} title="Abrir caja" onClose={onClose}>
            <form className="space-y-4" onSubmit={handleSubmit}>
                {registersQuery.isError ? (
                    <p className="rounded-2xl border border-rose-200 bg-rose-50 px-4 py-2 text-sm text-rose-700">
                        No pudimos cargar las cajas disponibles.
                    </p>
                ) : null}
                {registersQuery.isLoading ? (
                    <p className="text-sm text-slate-500">Cargando cajas…</p>
                ) : mustChoose ? (
                    <label className="block text-sm text-slate-600">
                        Caja
                        <select
                            className="mt-1 w-full rounded-2xl border border-slate-200 px-4 py-2 text-base text-slate-700"
                            value={selectedRegister}
                            onChange={(event) => setSelectedRegister(event.target.value)}
                        >
                            <option value="">Elegí una caja…</option>
                            {activeRegisters.map((register) => (
                                <option key={register.id} value={register.id} disabled={register.in_use}>
                                    {register.in_use ? `${register.name} (en uso)` : register.name}
                                </option>
                            ))}
                        </select>
                    </label>
                ) : singleRegister ? (
                    <p className="text-sm text-slate-600">
                        Caja: <span className="font-medium">{singleRegister.name}</span>
                        {singleRegister.in_use ? ' (en uso por otra sesión)' : ''}
                    </p>
                ) : registersQuery.isError ? null : (
                    <p className="text-sm text-slate-500">
                        El negocio no tiene cajas configuradas: la sesión queda sin caja física.
                    </p>
                )}
                <label className="block text-sm text-slate-600">
                    ¿Quién abre la caja?
                    <input
                        type="text"
                        value={openedByName}
                        onChange={(event) => setOpenedByName(event.target.value)}
                        maxLength={120}
                        placeholder="Ej: Ana (supervisora)"
                        className="mt-1 w-full rounded-2xl border border-slate-200 px-4 py-2 text-base text-slate-700"
                    />
                    <span className="text-xs text-slate-400">Lo mostraremos en el cierre para identificar a la persona.</span>
                </label>
                <label className="block text-sm text-slate-600">
                    Saldo inicial
                    <input
                        type="number"
                        min="0"
                        step="0.01"
                        value={openingAmount}
                        onChange={(event) => setOpeningAmount(event.target.value)}
                        className="mt-1 w-full rounded-2xl border border-slate-200 px-4 py-2 text-base text-slate-700"
                    />
                    <span className="text-xs text-slate-400">Sugerencia: {formatCurrency(openingAmount)}</span>
                </label>
                {error ? <p className="text-sm text-rose-600">{error}</p> : null}
                <div className="flex items-center justify-end gap-2 pt-2">
                    <button
                        type="button"
                        onClick={onClose}
                        className="rounded-full border border-slate-200 px-4 py-2 text-sm font-semibold text-slate-600 hover:border-slate-900 hover:text-slate-900"
                    >
                        Cancelar
                    </button>
                    <button
                        type="submit"
                        disabled={mutation.isPending || !canManage}
                        className="rounded-full bg-slate-900 px-5 py-2 text-sm font-semibold text-white disabled:cursor-not-allowed disabled:bg-slate-400"
                    >
                        {mutation.isPending ? 'Guardando...' : 'Abrir caja'}
                    </button>
                </div>
            </form>
        </Modal>
    );
}
