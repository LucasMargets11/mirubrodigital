'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import { ownerAccessApi } from '@/lib/api/owner-access';
import type { MemberCapability, MemberOverride, MemberPermissions, UserAccount } from '@/types/owner-access';

/** Mensaje legible de un error de la API (ApiError usa `detail` del servidor). */
function messageOf(err: unknown, fallback: string): string {
    return err instanceof Error && err.message ? err.message : fallback;
}

interface MemberPermissionsModalProps {
    isOpen: boolean;
    onClose: () => void;
    user: UserAccount;
}

const CHOICES: { value: MemberOverride; label: string }[] = [
    { value: null, label: 'Según el rol' },
    { value: true, label: 'Permitir' },
    { value: false, label: 'Quitar' },
];

/** Resultado al guardar: el ajuste reemplaza al rol; el plan nunca deja conceder lo que no incluye. */
export function previewEffective(cap: MemberCapability, value: MemberOverride): boolean {
    if (value === true) return cap.plan_allows;
    if (value === false) return false;
    return cap.role_default;
}

function choiceKey(value: MemberOverride): string {
    return value === null ? 'role' : value ? 'allow' : 'deny';
}

export function MemberPermissionsModal({ isOpen, onClose, user }: MemberPermissionsModalProps) {
    const [data, setData] = useState<MemberPermissions | null>(null);
    const [draft, setDraft] = useState<Record<string, MemberOverride>>({});
    const [isLoading, setIsLoading] = useState(true);
    const [isSaving, setIsSaving] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [saved, setSaved] = useState(false);

    const load = useCallback(async () => {
        setIsLoading(true);
        setError(null);
        try {
            const response = await ownerAccessApi.getMemberPermissions(user.id);
            setData(response);
            setDraft(Object.fromEntries(response.capabilities.map((cap) => [cap.code, cap.override])));
        } catch (err) {
            setError(messageOf(err, 'No se pudieron cargar los permisos'));
        } finally {
            setIsLoading(false);
        }
    }, [user.id]);

    useEffect(() => {
        if (isOpen) void load();
    }, [isOpen, load]);

    const modules = useMemo(() => {
        const grouped = new Map<string, MemberCapability[]>();
        for (const cap of data?.capabilities ?? []) {
            grouped.set(cap.module, [...(grouped.get(cap.module) ?? []), cap]);
        }
        return Array.from(grouped.entries());
    }, [data]);

    const changed = useMemo(
        () => (data?.capabilities ?? []).filter((cap) => draft[cap.code] !== cap.override).map((cap) => cap.code),
        [data, draft],
    );

    if (!isOpen) return null;

    const handleSave = async () => {
        setIsSaving(true);
        setError(null);
        setSaved(false);
        try {
            const response = await ownerAccessApi.updateMemberPermissions(user.id, draft);
            setData(response);
            setDraft(Object.fromEntries(response.capabilities.map((cap) => [cap.code, cap.override])));
            setSaved(true);
        } catch (err) {
            setError(messageOf(err, 'No se pudieron guardar los permisos'));
        } finally {
            setIsSaving(false);
        }
    };

    const editable = !!data?.customizable;

    return (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4">
            <div
                role="dialog"
                aria-labelledby="member-permissions-title"
                className="flex max-h-[90vh] w-full max-w-3xl flex-col rounded-xl bg-white shadow-2xl"
            >
                <div className="border-b border-slate-200 px-6 py-4">
                    <h2 id="member-permissions-title" className="text-lg font-semibold text-slate-900">
                        Permisos de {data?.person ?? user.full_name}
                    </h2>
                    <p className="mt-1 text-xs text-slate-500">
                        Rol base: <strong>{data?.role_display ?? user.role_display}</strong>. Cada permiso puede quedar
                        «Según el rol», «Permitir» o «Quitar». Solo afecta a esta persona en este negocio: no cambia el
                        rol ni a otras personas.
                    </p>
                </div>

                <div className="flex-1 space-y-4 overflow-y-auto px-6 py-4">
                    {isLoading && <p className="text-sm text-slate-500">Cargando permisos…</p>}

                    {data && !data.customizable && (
                        <div className="rounded-lg border border-slate-200 bg-slate-50 p-3 text-sm text-slate-700">
                            Los permisos de este rol no se personalizan por persona.
                        </div>
                    )}

                    {data && data.status !== 'active' && (
                        <div className="rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800">
                            Esta persona está suspendida y no puede entrar: hoy no tiene ningún permiso efectivo.
                            Podés preparar sus permisos ahora; «Al reactivar» muestra lo que va a tener cuando la
                            habilites.
                        </div>
                    )}

                    {data && data.role_inherent_powers.length > 0 && (
                        <section
                            aria-label="Facultades propias del rol"
                            className="rounded-lg border border-indigo-200 bg-indigo-50 p-3 text-sm text-indigo-900"
                        >
                            <h3 className="font-semibold">
                                Facultades propias del rol {data.role_display}: «Quitar» no las revoca
                            </h3>
                            <p className="mt-1 text-xs">
                                El mapa de abajo no las incluye. Las da el rol: para sacarlas hay que cambiar el rol de
                                la persona.
                            </p>
                            <ul className="mt-2 list-disc space-y-1 pl-5 text-xs">
                                {data.role_inherent_powers.map((power) => (
                                    <li key={power.code} data-testid={`inherent-${power.code}`}>
                                        <strong>{power.title}.</strong> {power.description}
                                    </li>
                                ))}
                            </ul>
                        </section>
                    )}

                    {modules.map(([module, caps]) => (
                        <section key={module} aria-label={module}>
                            <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-slate-500">{module}</h3>
                            <ul className="divide-y divide-slate-100 rounded-lg border border-slate-200">
                                {caps.map((cap) => {
                                    const value = draft[cap.code] ?? null;
                                    const isChanged = value !== cap.override;
                                    // Una cobertura vigente concede aunque el ajuste lo quite.
                                    const suspended = data?.status !== 'active';
                                    const coverageActive = !suspended && cap.coverable && cap.effective && !previewEffective(cap, cap.override);
                                    // Suspendida: el efectivo de hoy es «no» en todo; se muestra el que tendrá al reactivarla.
                                    const effective = suspended
                                        ? previewEffective(cap, value)
                                        : isChanged ? previewEffective(cap, value) || coverageActive : cap.effective;
                                    const effectiveLabel = suspended ? 'Al reactivar' : 'Efectivo';
                                    return (
                                        <li key={cap.code} data-testid={`perm-${cap.code}`} className="px-3 py-2">
                                            <div className="flex flex-wrap items-center justify-between gap-2">
                                                <div className="min-w-0">
                                                    <p className="text-sm font-medium text-slate-900">{cap.title}</p>
                                                    <p className="text-xs text-slate-500">
                                                        {cap.description} · El rol {cap.role_default ? 'lo permite' : 'no lo permite'}
                                                    </p>
                                                </div>
                                                <div className="flex items-center gap-3">
                                                    <div role="radiogroup" aria-label={`Ajuste de ${cap.title}`} className="flex rounded-lg border border-slate-300 text-xs">
                                                        {CHOICES.map((choice) => {
                                                            const selected = value === choice.value;
                                                            return (
                                                                <button
                                                                    key={choiceKey(choice.value)}
                                                                    type="button"
                                                                    role="radio"
                                                                    aria-checked={selected}
                                                                    disabled={!editable || isSaving}
                                                                    onClick={() => {
                                                                        setSaved(false);
                                                                        setDraft((prev) => ({ ...prev, [cap.code]: choice.value }));
                                                                    }}
                                                                    className={`px-2.5 py-1 first:rounded-l-lg last:rounded-r-lg disabled:cursor-not-allowed ${
                                                                        selected
                                                                            ? choice.value === false
                                                                                ? 'bg-red-600 text-white'
                                                                                : choice.value === true
                                                                                    ? 'bg-green-600 text-white'
                                                                                    : 'bg-slate-700 text-white'
                                                                            : 'text-slate-600 hover:bg-slate-50'
                                                                    }`}
                                                                >
                                                                    {choice.label}
                                                                </button>
                                                            );
                                                        })}
                                                    </div>
                                                    <span
                                                        data-testid={`effective-${cap.code}`}
                                                        className={`w-28 text-right text-xs font-medium ${effective ? 'text-green-700' : 'text-slate-500'}`}
                                                    >
                                                        {effectiveLabel}: {effective ? 'sí' : 'no'}
                                                        {isChanged && <span className="block font-normal text-slate-400">al guardar</span>}
                                                    </span>
                                                </div>
                                            </div>
                                            {cap.plan_block_reason && (
                                                <p className="mt-1 text-xs text-amber-700">{cap.plan_block_reason}</p>
                                            )}
                                            {coverageActive && (
                                                <p className="mt-1 text-xs text-blue-700">Permitido ahora por una cobertura de Caja vigente.</p>
                                            )}
                                        </li>
                                    );
                                })}
                            </ul>
                        </section>
                    ))}

                    {error && (
                        <div role="alert" className="rounded-lg border border-red-200 bg-red-50 p-3">
                            <p className="text-sm text-red-800">{error}</p>
                        </div>
                    )}
                    {saved && !error && (
                        <div role="status" className="rounded-lg border border-green-200 bg-green-50 p-3 text-sm text-green-800">
                            Permisos guardados.
                        </div>
                    )}
                </div>

                <div className="flex items-center justify-between gap-3 border-t border-slate-200 px-6 py-4">
                    <span className="text-xs text-slate-500">
                        {changed.length > 0 ? `${changed.length} cambio(s) sin guardar` : 'Sin cambios pendientes'}
                    </span>
                    <div className="flex gap-3">
                        <button
                            onClick={onClose}
                            disabled={isSaving}
                            className="rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-700 transition-colors hover:bg-slate-50"
                        >
                            Cerrar
                        </button>
                        <button
                            onClick={handleSave}
                            disabled={!editable || isSaving || changed.length === 0}
                            className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white transition-colors hover:bg-blue-700 disabled:opacity-50"
                        >
                            {isSaving ? 'Guardando…' : 'Guardar permisos'}
                        </button>
                    </div>
                </div>
            </div>
        </div>
    );
}
