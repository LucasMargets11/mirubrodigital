// IMP-2: «Datos por revisar» en la ficha y tipo «Sin informar» en el formulario.
import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { CustomerFormFields } from '@/features/customers/components/customer-form-fields';
import type { CustomerDataReviewItem, CustomerPayload } from '@/features/customers/types';

const hooks = vi.hoisted(() => ({ useCustomerDataReview: vi.fn() }));
vi.mock('@/features/customers/hooks', () => hooks);

import { CustomerDataReview } from '../[id]/customer-data-review';

const items: CustomerDataReviewItem[] = [
    { field: 'document', label: 'Documento', reason: 'No se cargó el documento: falta el número.' },
    { field: 'phone', label: 'Teléfono', reason: 'No se cargó el teléfono: tiene varios números.' },
];

describe('CustomerDataReview (IMP-2)', () => {
    beforeEach(() => {
        hooks.useCustomerDataReview.mockReset();
        hooks.useCustomerDataReview.mockImplementation((_id: string, enabled: boolean) => ({
            isLoading: false,
            isError: false,
            data: enabled
                ? {
                      source: null,
                      items: [
                          { ...items[0], code: 'document_pending', source_status: 'hold', original: { tipo: 'cuit', numero: null } },
                          { ...items[1], code: 'phone_not_normalizable', source_status: 'source_text_preserved', original: '000000 / 1111111' },
                      ],
                  }
                : undefined,
        }));
    });

    it('muestra los motivos legibles sin valores originales', () => {
        render(<CustomerDataReview customerId="c1" items={items} canReview={false} />);
        expect(screen.getByRole('heading', { name: 'Datos por revisar' })).toBeInTheDocument();
        expect(screen.getByText(/falta el número/)).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Ver datos originales' })).not.toBeInTheDocument();
        expect(screen.queryByText(/000000/)).not.toBeInTheDocument();
        expect(hooks.useCustomerDataReview).toHaveBeenCalledWith('c1', false);
    });

    it('con permiso de edición muestra el dato original a pedido', () => {
        render(<CustomerDataReview customerId="c1" items={items} canReview />);
        expect(screen.queryByText(/000000/)).not.toBeInTheDocument();
        fireEvent.click(screen.getByRole('button', { name: 'Ver datos originales' }));
        expect(hooks.useCustomerDataReview).toHaveBeenLastCalledWith('c1', true);
        expect(screen.getByText('000000 / 1111111')).toBeInTheDocument();
        expect(screen.getByText('tipo: cuit')).toBeInTheDocument();
    });

    it('sin avisos no muestra nada ni consulta el detalle', () => {
        const { container } = render(<CustomerDataReview customerId="c1" items={[]} canReview />);
        expect(container).toBeEmptyDOMElement();
        expect(hooks.useCustomerDataReview).not.toHaveBeenCalled();
    });
});

describe('CustomerFormFields: tipo «Sin informar» (IMP-2)', () => {
    it('un cliente importado muestra «Sin informar» y «Sin condición» sin cambiarlos', () => {
        const onChange = vi.fn();
        const form: CustomerPayload = { name: 'Importado ficticio', type: '', tax_condition: '' };
        render(<CustomerFormFields form={form} onChange={onChange} />);
        const type = screen.getByLabelText('Tipo') as HTMLSelectElement;
        expect(type.value).toBe('');
        expect(type.selectedOptions[0].textContent).toBe('Sin informar');
        const tax = screen.getByLabelText('Condición fiscal') as HTMLSelectElement;
        expect(tax.selectedOptions[0].textContent).toBe('Sin condición');
        fireEvent.change(screen.getByLabelText(/Nombre/), { target: { value: 'Renombrado' } });
        expect(onChange).toHaveBeenCalledWith('name', 'Renombrado');
        expect(onChange).not.toHaveBeenCalledWith('type', expect.anything());
    });

    it('el alta manual sigue precargando «Persona»', () => {
        render(<CustomerFormFields form={{ name: '', type: 'individual' }} onChange={vi.fn()} />);
        expect((screen.getByLabelText('Tipo') as HTMLSelectElement).selectedOptions[0].textContent).toBe('Persona');
    });
});
