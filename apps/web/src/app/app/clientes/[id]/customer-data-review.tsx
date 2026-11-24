'use client';

import { useState } from 'react';

import { useCustomerDataReview } from '@/features/customers/hooks';
import type { CustomerDataReviewDetail, CustomerDataReviewItem } from '@/features/customers/types';

type CustomerDataReviewProps = {
    customerId: string;
    items: CustomerDataReviewItem[];
    /** `manage_customers`: puede ver el valor original para revisarlo y cargarlo. */
    canReview: boolean;
};

/**
 * IMP-2: «Datos por revisar» de un cliente importado. Muestra el motivo
 * legible; el valor original retenido (por ejemplo, un teléfono con varios
 * números) solo se pide y se muestra a quien puede corregir el dato, y nunca
 * se usa para WhatsApp ni envíos. Cada aviso desaparece al cargar ese dato.
 */
export function CustomerDataReview(props: CustomerDataReviewProps) {
    // Sin avisos no se monta nada (ni se consulta el detalle).
    return props.items.length > 0 ? <DataReviewSection {...props} /> : null;
}

function DataReviewSection({ customerId, items, canReview }: CustomerDataReviewProps) {
    const [showOriginals, setShowOriginals] = useState(false);
    const detailQuery = useCustomerDataReview(customerId, canReview && showOriginals);
    const originals = new Map((detailQuery.data?.items ?? []).map((item) => [item.field, item]));

    return (
        <section aria-labelledby="customer-data-review-title" className="rounded-3xl border border-amber-200 bg-amber-50 p-4 shadow-sm">
            <div className="flex flex-wrap items-start justify-between gap-2">
                <div>
                    <h3 id="customer-data-review-title" className="text-base font-semibold text-amber-900">
                        Datos por revisar
                    </h3>
                    <p className="text-xs text-amber-800">Datos del sistema anterior que no se cargaron automáticamente.</p>
                </div>
                {canReview ? (
                    <button
                        type="button"
                        onClick={() => setShowOriginals((value) => !value)}
                        className="rounded-full border border-amber-300 px-3 py-1 text-xs font-semibold text-amber-900 hover:border-amber-500"
                    >
                        {showOriginals ? 'Ocultar datos originales' : 'Ver datos originales'}
                    </button>
                ) : null}
            </div>
            <ul className="mt-3 space-y-2">
                {items.map((item) => (
                    <li key={item.field} className="rounded-2xl bg-white/70 px-3 py-2 text-sm text-slate-700">
                        <p>
                            <span className="font-semibold text-slate-900">{item.label}:</span> {item.reason}
                        </p>
                        {showOriginals ? <OriginalValue loading={detailQuery.isLoading} error={detailQuery.isError} item={originals.get(item.field)} /> : null}
                    </li>
                ))}
            </ul>
        </section>
    );
}

function OriginalValue({
    loading,
    error,
    item,
}: {
    loading: boolean;
    error: boolean;
    item: CustomerDataReviewDetail['items'][number] | undefined;
}) {
    if (loading) {
        return <p className="mt-1 text-xs text-slate-500">Cargando dato original...</p>;
    }
    if (error) {
        return <p className="mt-1 text-xs text-rose-700">No pudimos cargar el dato original.</p>;
    }
    return (
        <p className="mt-1 text-xs text-slate-600">
            Dato original: <span className="font-mono">{formatOriginal(item?.original)}</span>
        </p>
    );
}

function formatOriginal(original: CustomerDataReviewDetail['items'][number]['original'] | undefined) {
    if (original === null || original === undefined || original === '') {
        return 'sin valor en el sistema anterior';
    }
    if (typeof original === 'string') {
        return original;
    }
    const parts = Object.entries(original)
        .filter(([, value]) => value)
        .map(([key, value]) => `${key}: ${value}`);
    return parts.length > 0 ? parts.join(' · ') : 'sin valor en el sistema anterior';
}
