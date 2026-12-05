// P13: Stock › Importar bloqueado para negocios con catálogo SH o varias ubicaciones.
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiError } from '@/lib/api/client';

const hooks = vi.hoisted(() => ({
    useInventoryImportAvailability: vi.fn(),
    useUploadInventoryImport: vi.fn(),
    usePreviewInventoryImport: vi.fn(),
    useApplyInventoryImport: vi.fn(),
    useInventoryImport: vi.fn(),
}));
vi.mock('@/features/inventory-imports/hooks', () => hooks);

import { StockImportClient } from '../importar/stock-import-client';

const blocked = {
    available: false,
    detail: 'La importación por Excel no está disponible para este negocio. Las existencias se cargan con el procedimiento por ubicación y catálogo aprobado.',
    code: 'LEGACY_XLSX_IMPORT_BLOCKED',
    reasons: [{ code: 'multiple_locations', message: 'Este negocio tiene más de una ubicación de stock y el Excel no permite elegir en cuál cargar.' }],
};

function mutation(impl?: () => Promise<unknown>) {
    return { mutateAsync: vi.fn(impl ?? (() => Promise.resolve({}))), isPending: false };
}

describe('StockImportClient (P13)', () => {
    let refetch: ReturnType<typeof vi.fn>;

    beforeEach(() => {
        refetch = vi.fn();
        hooks.useInventoryImport.mockReturnValue({ data: undefined });
        hooks.usePreviewInventoryImport.mockReturnValue(mutation());
        hooks.useApplyInventoryImport.mockReturnValue(mutation());
        hooks.useUploadInventoryImport.mockReturnValue(mutation());
    });

    it('negocio restringido: muestra el aviso y no ofrece subir, previsualizar ni aplicar', () => {
        hooks.useInventoryImportAvailability.mockReturnValue({ data: blocked, isLoading: false, refetch });
        render(<StockImportClient />);
        expect(screen.getByRole('alert')).toHaveTextContent('procedimiento por ubicación y catálogo aprobado');
        expect(screen.getByText(/más de una ubicación de stock/)).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Subir Excel' })).not.toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Aplicar importación' })).not.toBeInTheDocument();
    });

    it('negocio sin restricción: conserva el flujo actual', () => {
        hooks.useInventoryImportAvailability.mockReturnValue({ data: { available: true, detail: '', code: null, reasons: [] }, isLoading: false, refetch });
        render(<StockImportClient />);
        expect(screen.queryByRole('alert')).not.toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Subir Excel' })).toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Aplicar importación' })).toBeInTheDocument();
    });

    it('un 409 del servidor vuelve a consultar la disponibilidad y muestra el motivo', async () => {
        hooks.useInventoryImportAvailability.mockReturnValue({ data: { available: true, detail: '', code: null, reasons: [] }, isLoading: false, refetch });
        hooks.useUploadInventoryImport.mockReturnValue(mutation(() => Promise.reject(new ApiError(blocked.detail, 409, blocked))));
        render(<StockImportClient />);
        const input = document.querySelector('input[type=file]') as HTMLInputElement;
        fireEvent.change(input, { target: { files: [new File(['x'], 'stock.xlsx')] } });
        fireEvent.click(screen.getByRole('button', { name: 'Subir Excel' }));
        await waitFor(() => expect(refetch).toHaveBeenCalled());
        expect(screen.getByText(blocked.detail)).toBeInTheDocument();
    });
});
