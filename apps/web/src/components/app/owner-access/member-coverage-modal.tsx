'use client';

import { useCallback, useEffect, useState } from 'react';
import { ownerAccessApi } from '@/lib/api/owner-access';
import type { CoverageState, MemberCoverage, MemberCoveragesResponse, UserAccount } from '@/types/owner-access';

/** Mensaje legible de un error de la API (ApiError usa `detail` del servidor). */
function messageOf(err: unknown, fallback: string): string {
    return err instanceof Error && err.message ? err.message : fallback;
}

interface MemberCoverageModalProps {
    isOpen: boolean;
    onClose: () => void;
    user: UserAccount;
}

const PERMISSION_LABELS: Record<string, string> = {
    view_cash: 'Ver Caja',
    manage_cash: 'Operar Caja (abrir, cerrar, movimientos)',
};

const STATE_LABELS: Record<CoverageState, { label: string; className: string }> = {
    active: { label: 'Vigente', className: 'border-green-200 bg-green-50 text-green-700' },
    scheduled: { label: 'Programada', className: 'border-blue-200 bg-blue-50 text-blue-700' },
    expired: { label: 'Vencida', className: 'border-slate-200 bg-slate-50 text-slate-600' },
    revoked: { label: 'Revocada', className: 'border-red-200 bg-red-50 text-red-700' },
};

function formatDate(value: string | null): string {
    if (!value) return '—';
    return new Date(value).toLocaleString('es-AR', {
        day: '2-digit',
        month: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
    });
}

/** `datetime-local` → ISO con zona (UTC). Vacío → undefined. */
export function localInputToIso(value: string): string | undefined {
    if (!value) return undefined;
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? undefined : date.toISOString();
}

export function MemberCoverageModal({ isOpen, onClose, user }: MemberCoverageModalProps) {
    const [data, setData] = useState<MemberCoveragesResponse | null>(null);
    const [isLoading, setIsLoading] = useState(true);
    const [isSubmitting, setIsSubmitting] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [selected, setSelected] = useState<string[]>(['view_cash', 'manage_cash']);
    const [startsAt, setStartsAt] = useState('');
    const [endsAt, setEndsAt] = useState('');
    const [reason, setReason] = useState('');
    const [confirmRevoke, setConfirmRevoke] = useState<MemberCoverage | null>(null);

    const load = useCallback(async () => {
        setIsLoading(true);
        try {
            setData(await ownerAccessApi.getMemberCoverages(user.id));
        } catch (err) {
            setError(messageOf(err, 'No se pudieron cargar las coberturas'));
        } finally {
            setIsLoading(false);
        }
    }, [user.id]);

    useEffect(() => {
        if (isOpen) void load();
    }, [isOpen, load]);

    if (!isOpen) return null;

    const canGrant = !!data?.enabled;
    const endsIso = localInputToIso(endsAt);
    const formValid = canGrant && selected.length > 0 && !!endsIso && reason.trim().length > 0;

    const handleGrant = async (e: React.FormEvent) => {
        e.preventDefault();
        if (!formValid || !endsIso) return;
        setIsSubmitting(true);
        setError(null);
        try {
            // Una cobertura por permiso: misma ventana y motivo.
            for (const permission of selected) {
                await ownerAccessApi.createMemberCoverage(user.id, {
                    permission,
                    ends_at: endsIso,
                    reason: reason.trim(),
                    ...(localInputToIso(startsAt) ? { starts_at: localInputToIso(startsAt) } : {}),
                });
            }
            setReason('');
            setEndsAt('');
            setStartsAt('');
        } catch (err) {
            setError(messageOf(err, 'No se pudo otorgar la cobertura'));
        } finally {
            setIsSubmitting(false);
            await load();
        }
    };

    const handleRevoke = async (coverage: MemberCoverage) => {
        setIsSubmitting(true);
        setError(null);
        try {
            await ownerAccessApi.revokeMemberCoverage(user.id, coverage.id);
        } catch (err) {
            setError(messageOf(err, 'No se pudo revocar la cobertura'));
        } finally {
            setConfirmRevoke(null);
            setIsSubmitting(false);
            await load();
        }
    };

    return (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4">
            <div
                role="dialog"
                aria-labelledby="member-coverage-title"
                className="flex max-h-[90vh] w-full max-w-3xl flex-col rounded-xl bg-white shadow-2xl"
            >
                <div className="border-b border-slate-200 px-6 py-4">
                    <h2 id="member-coverage-title" className="text-lg font-semibold text-slate-900">
                        Cobertura de Caja — {data?.person ?? user.full_name}
                    </h2>
                    <p className="mt-1 text-xs text-slate-500">
                        Permiso temporal para cubrir la Caja. Vence solo al terminar el período y se puede revocar en
                        cualquier momento. No cambia el rol ni los permisos permanentes.
                    </p>
                </div>

                <div className="flex-1 space-y-5 overflow-y-auto px-6 py-4">
                    {isLoading && <p className="text-sm text-slate-500">Cargando coberturas…</p>}

                    {data && !data.enabled && (
                        <div role="note" className="rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800">
                            <p className="font-medium">No se pueden otorgar coberturas.</p>
                            <p className="mt-1">{data.disabled_reason}</p>
                        </div>
                    )}

                    {data && (
                        <form onSubmit={handleGrant} className="space-y-3 rounded-lg border border-slate-200 p-4">
                            <fieldset disabled={!canGrant || isSubmitting} className="space-y-3 disabled:opacity-60">
                                <legend className="text-sm font-medium text-slate-900">Otorgar cobertura</legend>
                                <div className="flex flex-wrap gap-4">
                                    {data.coverable.map((code) => (
                                        <label key={code} className="flex items-center gap-2 text-sm text-slate-700">
                                            <input
                                                type="checkbox"
                                                checked={selected.includes(code)}
                                                onChange={(e) =>
                                                    setSelected((prev) =>
                                                        e.target.checked ? [...prev, code] : prev.filter((c) => c !== code),
                                                    )
                                                }
                                                className="h-4 w-4 rounded border-slate-300"
                                            />
                                            {PERMISSION_LABELS[code] ?? code}
                                        </label>
                                    ))}
                                </div>
                                <div className="grid grid-cols-2 gap-3">
                                    <label className="text-sm text-slate-700">
                                        Desde <span className="text-xs text-slate-400">(vacío = ahora)</span>
                                        <input
                                            type="datetime-local"
                                            value={startsAt}
                                            onChange={(e) => setStartsAt(e.target.value)}
                                            className="mt-1 block w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
                                        />
                                    </label>
                                    <label className="text-sm text-slate-700">
                                        Hasta <span className="text-red-500">*</span>
                                        <input
                                            type="datetime-local"
                                            value={endsAt}
                                            onChange={(e) => setEndsAt(e.target.value)}
                                            className="mt-1 block w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
                                            required
                                        />
                                    </label>
                                </div>
                                {data.max_hours !== null && (
                                    <p className="text-xs text-slate-500">Duración máxima: {data.max_hours} h.</p>
                                )}
                                <label className="block text-sm text-slate-700">
                                    Motivo <span className="text-red-500">*</span>
                                    <input
                                        type="text"
                                        value={reason}
                                        maxLength={255}
                                        onChange={(e) => setReason(e.target.value)}
                                        placeholder="Ej.: cubre la Caja por ausencia de administración"
                                        className="mt-1 block w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
                                        required
                                    />
                                </label>
                                <div className="flex justify-end">
                                    <button
                                        type="submit"
                                        disabled={!formValid || isSubmitting}
                                        className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
                                    >
                                        {isSubmitting ? 'Guardando…' : 'Otorgar cobertura'}
                                    </button>
                                </div>
                            </fieldset>
                        </form>
                    )}

                    {error && (
                        <div role="alert" className="rounded-lg border border-red-200 bg-red-50 p-3">
                            <p className="text-sm text-red-800">{error}</p>
                        </div>
                    )}

                    {data && (
                        <div className="overflow-x-auto rounded-lg border border-slate-200">
                            <table className="min-w-full divide-y divide-slate-200 text-sm">
                                <thead className="bg-slate-50 text-xs uppercase tracking-wide text-slate-500">
                                    <tr>
                                        <th className="px-3 py-2 text-left">Persona</th>
                                        <th className="px-3 py-2 text-left">Permiso</th>
                                        <th className="px-3 py-2 text-left">Inicio</th>
                                        <th className="px-3 py-2 text-left">Fin</th>
                                        <th className="px-3 py-2 text-left">Motivo</th>
                                        <th className="px-3 py-2 text-left">Estado</th>
                                        <th className="px-3 py-2 text-right">Acción</th>
                                    </tr>
                                </thead>
                                <tbody className="divide-y divide-slate-100">
                                    {data.coverages.length === 0 && (
                                        <tr>
                                            <td colSpan={7} className="px-3 py-4 text-center text-slate-500">
                                                Sin coberturas registradas.
                                            </td>
                                        </tr>
                                    )}
                                    {data.coverages.map((coverage) => {
                                        const state = STATE_LABELS[coverage.state];
                                        const revocable = coverage.state === 'active' || coverage.state === 'scheduled';
                                        return (
                                            <tr key={coverage.id} data-testid={`coverage-${coverage.id}`}>
                                                <td className="px-3 py-2">{coverage.person ?? '—'}</td>
                                                <td className="px-3 py-2">{PERMISSION_LABELS[coverage.permission] ?? coverage.permission}</td>
                                                <td className="px-3 py-2">{formatDate(coverage.starts_at)}</td>
                                                <td className="px-3 py-2">{formatDate(coverage.ends_at)}</td>
                                                <td className="px-3 py-2">
                                                    {coverage.reason}
                                                    {coverage.created_by_name && (
                                                        <span className="block text-xs text-slate-400">Otorgó: {coverage.created_by_name}</span>
                                                    )}
                                                </td>
                                                <td className="px-3 py-2">
                                                    <span className={`inline-flex rounded-full border px-2 py-0.5 text-xs font-medium ${state.className}`}>
                                                        {state.label}
                                                    </span>
                                                    {coverage.revoked_at && (
                                                        <span className="block text-xs text-slate-400">
                                                            {formatDate(coverage.revoked_at)}
                                                            {coverage.revoked_by_name ? ` · ${coverage.revoked_by_name}` : ''}
                                                        </span>
                                                    )}
                                                </td>
                                                <td className="px-3 py-2 text-right">
                                                    {revocable && (
                                                        <button
                                                            onClick={() => setConfirmRevoke(coverage)}
                                                            disabled={isSubmitting}
                                                            className="rounded-lg px-2.5 py-1 text-xs font-medium text-red-700 hover:bg-red-50"
                                                        >
                                                            Revocar
                                                        </button>
                                                    )}
                                                </td>
                                            </tr>
                                        );
                                    })}
                                </tbody>
                            </table>
                        </div>
                    )}

                    {confirmRevoke && (
                        <div role="alertdialog" className="rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-800">
                            <p>
                                ¿Revocar «{PERMISSION_LABELS[confirmRevoke.permission] ?? confirmRevoke.permission}» ahora? La
                                persona pierde el permiso de inmediato.
                            </p>
                            <div className="mt-2 flex justify-end gap-2">
                                <button
                                    onClick={() => setConfirmRevoke(null)}
                                    className="rounded-lg border border-slate-300 bg-white px-3 py-1 text-xs"
                                >
                                    Cancelar
                                </button>
                                <button
                                    onClick={() => handleRevoke(confirmRevoke)}
                                    disabled={isSubmitting}
                                    className="rounded-lg bg-red-600 px-3 py-1 text-xs font-medium text-white"
                                >
                                    Revocar ahora
                                </button>
                            </div>
                        </div>
                    )}
                </div>

                <div className="flex justify-end border-t border-slate-200 px-6 py-4">
                    <button
                        onClick={onClose}
                        className="rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
                    >
                        Cerrar
                    </button>
                </div>
            </div>
        </div>
    );
}
