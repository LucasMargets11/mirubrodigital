import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen } from '@testing-library/react';
import type { ReactNode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

// PROD-14 PR 3: estado de una solicitud de eliminación de datos de Meta.

let params = new URLSearchParams();
vi.mock('next/navigation', () => ({ useSearchParams: () => params }));
vi.mock('@/lib/api/client', async (importOriginal) => ({
    ...(await importOriginal<typeof import('@/lib/api/client')>()),
    apiGet: vi.fn(),
}));

import { ApiError, apiGet } from '@/lib/api/client';

import { DeletionStatus } from '../deletion-status';

const getMock = vi.mocked(apiGet);

function renderPage(query: string) {
    params = new URLSearchParams(query);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const Wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    return render(<DeletionStatus />, { wrapper: Wrapper });
}

beforeEach(() => {
    getMock.mockReset();
});

describe('estado de eliminación de datos', () => {
    it('no identificable automáticamente: revisión pendiente, nunca «resuelta»', async () => {
        getMock.mockResolvedValue({
            confirmation_code: 'ABCDEF0123456789', status: 'review_pending', identification: 'unidentifiable',
            explanation: 'Eso no significa que no haya datos: la solicitud queda pendiente de revisión manual.',
            received_at: '2026-12-21', reviewed_at: null,
        });
        renderPage('codigo=abcdef0123456789');
        expect(await screen.findByText('Revisión pendiente')).toBeInTheDocument();
        expect(screen.getByText('No identificable automáticamente')).toBeInTheDocument();
        expect(screen.getByText(/no significa que no haya datos/)).toBeInTheDocument();
        expect(screen.getByText('ABCDEF0123456789')).toBeInTheDocument();
        expect(screen.queryByText('Revisada')).not.toBeInTheDocument();
        expect(getMock).toHaveBeenCalledWith('/api/v1/meta/data-deletion/ABCDEF0123456789/');
    });

    it.each([
        ['received', 'Solicitud recibida'],
        ['no_data_confirmed', 'Revisión terminada: sin datos para eliminar'],
        ['deleted', 'Eliminación completada'],
        ['error', 'Tuvimos un problema con tu solicitud'],
    ] as const)('estado %s', async (status, title) => {
        getMock.mockResolvedValue({
            confirmation_code: 'ABCDEF0123456789', status, identification: 'identified', explanation: 'x',
            received_at: '2026-12-21', reviewed_at: status === 'received' ? null : '2026-12-22',
        });
        renderPage('codigo=ABCDEF0123456789');
        expect(await screen.findByText(title)).toBeInTheDocument();
        if (status !== 'received') expect(screen.getByText('2026-12-22')).toBeInTheDocument();
    });

    it('un código mal formado no consulta al servidor', async () => {
        renderPage('codigo=../../admin');
        expect(await screen.findByText(/No encontramos una solicitud con ese código/)).toBeInTheDocument();
        expect(getMock).not.toHaveBeenCalled();
    });

    it('código inexistente', async () => {
        getMock.mockRejectedValue(new ApiError('x', 404, { code: 'not_found' }));
        renderPage('codigo=ABCDEF0123456789');
        expect(await screen.findByText(/No encontramos una solicitud con ese código/)).toBeInTheDocument();
    });

    it('falla del servidor: mensaje recuperable', async () => {
        getMock.mockRejectedValue(new ApiError('x', 503, {}));
        renderPage('codigo=ABCDEF0123456789');
        expect(await screen.findByText(/No pudimos consultar el estado/)).toBeInTheDocument();
    });
});
