"use client";

import { useState } from 'react';

import { Modal } from '@/components/ui/modal';
import { stockApiErrorText } from '@/features/gestion/stock-locations/format';

import {
    useCashRegisters,
    useCreateCashRegister,
    useDeactivateCashRegister,
    useReactivateCashRegister,
    useRenameCashRegister,
} from '../hooks';
import type { CashRegister } from '../types';

type RegistersAdminProps = {
    /** `manage_settings`: alta, renombrado, desactivación y reactivación. */
    canManage: boolean;
};

type Dialog =
    | { kind: 'create' }
    | { kind: 'rename'; register: CashRegister }
    | { kind: 'deactivate'; register: CashRegister };

const NAME_MAX_LENGTH = 128;

export function RegistersAdmin({ canManage }: RegistersAdminProps) {
    const registersQuery = useCashRegisters();
    const createRegister = useCreateCashRegister();
    const renameRegister = useRenameCashRegister();
    const deactivateRegister = useDeactivateCashRegister();
    const reactivateRegister = useReactivateCashRegister();

    const [dialog, setDialog] = useState<Dialog | null>(null);
    const [name, setName] = useState('');
    const [error, setError] = useState('');
    const [feedback, setFeedback] = useState('');
    const [rowError, setRowError] = useState('');

    const registers = registersQuery.data ?? [];

    function open(next: Dialog) {
        setDialog(next);
        setError('');
        setRowError('');
        setName(next.kind === 'rename' ? next.register.name : '');
    }

    async function submit() {
        if (!dialog) return;
        setError('');
        try {
            if (dialog.kind === 'create') {
                const created = await createRegister.mutateAsync(name);
                setFeedback(`Se creó «${created.name}». Ya se puede elegir al abrir caja en el POS y en Gestión.`);
            } else if (dialog.kind === 'rename') {
                const renamed = await renameRegister.mutateAsync({ id: dialog.register.id, name });
                setFeedback(`La caja ahora se llama «${renamed.name}». Sus sesiones y reportes se conservan.`);
            } else {
                const closed = await deactivateRegister.mutateAsync(dialog.register.id);
                setFeedback(`«${closed.name}» quedó desactivada. Sus cierres y pagos siguen en Reportes.`);
            }
            setDialog(null);
        } catch (err) {
            setError(stockApiErrorText(err, 'No pudimos guardar el cambio.'));
        }
    }

    async function reactivate(register: CashRegister) {
        setRowError('');
        try {
            const reactivated = await reactivateRegister.mutateAsync(register.id);
            setFeedback(`«${reactivated.name}» vuelve a ofrecerse al abrir caja.`);
        } catch (err) {
            setRowError(stockApiErrorText(err, 'No pudimos reactivar la caja.'));
        }
    }

    const pending = createRegister.isPending || renameRegister.isPending || deactivateRegister.isPending;

    return (
        <section className="space-y-6">
            <header className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
                <div>
                    <h2 className="text-2xl font-semibold text-slate-900">Cajas</h2>
                    <p className="text-sm text-slate-500">
                        Los puestos de cobro donde se abre y cierra caja. Elegir una caja no cambia de dónde sale la mercadería:
                        la venta descuenta siempre de la ubicación principal de Stock.
                    </p>
                </div>
                {canManage && (
                    <button
                        type="button"
                        onClick={() => open({ kind: 'create' })}
                        className="rounded-full bg-slate-900 px-5 py-2 text-sm font-semibold text-white hover:bg-slate-800"
                    >
                        Nueva caja
                    </button>
                )}
            </header>
            {feedback && (
                <p role="status" className="rounded-2xl border border-emerald-200 bg-emerald-50 px-4 py-2 text-sm text-emerald-700">
                    {feedback}
                </p>
            )}
            {rowError && (
                <p role="alert" className="rounded-2xl border border-rose-200 bg-rose-50 px-4 py-2 text-sm text-rose-700">
                    {rowError}
                </p>
            )}
            <div className="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
                {registersQuery.isLoading && <p className="text-sm text-slate-500">Cargando cajas...</p>}
                {registersQuery.isError && <p className="text-sm text-rose-600">No pudimos cargar las cajas.</p>}
                {!registersQuery.isLoading && !registersQuery.isError && (
                    <div className="overflow-x-auto">
                        <table className="min-w-full divide-y divide-slate-100 text-sm" data-testid="registers-table">
                            <thead>
                                <tr className="text-left text-xs uppercase tracking-wide text-slate-500">
                                    <th className="px-3 py-2">Nombre</th>
                                    <th className="px-3 py-2">Estado</th>
                                    <th className="px-3 py-2">Sesión</th>
                                    <th className="px-3 py-2" />
                                </tr>
                            </thead>
                            <tbody className="divide-y divide-slate-100">
                                {registers.length === 0 && (
                                    <tr>
                                        <td className="px-3 py-3 text-slate-500" colSpan={4}>
                                            Todavía no hay cajas. Sin cajas, el POS abre la sesión sin caja asignada. Con una sola, la
                                            usa sin preguntar; con varias, el cajero elige al abrir.
                                        </td>
                                    </tr>
                                )}
                                {registers.map((register) => (
                                    <tr key={register.id}>
                                        <td className="px-3 py-3 font-medium text-slate-900">{register.name}</td>
                                        <td className="px-3 py-3">
                                            <span
                                                className={`rounded-full px-3 py-1 text-xs font-semibold ${
                                                    register.is_active
                                                        ? 'bg-emerald-100 text-emerald-700'
                                                        : 'bg-slate-100 text-slate-500'
                                                }`}
                                            >
                                                {register.is_active ? 'Activa' : 'Desactivada'}
                                            </span>
                                        </td>
                                        <td className="px-3 py-3 text-slate-600">{register.in_use ? 'Abierta' : 'Sin sesión abierta'}</td>
                                        <td className="px-3 py-3 text-right">
                                            {canManage && (
                                                <div className="flex flex-wrap justify-end gap-2">
                                                    <button
                                                        type="button"
                                                        onClick={() => open({ kind: 'rename', register })}
                                                        className="rounded-full border border-slate-200 px-3 py-1 text-xs font-semibold text-slate-600 hover:border-slate-900 hover:text-slate-900"
                                                    >
                                                        Renombrar
                                                    </button>
                                                    {register.is_active ? (
                                                        <button
                                                            type="button"
                                                            onClick={() => open({ kind: 'deactivate', register })}
                                                            disabled={register.in_use}
                                                            title={register.in_use ? 'Cerrá la sesión abierta antes de desactivarla.' : undefined}
                                                            className="rounded-full border border-rose-200 px-3 py-1 text-xs font-semibold text-rose-600 hover:border-rose-500 disabled:cursor-not-allowed disabled:opacity-50"
                                                        >
                                                            Desactivar
                                                        </button>
                                                    ) : (
                                                        <button
                                                            type="button"
                                                            onClick={() => reactivate(register)}
                                                            disabled={reactivateRegister.isPending}
                                                            className="rounded-full border border-emerald-200 px-3 py-1 text-xs font-semibold text-emerald-700 hover:border-emerald-500 disabled:opacity-50"
                                                        >
                                                            Reactivar
                                                        </button>
                                                    )}
                                                </div>
                                            )}
                                        </td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                )}
            </div>
            <Modal
                open={dialog !== null}
                onClose={() => setDialog(null)}
                title={dialog?.kind === 'create' ? 'Nueva caja' : dialog?.kind === 'rename' ? 'Renombrar caja' : 'Desactivar caja'}
            >
                <div className="space-y-4">
                    {dialog?.kind === 'deactivate' ? (
                        <p className="text-sm text-slate-700">
                            «{dialog.register.name}» deja de ofrecerse al abrir caja en el POS y en Gestión. Solo se puede desactivar
                            sin una sesión abierta. Sus cierres, pagos y reportes se conservan, y podés reactivarla cuando quieras.
                        </p>
                    ) : (
                        <label className="block text-sm font-medium text-slate-700">
                            Nombre *
                            <input
                                value={name}
                                onChange={(event) => setName(event.target.value)}
                                maxLength={NAME_MAX_LENGTH}
                                placeholder="Caja mostrador"
                                className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm focus:border-slate-900 focus:outline-none"
                            />
                        </label>
                    )}
                    {dialog?.kind === 'rename' && (
                        <p className="text-xs text-slate-500">Cambia solo el nombre: las sesiones y los importes guardados no se modifican.</p>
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
                            {pending ? 'Guardando...' : dialog?.kind === 'deactivate' ? 'Desactivar' : 'Guardar'}
                        </button>
                    </div>
                </div>
            </Modal>
        </section>
    );
}
