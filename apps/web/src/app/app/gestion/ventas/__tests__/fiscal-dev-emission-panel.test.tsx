import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiError } from '@/lib/api/client';
import * as api from '@/features/fiscal/api';
import {
    AUTH_ID,
    authorization,
    emissionRequest,
    HASH_A,
    HASH_B,
    history,
    listItem,
    rejectedAttempt,
    REQUEST_ID,
    review,
    SALE_ID,
    VOUCHER_ID,
} from '@/features/fiscal/__tests__/fixtures';
import type { VoucherHistory, VoucherListItem, ReviewPackage } from '@/features/fiscal/types';

import { FiscalDevEmissionPanel } from '../fiscal-dev-emission-panel';

vi.mock('@/features/fiscal/api', async (importOriginal) => {
    const original = await importOriginal<typeof import('@/features/fiscal/api')>();
    return {
        ...original,
        fetchSaleVouchers: vi.fn(),
        fetchVoucherHistory: vi.fn(),
        fetchVoucherReview: vi.fn(),
        prepareInvoice: vi.fn(),
        authorizeDevEmission: vi.fn(),
        requestDevEmission: vi.fn(),
        requestReconcile: vi.fn(),
    };
});

const mocked = vi.mocked(api);

// Estado del «servidor» que leen los mocks.
let server: { vouchers: VoucherListItem[]; history: VoucherHistory; review: ReviewPackage };

function setServer(next: Partial<typeof server>) {
    server = { ...server, ...next };
}

function renderPanel(props: Partial<{ canIssue: boolean; canEmitDev: boolean; now: () => number }> = {}) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    return render(
        <QueryClientProvider client={client}>
            <FiscalDevEmissionPanel saleId={SALE_ID} canIssue={props.canIssue ?? true} canEmitDev={props.canEmitDev ?? true} now={props.now} />
        </QueryClientProvider>,
    );
}

function checkAll() {
    const boxes = within(screen.getByTestId('confirmations')).getAllByRole('checkbox');
    boxes.forEach((box) => fireEvent.click(box));
    return boxes;
}

beforeEach(() => {
    window.localStorage.clear();
    server = { vouchers: [listItem('draft')], history: history(), review: review() };
    mocked.fetchSaleVouchers.mockImplementation(async () => server.vouchers);
    mocked.fetchVoucherHistory.mockImplementation(async () => server.history);
    mocked.fetchVoucherReview.mockImplementation(async () => server.review);
    mocked.authorizeDevEmission.mockImplementation(async () => {
        setServer({ history: history({ authorization: authorization(HASH_A) }) });
        return authorization(HASH_A);
    });
    mocked.requestDevEmission.mockImplementation(async () => {
        setServer({
            history: history({
                authorization: authorization(HASH_A),
                active_emission_request: REQUEST_ID,
                emission_requests: [emissionRequest('pending')],
            }),
        });
        return emissionRequest('pending');
    });
});

afterEach(() => {
    vi.useRealTimers();
    vi.clearAllMocks();
});

describe('emisión simulada en el detalle de la venta', () => {
    it('muestra siempre el aviso de simulación, aun sin comprobante', async () => {
        setServer({ vouchers: [] });
        renderPanel();
        expect(screen.getByTestId('simulated-notice')).toHaveTextContent('Simulado (API DEV): sin validez fiscal');
        expect(await screen.findByRole('button', { name: 'Preparar comprobante' })).toBeInTheDocument();
    });

    it('recorrido completo: preparar, revisar, confirmar, solicitar y seguir hasta emitido', async () => {
        setServer({ vouchers: [] });
        mocked.prepareInvoice.mockImplementation(async () => {
            setServer({ vouchers: [listItem('draft')] });
            return { prepared: true, dev_emission_available: true, voucher_type: 'FACTURA B', blocking: [], warnings: [] };
        });
        renderPanel();
        fireEvent.click(await screen.findByRole('button', { name: 'Preparar comprobante' }));
        expect(await screen.findByTestId('review-total')).toHaveTextContent('1.210,00');
        expect(screen.getByText('Cliente Prueba')).toBeInTheDocument();

        const confirm = screen.getByRole('button', { name: 'Confirmar' });
        expect(confirm).toBeDisabled();
        checkAll();
        fireEvent.click(confirm);
        await waitFor(() => expect(mocked.authorizeDevEmission).toHaveBeenCalledWith(VOUCHER_ID, HASH_A, expect.objectContaining({
            plan_api_dev_confirmed: true,
            arca_not_linked_confirmed: true,
            responsable_inscripto_confirmed: true,
            billing_scope_confirmed: true,
        })));

        fireEvent.click(await screen.findByRole('button', { name: 'Solicitar emisión DEV' }));
        await waitFor(() => expect(mocked.requestDevEmission).toHaveBeenCalledTimes(1));
        const [voucherId, authId, key] = mocked.requestDevEmission.mock.calls[0];
        expect([voucherId, authId]).toEqual([VOUCHER_ID, AUTH_ID]);
        expect(key).toMatch(/^dev-/);

        // Solicitud y comprobante se muestran por separado.
        await waitFor(() => expect(screen.getByTestId('request-status')).toHaveTextContent('Pendiente de procesamiento'));
        expect(screen.getByTestId('voucher-status')).toHaveTextContent('Preparado');
        expect(screen.queryByRole('button', { name: 'Solicitar emisión DEV' })).not.toBeInTheDocument();
        expect(screen.getByTestId('tracking-on')).toBeInTheDocument();
    });

    it('solicitud terminada no es comprobante emitido', async () => {
        setServer({
            vouchers: [listItem('queued')],
            history: history({
                status: 'queued',
                authorization: authorization(HASH_A, true),
                emission_requests: [emissionRequest('completed', { result_status: 'queued' })],
                reconciliation: { ...history().reconciliation, reconcilable: true, next_at: '2026-12-12T12:03:00Z' },
            }),
        });
        renderPanel();
        await waitFor(() => expect(screen.getByTestId('request-status')).toHaveTextContent('Terminada'));
        expect(screen.getByTestId('request-status')).toHaveTextContent('El resultado es el estado del comprobante');
        expect(screen.getByTestId('voucher-status')).toHaveTextContent('En cola del proveedor');
        expect(screen.queryByTestId('issued')).not.toBeInTheDocument();
    });

    it('doble clic: un solo POST', async () => {
        setServer({ history: history({ authorization: authorization(HASH_A) }) });
        let release: () => void = () => undefined;
        mocked.requestDevEmission.mockImplementation(
            () => new Promise((resolve) => {
                release = () => resolve(emissionRequest('pending'));
            }),
        );
        renderPanel();
        const button = await screen.findByRole('button', { name: 'Solicitar emisión DEV' });
        fireEvent.click(button);
        fireEvent.click(button);
        fireEvent.click(button);
        await waitFor(() => expect(mocked.requestDevEmission).toHaveBeenCalledTimes(1));
        fireEvent.click(button);
        await act(async () => {
            await Promise.resolve();
        });
        expect(mocked.requestDevEmission).toHaveBeenCalledTimes(1);
        await act(async () => release());
    });

    it('timeout: reintenta con la MISMA clave y no duplica', async () => {
        setServer({ history: history({ authorization: authorization(HASH_A) }) });
        mocked.requestDevEmission.mockRejectedValueOnce(new api.RequestTimeoutError());
        renderPanel();
        fireEvent.click(await screen.findByRole('button', { name: 'Solicitar emisión DEV' }));
        expect(await screen.findByText(/pudo haberse registrado/)).toBeInTheDocument();
        fireEvent.click(await screen.findByRole('button', { name: 'Reintentar solicitud' }));
        await waitFor(() => expect(mocked.requestDevEmission).toHaveBeenCalledTimes(2));
        const keys = mocked.requestDevEmission.mock.calls.map((call) => call[2]);
        expect(keys[0]).toBe(keys[1]);
    });

    it('error de red: tampoco cambia la clave', async () => {
        setServer({ history: history({ authorization: authorization(HASH_A) }) });
        mocked.requestDevEmission.mockRejectedValueOnce(new TypeError('Failed to fetch'));
        renderPanel();
        fireEvent.click(await screen.findByRole('button', { name: 'Solicitar emisión DEV' }));
        fireEvent.click(await screen.findByRole('button', { name: 'Reintentar solicitud' }));
        await waitFor(() => expect(mocked.requestDevEmission).toHaveBeenCalledTimes(2));
        expect(mocked.requestDevEmission.mock.calls[0][2]).toBe(mocked.requestDevEmission.mock.calls[1][2]);
    });

    it('recarga durante el envío: retoma la solicitud existente y no ofrece otra emisión', async () => {
        setServer({
            vouchers: [listItem('sending')],
            history: history({
                status: 'sending',
                authorization: authorization(HASH_A, true),
                active_emission_request: REQUEST_ID,
                emission_requests: [emissionRequest('processing')],
            }),
        });
        renderPanel();
        await waitFor(() => expect(screen.getByTestId('request-status')).toHaveTextContent('En proceso'));
        expect(screen.getByTestId('tracking-on')).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: /Solicitar emisión/ })).not.toBeInTheDocument();
        expect(screen.queryByTestId('confirmations')).not.toBeInTheDocument();
        expect(screen.queryByRole('button', { name: /Preparar/ })).not.toBeInTheDocument();
        expect(mocked.fetchVoucherReview).not.toHaveBeenCalled();
    });

    it('409 emission_already_requested: muestra la solicitud existente', async () => {
        setServer({ history: history({ authorization: authorization(HASH_A) }) });
        mocked.requestDevEmission.mockImplementationOnce(async () => {
            setServer({
                history: history({
                    authorization: authorization(HASH_A),
                    active_emission_request: REQUEST_ID,
                    emission_requests: [emissionRequest('pending')],
                }),
            });
            throw new ApiError('conflict', 409, { code: 'emission_already_requested', codes: ['emission_already_requested'] });
        });
        renderPanel();
        fireEvent.click(await screen.findByRole('button', { name: 'Solicitar emisión DEV' }));
        expect(await screen.findByText(/Ya hay una solicitud de emisión/)).toBeInTheDocument();
        await waitFor(() => expect(screen.getByTestId('request-status')).toHaveTextContent('Pendiente de procesamiento'));
    });

    it('rechazo con HTTP 200: muestra los errores y no ofrece reenvío', async () => {
        setServer({
            vouchers: [listItem('rejected')],
            history: history({
                status: 'rejected',
                authorization: authorization(HASH_A, true),
                emission_requests: [emissionRequest('completed', { result_status: 'rejected' })],
                attempts: [rejectedAttempt()],
            }),
        });
        renderPanel();
        expect(await screen.findByTestId('rejected')).toHaveTextContent('TFC-0000: dato inválido de prueba');
        expect(screen.queryByRole('button', { name: /Solicitar emisión|Reintentar/ })).not.toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Preparar otro comprobante' })).toBeInTheDocument();
        expect(screen.getByTestId('timeline')).toHaveTextContent('Envío al proveedor: error informado por el proveedor');
    });

    it('si cambia el hash, invalida la revisión y las confirmaciones', async () => {
        mocked.authorizeDevEmission.mockImplementationOnce(async () => {
            setServer({ review: review(HASH_B) });
            throw new ApiError('conflict', 409, { code: 'request_changed', codes: ['request_changed'] });
        });
        renderPanel();
        await screen.findByTestId('confirmations');
        checkAll();
        fireEvent.click(screen.getByRole('button', { name: 'Confirmar' }));
        expect(await screen.findByTestId('review-changed')).toBeInTheDocument();
        await waitFor(() => {
            const boxes = within(screen.getByTestId('confirmations')).getAllByRole('checkbox') as HTMLInputElement[];
            expect(boxes.every((b) => !b.checked)).toBe(true);
        });
        expect(screen.getByRole('button', { name: 'Confirmar' })).toBeDisabled();
        expect(screen.getByText(/Pedido bbbbbbbb/)).toBeInTheDocument();
    });

    it('autorización de otro hash: no ofrece solicitar y pide preparar de nuevo', async () => {
        setServer({ history: history({ authorization: authorization(HASH_B) }) });
        renderPanel();
        expect(await screen.findByTestId('auth-stale')).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Solicitar emisión DEV' })).not.toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Preparar de nuevo' })).toBeInTheDocument();
    });

    it('preparar mientras hay una emisión en curso: muestra el bloqueo del servidor', async () => {
        setServer({ vouchers: [listItem('rejected')], history: history({ status: 'rejected' }) });
        mocked.prepareInvoice.mockRejectedValueOnce(
            new ApiError('x', 422, { blocking: [{ code: 'invoice_already_in_progress', message: 'La venta ya tiene una factura enviada, emitida o sin resolver.' }] }),
        );
        renderPanel();
        fireEvent.click(await screen.findByRole('button', { name: 'Preparar otro comprobante' }));
        expect(await screen.findByTestId('panel-message')).toHaveTextContent('La venta ya tiene una factura enviada');
    });

    it('incierto: sin reenvío; conciliar respeta el 429 del servidor', async () => {
        setServer({
            vouchers: [listItem('uncertain')],
            history: history({
                status: 'uncertain',
                authorization: authorization(HASH_A, true),
                emission_requests: [emissionRequest('interrupted', { result_codes: ['process_interrupted'] })],
            }),
        });
        mocked.requestReconcile.mockRejectedValueOnce(
            new ApiError('too soon', 429, { code: 'reconcile_too_soon', codes: ['reconcile_too_soon'], message: 'Ya hay una conciliación reciente o pendiente.' }),
        );
        renderPanel();
        expect(await screen.findByTestId('manual-review')).toHaveTextContent('No se vuelve a emitir');
        expect(screen.queryByRole('button', { name: /Solicitar emisión|Reintentar|Preparar/ })).not.toBeInTheDocument();
        fireEvent.click(screen.getByRole('button', { name: 'Conciliar' }));
        expect(await screen.findByText(/Hay una conciliación reciente o en curso/)).toBeInTheDocument();
        expect(mocked.requestDevEmission).not.toHaveBeenCalled();
    });

    it('en revisión: conciliar deshabilitado mientras corre el intervalo mínimo', async () => {
        setServer({
            vouchers: [listItem('review')],
            history: history({
                status: 'review',
                reconciliation: {
                    ...history().reconciliation,
                    reconcilable: true,
                    auto_count: 5,
                    manual_available_at: '2099-01-01T00:00:00Z',
                },
            }),
        });
        renderPanel();
        expect(await screen.findByTestId('manual-review')).toHaveTextContent('5 de 5');
        expect(screen.getByRole('button', { name: 'Conciliar' })).toBeDisabled();
    });

    it('sondeo cada 5 s y máximo 2 minutos: luego «Seguimiento pausado», sin rechazo ni reenvío', async () => {
        vi.useFakeTimers({ shouldAdvanceTime: true });
        setServer({
            vouchers: [listItem('draft')],
            history: history({
                authorization: authorization(HASH_A, true),
                active_emission_request: REQUEST_ID,
                emission_requests: [emissionRequest('processing')],
            }),
        });
        renderPanel();
        await waitFor(() => expect(screen.getByTestId('tracking-on')).toBeInTheDocument());
        const before = mocked.fetchVoucherHistory.mock.calls.length;
        await act(async () => {
            await vi.advanceTimersByTimeAsync(20_000);
        });
        const after20s = mocked.fetchVoucherHistory.mock.calls.length;
        expect(after20s - before).toBeGreaterThanOrEqual(3);
        expect(after20s - before).toBeLessThanOrEqual(5);

        await act(async () => {
            await vi.advanceTimersByTimeAsync(110_000);
        });
        expect(await screen.findByTestId('tracking-paused')).toHaveTextContent('Seguimiento pausado');
        expect(screen.queryByTestId('rejected')).not.toBeInTheDocument();
        expect(screen.queryByRole('button', { name: /Solicitar emisión|Reintentar/ })).not.toBeInTheDocument();

        const paused = mocked.fetchVoucherHistory.mock.calls.length;
        await act(async () => {
            await vi.advanceTimersByTimeAsync(30_000);
        });
        expect(mocked.fetchVoucherHistory.mock.calls.length).toBe(paused);

        fireEvent.click(screen.getByRole('button', { name: 'Actualizar estado' }));
        await waitFor(() => expect(mocked.fetchVoucherHistory.mock.calls.length).toBeGreaterThan(paused));
        expect(screen.queryByTestId('tracking-paused')).not.toBeInTheDocument();
    });

    it('pending más de un minuto: avisa que sigue pendiente, sin afirmar que el proceso cayó', async () => {
        const created = '2026-12-12T12:02:00Z';
        const now = () => new Date(created).getTime() + 90_000;
        setServer({
            history: history({
                authorization: authorization(HASH_A),
                active_emission_request: REQUEST_ID,
                emission_requests: [emissionRequest('pending', { created_at: created })],
            }),
        });
        renderPanel({ now });
        const notice = await screen.findByTestId('pending-notice');
        expect(notice).toHaveTextContent('sigue pendiente de procesamiento');
        expect(notice.textContent).not.toMatch(/caído|caido|no funciona/i);
    });

    it('pending de pocos segundos: sin aviso', async () => {
        const created = '2026-12-12T12:02:00Z';
        const now = () => new Date(created).getTime() + 10_000;
        setServer({
            history: history({
                authorization: authorization(HASH_A),
                active_emission_request: REQUEST_ID,
                emission_requests: [emissionRequest('pending', { created_at: created })],
            }),
        });
        renderPanel({ now });
        await waitFor(() => expect(screen.getByTestId('request-status')).toHaveTextContent('Pendiente'));
        expect(screen.queryByTestId('pending-notice')).not.toBeInTheDocument();
    });

    it('sin emit_dev_invoices: revisa pero no confirma ni solicita', async () => {
        renderPanel({ canEmitDev: false });
        expect(await screen.findByTestId('no-emit-permission')).toBeInTheDocument();
        expect(screen.queryByTestId('confirmations')).not.toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Solicitar emisión DEV' })).not.toBeInTheDocument();
    });

    it('sin issue_invoices: solo lectura, sin preparar ni revisar', async () => {
        setServer({ vouchers: [] });
        renderPanel({ canIssue: false, canEmitDev: false });
        expect(await screen.findByText('Todavía no hay comprobante electrónico para esta venta.')).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: /Preparar/ })).not.toBeInTheDocument();
        expect(mocked.fetchVoucherReview).not.toHaveBeenCalled();
    });

    it('403 del servidor (otro negocio o sin permiso): no muestra datos', async () => {
        mocked.fetchSaleVouchers.mockRejectedValue(new ApiError('forbidden', 403, { detail: 'forbidden' }));
        renderPanel();
        expect(await screen.findByText('Tu usuario no puede ver los comprobantes electrónicos.')).toBeInTheDocument();
        expect(screen.queryByTestId('voucher-status')).not.toBeInTheDocument();
    });

    it('404 del servidor (venta de otro negocio): no muestra datos', async () => {
        mocked.fetchSaleVouchers.mockRejectedValue(new ApiError('not found', 404, { detail: 'No encontrado.' }));
        renderPanel();
        expect(await screen.findByText('No pudimos cargar los comprobantes electrónicos de esta venta.')).toBeInTheDocument();
        expect(screen.queryByTestId('review')).not.toBeInTheDocument();
    });

    it('emisión apagada en el ambiente: no ofrece confirmar', async () => {
        setServer({ review: { ...review(), dev_emission_available: false } });
        renderPanel();
        expect(await screen.findByText('La emisión de prueba está apagada en este ambiente.')).toBeInTheDocument();
        expect(screen.queryByTestId('confirmations')).not.toBeInTheDocument();
    });

    it('historial legible con webhooks duplicados', async () => {
        setServer({
            vouchers: [listItem('issued')],
            history: history({
                status: 'issued',
                authorization: authorization(HASH_A, true),
                emission_requests: [emissionRequest('completed', { result_status: 'queued' })],
                webhook_events: [
                    { event: 'emitido', resource: 'x', attempt_number: 1, deliveries: 3, received_at: '2026-12-12T12:02:30Z', last_received_at: null },
                ],
            }),
        });
        renderPanel();
        const timeline = await screen.findByTestId('timeline');
        expect(timeline).toHaveTextContent('Emisión de prueba autorizada');
        expect(timeline).toHaveTextContent('Emisión solicitada');
        expect(timeline).toHaveTextContent('Aviso del proveedor: emitido');
        expect(timeline).toHaveTextContent('recibido 3 veces');
        expect(screen.getByTestId('issued')).toHaveTextContent('N.º 7');
    });

    it('nunca pide ni muestra credenciales', async () => {
        const { container } = renderPanel();
        await screen.findByTestId('confirmations');
        expect(container.querySelector('input[type="password"]')).toBeNull();
        expect(container.textContent ?? '').not.toMatch(/apitoken|usertoken|apikey|contraseña|token/i);
    });
});
