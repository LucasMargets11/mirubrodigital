"use client";

import { useCallback, useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';

import { getReportFilterOptions } from '@/features/reports/api';
import {
    todayDateString,
    dateOffsetFromToday,
    startOfCurrentMonthDateString,
    currentMonthRange,
    previousMonthRange,
} from '@/lib/dates';

export type ReportsFiltersValue = {
    preset: string;
    from: string;
    to: string;
    groupBy?: 'day' | 'week' | 'month';
    status?: string;
    paymentMethod?: string;
    method?: string;
    /** `user:<id>` (usuario de Gestión) o `employee:<uuid>` (empleado POS). */
    operator?: string;
    /** UUID de la caja física, o `none` = sin caja registrada. */
    registerId?: string;
    query?: string;
};

/** Valor del selector «Caja» para sesiones sin caja física. */
export const NO_REGISTER_VALUE = 'none';

/**
 * Traduce el selector «Operador» a los parámetros del servidor. Los ids de
 * usuario de Gestión y de empleado POS son de modelos distintos: nunca se
 * mandan en el mismo parámetro.
 */
export function operatorQueryParams(operator?: string): { user_id?: string; employee_id?: string } {
    if (!operator) return {};
    const [kind, id] = operator.split(':', 2);
    if (!id) return {};
    if (kind === 'user') return { user_id: id };
    if (kind === 'employee') return { employee_id: id };
    return {};
}

export type StatusOption = {
    value: string;
    label: string;
};

type ReportsFiltersProps = {
    value: ReportsFiltersValue;
    onChange: (value: ReportsFiltersValue) => void;
    showGroupBy?: boolean;
    showStatus?: boolean;
    statusOptions?: StatusOption[];
    showPaymentMethod?: boolean;
    showMethod?: boolean;
    showUser?: boolean;
    /** Qué significa el operador en este reporte (p. ej. «Registró el cobro»). */
    operatorLabel?: string;
    showRegister?: boolean;
    showSearch?: boolean;
    searchPlaceholder?: string;
};

const presetDefinitions: Array<{
    key: string;
    label: string;
    getRange: () => { from: string; to: string };
}> = [
        {
            key: 'today',
            label: 'Hoy',
            getRange: () => {
                const today = todayDateString();
                return { from: today, to: today };
            },
        },
        {
            key: 'yesterday',
            label: 'Ayer',
            getRange: () => {
                const yesterday = dateOffsetFromToday(-1);
                return { from: yesterday, to: yesterday };
            },
        },
        {
            key: 'last7',
            label: '7 días',
            getRange: () => {
                return { from: dateOffsetFromToday(-6), to: todayDateString() };
            },
        },
        {
            key: 'last30',
            label: '30 días',
            getRange: () => {
                return { from: dateOffsetFromToday(-29), to: todayDateString() };
            },
        },
        {
            key: 'mtd',
            label: 'Mes actual',
            getRange: () => currentMonthRange(),
        },
        {
            key: 'last_month',
            label: 'Mes anterior',
            getRange: () => previousMonthRange(),
        },
    ];

/**
 * `payment_method` de los reportes por venta (Resumen, Ventas, Productos):
 * exactamente `Sale.PaymentMethod`. El servidor rechaza cualquier otro valor.
 */
export const SALE_PAYMENT_METHOD_OPTIONS = [
    { value: 'cash', label: 'Efectivo' },
    { value: 'card', label: 'Tarjeta (débito o crédito)' },
    { value: 'transfer', label: 'Transferencia' },
    { value: 'other', label: 'Otro' },
] as const;

/**
 * `method` del reporte de Pagos: exactamente `cash.Payment.Method`, una línea
 * de pago por fila. Billetera, cuenta corriente y otro quedan separados.
 */
export const PAYMENT_LINE_METHOD_OPTIONS = [
    { value: 'cash', label: 'Efectivo' },
    { value: 'debit', label: 'Débito' },
    { value: 'credit', label: 'Crédito' },
    { value: 'transfer', label: 'Transferencia' },
    { value: 'wallet', label: 'Billetera' },
    { value: 'account', label: 'Cuenta corriente' },
    { value: 'other', label: 'Otro' },
] as const;

const defaultStatusOptions: StatusOption[] = [
    { value: '', label: 'Todos' },
    { value: 'completed', label: 'Completadas' },
    { value: 'cancelled', label: 'Canceladas' },
];

function formatDate(date: Date) {
    const y = date.getFullYear();
    const m = String(date.getMonth() + 1).padStart(2, '0');
    const d = String(date.getDate()).padStart(2, '0');
    return `${y}-${m}-${d}`;
}

export function ReportsFilters({
    value,
    onChange,
    showGroupBy,
    showStatus,
    statusOptions,
    showPaymentMethod,
    showMethod,
    showUser,
    operatorLabel = 'Operador',
    showRegister,
    showSearch,
    searchPlaceholder,
}: ReportsFiltersProps) {
    const shouldLoadOptions = Boolean(showRegister || showUser);
    const { data: filterOptions, isError: optionsError } = useQuery({
        queryKey: ['reports', 'filter-options'],
        queryFn: () => getReportFilterOptions(),
        enabled: shouldLoadOptions,
    });
    const registers = filterOptions?.registers;

    const selectedPreset = value.preset ?? 'last7';

    const handlePresetChange = useCallback(
        (key: string) => {
            const preset = presetDefinitions.find((item) => item.key === key);
            if (!preset) {
                return;
            }
            const range = preset.getRange();
            onChange({ ...value, preset: key, from: range.from, to: range.to });
        },
        [onChange, value],
    );

    const handleDateChange = useCallback(
        (field: 'from' | 'to', dateValue: string) => {
            onChange({ ...value, preset: 'custom', [field]: dateValue });
        },
        [onChange, value],
    );

    const handleSearchChange = useCallback(
        (queryValue: string) => {
            onChange({ ...value, query: queryValue });
        },
        [onChange, value],
    );

    const registerOptions = useMemo(() => registers ?? [], [registers]);
    const resolvedStatusOptions = statusOptions ?? defaultStatusOptions;

    return (
        <section className="space-y-4 rounded-3xl border border-slate-200 bg-white/90 p-4 shadow-sm">
            <div className="flex flex-wrap gap-2">
                {presetDefinitions.map((preset) => (
                    <button
                        key={preset.key}
                        type="button"
                        onClick={() => handlePresetChange(preset.key)}
                        className={`rounded-full px-4 py-2 text-sm font-medium transition ${selectedPreset === preset.key
                                ? 'bg-slate-900 text-white'
                                : 'bg-white text-slate-600 ring-1 ring-slate-200 hover:text-slate-900'
                            }`}
                    >
                        {preset.label}
                    </button>
                ))}
            </div>

            <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-4">
                <label className="text-sm text-slate-600">
                    Desde
                    <input
                        type="date"
                        value={value.from}
                        onChange={(event) => handleDateChange('from', event.target.value)}
                        className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-slate-900 shadow-inner focus:border-slate-400 focus:outline-none"
                    />
                </label>
                <label className="text-sm text-slate-600">
                    Hasta
                    <input
                        type="date"
                        value={value.to}
                        onChange={(event) => handleDateChange('to', event.target.value)}
                        className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-slate-900 shadow-inner focus:border-slate-400 focus:outline-none"
                    />
                </label>
                {showGroupBy && (
                    <label className="text-sm text-slate-600">
                        Agrupar por
                        <select
                            value={value.groupBy ?? 'day'}
                            onChange={(event) => onChange({ ...value, groupBy: event.target.value as ReportsFiltersValue['groupBy'] })}
                            className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-slate-900 shadow-inner focus:border-slate-400"
                        >
                            <option value="day">Día</option>
                            <option value="week">Semana</option>
                            <option value="month">Mes</option>
                        </select>
                    </label>
                )}
                {showStatus && (
                    <label className="text-sm text-slate-600">
                        Estado
                        <select
                            value={value.status ?? ''}
                            onChange={(event) => onChange({ ...value, status: event.target.value })}
                            className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-slate-900 shadow-inner focus:border-slate-400"
                        >
                            {resolvedStatusOptions.map((option) => (
                                <option key={option.value} value={option.value}>
                                    {option.label}
                                </option>
                            ))}
                        </select>
                    </label>
                )}
                {showPaymentMethod && (
                    <label className="text-sm text-slate-600">
                        Medio de la venta
                        <select
                            value={value.paymentMethod ?? ''}
                            onChange={(event) => onChange({ ...value, paymentMethod: event.target.value })}
                            className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-slate-900 shadow-inner focus:border-slate-400"
                        >
                            <option value="">Todos</option>
                            {SALE_PAYMENT_METHOD_OPTIONS.map((option) => (
                                <option key={option.value} value={option.value}>
                                    {option.label}
                                </option>
                            ))}
                        </select>
                        <span className="mt-1 block text-xs text-slate-400">
                            Medio de mayor importe. Billetera cuenta como transferencia y cuenta corriente como otro;
                            cada pago por separado se filtra en Pagos.
                        </span>
                    </label>
                )}
                {showMethod && (
                    <label className="text-sm text-slate-600">
                        Medio de pago
                        <select
                            value={value.method ?? ''}
                            onChange={(event) => onChange({ ...value, method: event.target.value })}
                            className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-slate-900 shadow-inner focus:border-slate-400"
                        >
                            <option value="">Todos</option>
                            {PAYMENT_LINE_METHOD_OPTIONS.map((option) => (
                                <option key={option.value} value={option.value}>
                                    {option.label}
                                </option>
                            ))}
                        </select>
                    </label>
                )}
                {showRegister && (
                    <label className="text-sm text-slate-600">
                        Caja
                        <select
                            value={value.registerId ?? ''}
                            onChange={(event) => onChange({ ...value, registerId: event.target.value })}
                            className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-slate-900 shadow-inner focus:border-slate-400"
                        >
                            <option value="">Todas</option>
                            {registerOptions.map((register) => (
                                <option key={register.id} value={register.id}>
                                    {register.is_active ? register.name : `${register.name} (inactiva)`}
                                </option>
                            ))}
                            <option value={NO_REGISTER_VALUE}>Sin caja registrada</option>
                        </select>
                    </label>
                )}
                {showUser && (
                    <label className="text-sm text-slate-600">
                        {operatorLabel}
                        <select
                            value={value.operator ?? ''}
                            onChange={(event) => onChange({ ...value, operator: event.target.value })}
                            className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-slate-900 shadow-inner focus:border-slate-400"
                        >
                            <option value="">Todos</option>
                            {(filterOptions?.users.length ?? 0) > 0 && (
                                <optgroup label="Usuarios de Gestión">
                                    {filterOptions?.users.map((user) => (
                                        <option key={`user:${user.id}`} value={`user:${user.id}`}>
                                            {user.name}
                                        </option>
                                    ))}
                                </optgroup>
                            )}
                            {(filterOptions?.employees.length ?? 0) > 0 && (
                                <optgroup label="Empleados del POS">
                                    {filterOptions?.employees.map((employee) => (
                                        <option key={`employee:${employee.id}`} value={`employee:${employee.id}`}>
                                            {employee.name} · {employee.code}
                                            {employee.is_active ? '' : ' (inactivo)'}
                                        </option>
                                    ))}
                                </optgroup>
                            )}
                        </select>
                    </label>
                )}
                {shouldLoadOptions && optionsError && (
                    <p className="self-end text-xs text-rose-600">No se pudieron cargar las cajas y operadores.</p>
                )}
                {showSearch && (
                    <label className="text-sm text-slate-600">
                        Buscar
                        <input
                            type="search"
                            value={value.query ?? ''}
                            onChange={(event) => handleSearchChange(event.target.value)}
                            placeholder={searchPlaceholder ?? 'Nombre o nota de caja'}
                            className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-slate-900 shadow-inner focus:border-slate-400 focus:outline-none"
                        />
                    </label>
                )}
            </div>
        </section>
    );
}
