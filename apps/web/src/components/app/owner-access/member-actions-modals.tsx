'use client';

import { useState } from 'react';
import { ownerAccessApi } from '@/lib/api/owner-access';
import type { RoleChangeEffect, RoleChangePreview, UserAccount } from '@/types/owner-access';

/* ─── Change Role Modal ─── */
interface ChangeRoleModalProps {
    isOpen: boolean;
    onClose: () => void;
    user: UserAccount;
}

const ROLE_OPTIONS: { value: string; label: string }[] = [
    { value: 'admin', label: 'Admin' },
    { value: 'manager', label: 'Manager / Encargado' },
    { value: 'cashier', label: 'Cashier / Caja' },
    { value: 'staff', label: 'Staff / Empleado' },
    { value: 'viewer', label: 'Solo lectura' },
    { value: 'kitchen', label: 'Cocina' },
    { value: 'salon', label: 'Salon / Toma pedidos' },
    { value: 'analyst', label: 'Analyst' },
];

const EFFECT_LABELS: Record<RoleChangeEffect, string> = {
    sigue_aplicando: 'Sigue aplicando con el rol nuevo',
    coincide_con_el_rol: 'El rol nuevo ya da lo mismo (queda guardado)',
    sin_efecto_por_plan: 'Sin efecto: el plan no incluye el módulo',
    sin_efecto_con_este_rol: 'Sin efecto con este rol: queda guardado y vuelve a aplicarse si regresa a un rol personalizable',
};

/** ApiError (status + payload) con el 409 de confirmación pendiente. */
function previewFrom(err: unknown): RoleChangePreview | null {
    const apiError = err as { status?: number; payload?: unknown } | null;
    if (!apiError || apiError.status !== 409) return null;
    const payload = apiError.payload as { code?: string; preview?: RoleChangePreview } | undefined;
    return payload?.code === 'member_adjustments_confirmation_required' && payload.preview ? payload.preview : null;
}

export function ChangeRoleModal({ isOpen, onClose, user }: ChangeRoleModalProps) {
    const [role, setRole] = useState(user.role);
    const [isLoading, setIsLoading] = useState(false);
    const [error, setError] = useState<string | null>(null);
    // Efecto previsto que devuelve el servidor cuando la persona tiene ajustes o coberturas.
    const [preview, setPreview] = useState<RoleChangePreview | null>(null);
    const [confirmed, setConfirmed] = useState(false);

    if (!isOpen) return null;

    const hasAdjustments = Boolean(user.permissions_customized || user.active_coverage_until);
    const needsConfirmation = preview !== null && preview.new_role === role;

    const handleSubmit = async () => {
        if (role === user.role) { onClose(); return; }
        if (needsConfirmation && !confirmed) return;
        setIsLoading(true);
        setError(null);
        try {
            await ownerAccessApi.changeRole(user.id, role, needsConfirmation && confirmed);
            onClose();
        } catch (err: any) {
            const received = previewFrom(err);
            if (received) {
                setPreview(received);
                setConfirmed(false);
            } else {
                setError(err.message || 'Error al cambiar rol');
            }
        } finally {
            setIsLoading(false);
        }
    };

    return (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4">
            <div role="dialog" aria-labelledby="change-role-title" className="flex max-h-[90vh] w-full max-w-lg flex-col rounded-xl bg-white shadow-2xl">
                <div className="border-b border-slate-200 px-6 py-4">
                    <h2 id="change-role-title" className="text-lg font-semibold text-slate-900">Cambiar Rol</h2>
                </div>
                <div className="flex-1 space-y-4 overflow-y-auto px-6 py-4">
                    <p className="text-sm text-slate-600">
                        Cambiar el rol de <strong>{user.full_name}</strong>
                    </p>
                    <select
                        aria-label="Rol nuevo"
                        value={role}
                        onChange={(e) => { setRole(e.target.value); setConfirmed(false); }}
                        className="block w-full rounded-lg border border-slate-300 px-3 py-2 text-sm shadow-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
                    >
                        {ROLE_OPTIONS.map((opt) => (
                            <option key={opt.value} value={opt.value}>{opt.label}</option>
                        ))}
                    </select>
                    {hasAdjustments && !needsConfirmation && (
                        <div className="rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800">
                            Esta persona tiene ajustes individuales o coberturas de Caja. <strong>Se conservan</strong> al
                            cambiar el rol: antes de aplicarlo vas a ver el efecto previsto y confirmarlo.
                        </div>
                    )}
                    {needsConfirmation && preview && (
                        <section aria-label="Efecto previsto" className="space-y-3 rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900">
                            <p>
                                Los ajustes individuales y las coberturas <strong>se conservan</strong>: no se borran al
                                cambiar el rol. Efecto previsto con el rol nuevo:
                            </p>
                            {preview.overrides.length > 0 && (
                                <ul className="space-y-1 text-xs">
                                    {preview.overrides.map((o) => (
                                        <li key={`${o.service}-${o.code}`} data-testid={`role-preview-${o.code}`}>
                                            <strong>{o.title}</strong>: {o.value ? 'Permitir' : 'Quitar'} · el rol nuevo{' '}
                                            {o.role_default_new ? 'lo permite' : 'no lo permite'} → {EFFECT_LABELS[o.effect]}
                                        </li>
                                    ))}
                                </ul>
                            )}
                            {preview.coverages.length > 0 && (
                                <ul className="space-y-1 text-xs">
                                    {preview.coverages.map((c) => (
                                        <li key={c.id} data-testid={`role-preview-coverage-${c.id}`}>
                                            Cobertura <strong>{c.title}</strong> ({c.state === 'active' ? 'vigente' : 'programada'}) hasta{' '}
                                            {new Date(c.ends_at).toLocaleString('es-AR')} → {EFFECT_LABELS[c.effect]}
                                        </li>
                                    ))}
                                </ul>
                            )}
                            <p className="text-xs">Para quitarlos, editalos desde «Permisos» o «Caja» antes o después del cambio.</p>
                            <label className="flex items-start gap-2 text-xs font-medium">
                                <input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />
                                Entiendo que los ajustes y coberturas se conservan con el rol nuevo.
                            </label>
                        </section>
                    )}
                    {error && (
                        <div className="rounded-lg border border-red-200 bg-red-50 p-3">
                            <p className="text-sm text-red-800">{error}</p>
                        </div>
                    )}
                </div>
                <div className="border-t border-slate-200 px-6 py-4 flex justify-end gap-3">
                    <button onClick={onClose} className="rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 transition-colors" disabled={isLoading}>
                        Cancelar
                    </button>
                    <button
                        onClick={handleSubmit}
                        disabled={isLoading || role === user.role || (needsConfirmation && !confirmed)}
                        className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50 transition-colors"
                    >
                        {isLoading ? 'Guardando...' : needsConfirmation ? 'Cambiar rol y conservar ajustes' : 'Guardar'}
                    </button>
                </div>
            </div>
        </div>
    );
}

/* ─── Confirm Action Modal (suspend / remove) ─── */
interface ConfirmActionModalProps {
    isOpen: boolean;
    onClose: () => void;
    user: UserAccount;
    action: 'suspend' | 'remove';
}

export function ConfirmActionModal({ isOpen, onClose, user, action }: ConfirmActionModalProps) {
    const [isLoading, setIsLoading] = useState(false);
    const [error, setError] = useState<string | null>(null);

    if (!isOpen) return null;

    const isSuspended = user.membership_status === 'suspended';
    const title = action === 'remove'
        ? 'Eliminar Usuario'
        : isSuspended ? 'Reactivar Usuario' : 'Suspender Usuario';
    const description = action === 'remove'
        ? `¿Estás seguro de que deseas eliminar a "${user.full_name}" del negocio? Esta acción no se puede deshacer.`
        : isSuspended
            ? `¿Deseas reactivar el acceso de "${user.full_name}"?`
            : `¿Deseas suspender el acceso de "${user.full_name}"? Podrás reactivarlo después.`;
    const buttonLabel = action === 'remove'
        ? 'Eliminar'
        : isSuspended ? 'Reactivar' : 'Suspender';
    const buttonColor = action === 'remove'
        ? 'bg-red-600 hover:bg-red-700'
        : isSuspended ? 'bg-green-600 hover:bg-green-700' : 'bg-amber-600 hover:bg-amber-700';

    const handleConfirm = async () => {
        setIsLoading(true);
        setError(null);
        try {
            if (action === 'remove') {
                await ownerAccessApi.removeMember(user.id);
            } else {
                await ownerAccessApi.suspendMember(user.id);
            }
            onClose();
        } catch (err: any) {
            setError(err.message || 'Error al realizar la acción');
        } finally {
            setIsLoading(false);
        }
    };

    return (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4">
            <div className="max-w-md w-full rounded-xl bg-white shadow-2xl">
                <div className="border-b border-slate-200 px-6 py-4">
                    <h2 className="text-lg font-semibold text-slate-900">{title}</h2>
                </div>
                <div className="px-6 py-4 space-y-4">
                    <p className="text-sm text-slate-600">{description}</p>
                    {error && (
                        <div className="rounded-lg border border-red-200 bg-red-50 p-3">
                            <p className="text-sm text-red-800">{error}</p>
                        </div>
                    )}
                </div>
                <div className="border-t border-slate-200 px-6 py-4 flex justify-end gap-3">
                    <button onClick={onClose} className="rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 transition-colors" disabled={isLoading}>
                        Cancelar
                    </button>
                    <button onClick={handleConfirm} disabled={isLoading} className={`rounded-lg px-4 py-2 text-sm font-medium text-white disabled:opacity-50 transition-colors ${buttonColor}`}>
                        {isLoading ? 'Procesando...' : buttonLabel}
                    </button>
                </div>
            </div>
        </div>
    );
}
