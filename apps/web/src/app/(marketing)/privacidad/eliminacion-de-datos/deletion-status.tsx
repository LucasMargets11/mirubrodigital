'use client';

import { useQuery } from '@tanstack/react-query';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';

import { SiteContainer } from '@/components/layout/site-container';
import { ApiError, apiGet } from '@/lib/api/client';

/**
 * Respuesta de `GET /api/v1/meta/data-deletion/<código>/` (PROD-14 PR 3.1).
 * `identification`: si la persona pudo asociarse a datos. No poder hacerlo
 * automáticamente NO significa que no haya datos: queda a revisión manual.
 */
export type DeletionStatusBody = {
    confirmation_code: string;
    status: 'received' | 'review_pending' | 'no_data_confirmed' | 'deleted' | 'error';
    identification: 'pending' | 'unidentifiable' | 'identified';
    explanation: string;
    received_at: string;
    reviewed_at: string | null;
};

const CODE_RE = /^[A-F0-9]{16}$/;

const TITLES: Record<DeletionStatusBody['status'], string> = {
    received: 'Solicitud recibida',
    review_pending: 'Revisión pendiente',
    no_data_confirmed: 'Revisión terminada: sin datos para eliminar',
    deleted: 'Eliminación completada',
    error: 'Tuvimos un problema con tu solicitud',
};

const IDENTIFICATION: Record<DeletionStatusBody['identification'], string> = {
    pending: 'Sin evaluar todavía',
    unidentifiable: 'No identificable automáticamente',
    identified: 'Identificada en la revisión',
};

export function DeletionStatus() {
    const raw = useSearchParams().get('codigo') ?? '';
    const code = raw.trim().toUpperCase();
    const valid = CODE_RE.test(code);
    const query = useQuery({
        queryKey: ['meta-data-deletion', code],
        queryFn: () => apiGet<DeletionStatusBody>(`/api/v1/meta/data-deletion/${code}/`),
        enabled: valid,
        retry: false,
        staleTime: 60_000,
    });
    const notFound = !valid || (query.error instanceof ApiError && query.error.status === 404);

    return (
        <SiteContainer className="py-16">
            <div className="mx-auto max-w-xl space-y-4 rounded-3xl border border-slate-200 bg-white p-8 shadow-sm">
                <h1 className="text-2xl font-semibold text-slate-900">Eliminación de datos</h1>
                {notFound ? (
                    <p role="alert" className="text-sm text-slate-600">
                        No encontramos una solicitud con ese código. Revisá que el enlace esté completo o escribinos.
                    </p>
                ) : query.isPending ? (
                    <p role="status" className="text-sm text-slate-500">Consultando el estado…</p>
                ) : query.isError ? (
                    <p role="alert" className="text-sm text-slate-600">
                        No pudimos consultar el estado en este momento. Probá de nuevo en unos minutos.
                    </p>
                ) : (
                    <div className="space-y-3" aria-live="polite">
                        <p className="text-base font-semibold text-slate-900">{TITLES[query.data.status]}</p>
                        <p className="text-sm text-slate-700">{query.data.explanation}</p>
                        <dl className="grid grid-cols-[auto,1fr] gap-x-4 gap-y-1 text-sm">
                            <dt className="text-slate-500">Código</dt>
                            <dd className="font-mono text-slate-900">{query.data.confirmation_code}</dd>
                            <dt className="text-slate-500">Recibida</dt>
                            <dd className="text-slate-900">{query.data.received_at}</dd>
                            <dt className="text-slate-500">Identificación</dt>
                            <dd className="text-slate-900">{IDENTIFICATION[query.data.identification]}</dd>
                            {query.data.reviewed_at ? (
                                <>
                                    <dt className="text-slate-500">Revisada</dt>
                                    <dd className="text-slate-900">{query.data.reviewed_at}</dd>
                                </>
                            ) : null}
                        </dl>
                        {query.data.status === 'review_pending' || query.data.status === 'received' || query.data.status === 'error' ? (
                            <p className="text-sm text-slate-700">
                                Si querés aportar datos para ubicar tu información o consultar por tu solicitud,
                                escribinos a{' '}
                                <a href="mailto:mirubrodigital@gmail.com" className="font-medium underline">
                                    mirubrodigital@gmail.com
                                </a>{' '}
                                indicando el código.
                            </p>
                        ) : null}
                    </div>
                )}
                <p className="text-xs text-slate-500">
                    Más información en nuestra{' '}
                    <Link href="/privacidad" className="underline">Política de Privacidad</Link>.
                </p>
            </div>
        </SiteContainer>
    );
}
