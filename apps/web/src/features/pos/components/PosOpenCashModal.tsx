'use client';

/**
 * PosOpenCashModal
 *
 * Modal used to open a new POS cash session.
 * - Uses X-Employee-Token via usePosOpenCashSession hook.
 * - Handles 400 "already open" gracefully.
 * - Does NOT call admin cash API.
 */

import { FormEvent, useEffect, useMemo, useState } from 'react';
import { Modal } from '@/components/ui/modal';
import { ApiError } from '@/lib/api/client';
import { usePosCashRegisters, usePosOpenCashSession, usePosErrorHandler } from '@/features/pos/cash-hooks';

interface Props {
  open: boolean;
  onClose: () => void;
  onAlreadyOpen: () => void;
}

export function PosOpenCashModal({ open, onClose, onAlreadyOpen }: Props) {
  const mutation = usePosOpenCashSession();
  const handleError = usePosErrorHandler();
  const registersQuery = usePosCashRegisters(open);
  const registers = useMemo(() => registersQuery.data?.registers ?? [], [registersQuery.data]);

  const [amount, setAmount] = useState('0');
  const [error, setError] = useState('');
  const [registerId, setRegisterId] = useState('');

  // Una sola caja: el servidor la asigna igual; se muestra fija. Varias: hay que elegir.
  const singleRegister = registers.length === 1 ? registers[0] : null;
  const mustChoose = registers.length > 1;

  useEffect(() => {
    if (!open) setRegisterId('');
  }, [open]);

  const handleSubmit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    setError('');

    const numeric = Number(amount);
    if (Number.isNaN(numeric) || numeric < 0) {
      setError('Ingresá un importe válido (≥ 0).');
      return;
    }

    if (mustChoose && !registerId) {
      setError('Elegí la caja en la que vas a trabajar.');
      return;
    }

    try {
      await mutation.mutateAsync({
        opening_cash_amount: numeric.toFixed(2),
        ...(mustChoose ? { register_id: registerId } : {}),
      });
      setAmount('0');
      onClose();
    } catch (err) {
      if (err instanceof ApiError && err.status === 400) {
        const detail = (err.payload as { detail?: string } | undefined)?.detail ?? '';
        if (detail.toLowerCase().includes('sesión de caja abierta')) {
          // Already open — go fetch current instead of showing error
          onAlreadyOpen();
          onClose();
          return;
        }
      }
      setError(handleError(err));
    }
  };

  return (
    <Modal open={open} title="Abrir caja" onClose={onClose}>
      <form className="space-y-4" onSubmit={handleSubmit}>
        <p className="text-sm text-slate-500">
          Ingresá el efectivo inicial en caja. Podés dejarlo en&nbsp;
          <span className="font-medium">$ 0</span> si no tenés fondo inicial.
        </p>

        <label className="block text-sm text-slate-600">
          Efectivo inicial
          <input
            type="number"
            min="0"
            step="0.01"
            value={amount}
            onChange={(e) => setAmount(e.target.value)}
            className="mt-1 w-full rounded-xl border border-slate-200 px-4 py-2 text-base text-slate-900 focus:border-slate-400 focus:outline-none"
          />
        </label>

        {registersQuery.isLoading ? (
          <p className="text-sm text-slate-500">Cargando cajas…</p>
        ) : registersQuery.isError ? (
          <p className="text-sm text-rose-700">No pudimos cargar las cajas. Cerrá y volvé a intentar.</p>
        ) : mustChoose ? (
          <label className="block text-sm text-slate-600">
            Caja
            <select
              value={registerId}
              onChange={(e) => setRegisterId(e.target.value)}
              className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm text-slate-700"
            >
              <option value="">Elegí una caja…</option>
              {registers.map((register) => (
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
        ) : (
          <p className="text-sm text-slate-500">
            El negocio no tiene cajas configuradas: la sesión queda sin caja física.
          </p>
        )}

        {error && (
          <p className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-2 text-sm text-rose-700">
            {error}
          </p>
        )}

        <div className="flex justify-end gap-2 pt-2">
          <button
            type="button"
            onClick={onClose}
            className="rounded-xl border border-slate-200 px-4 py-2 text-sm text-slate-600 hover:bg-slate-50"
          >
            Cancelar
          </button>
          <button
            type="submit"
            disabled={mutation.isPending || registersQuery.isLoading || registersQuery.isError}
            className="rounded-xl bg-slate-900 px-5 py-2 text-sm font-semibold text-white disabled:opacity-60"
          >
            {mutation.isPending ? 'Abriendo…' : 'Abrir caja'}
          </button>
        </div>
      </form>
    </Modal>
  );
}
