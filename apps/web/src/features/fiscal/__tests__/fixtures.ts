import type {
    AttemptSummary,
    EmissionRequestSummary,
    ReviewPackage,
    VoucherHistory,
    VoucherListItem,
    VoucherStatus,
} from '../types';

export const SALE_ID = '11111111-1111-1111-1111-111111111111';
export const VOUCHER_ID = '22222222-2222-2222-2222-222222222222';
export const AUTH_ID = '33333333-3333-3333-3333-333333333333';
export const REQUEST_ID = '44444444-4444-4444-4444-444444444444';
export const HASH_A = 'a'.repeat(60) + '0001';
export const HASH_B = 'b'.repeat(60) + '0002';

export function listItem(status: VoucherStatus = 'draft', id = VOUCHER_ID): VoucherListItem {
    return {
        id,
        sale: SALE_ID,
        kind: 'invoice',
        voucher_type: 'FACTURA B',
        status,
        point_of_sale_number: 1,
        external_reference: 'MR-ref',
        number: null,
        total: '1210.00',
        created_at: '2026-12-12T12:00:00Z',
    };
}

export function history(overrides: Partial<VoucherHistory> & { status?: VoucherStatus } = {}): VoucherHistory {
    const { status = 'draft', ...rest } = overrides;
    return {
        voucher: {
            id: VOUCHER_ID,
            sale: SALE_ID,
            kind: 'invoice',
            voucher_type: 'FACTURA B',
            status,
            status_label: status,
            point_of_sale_number: 1,
            external_reference: 'MR-ref',
            number: status === 'issued' ? 7 : null,
            cae: '',
            cae_due_date: null,
            fiscal_validity: status === 'issued' ? 'simulated' : '',
            fiscal_validity_label: '',
            payment_condition: 201,
            net_total: '1000.00',
            vat_total: '210.00',
            total: '1210.00',
            sale_total: '1210.00',
            dispatch_environment: status === 'draft' ? '' : 'dev',
            dispatch_count: status === 'draft' ? 0 : 1,
            last_dispatch_at: null,
            review_reason: status === 'review' ? 'reconcile_exhausted' : '',
            discard_reason: '',
            discarded_at: null,
            superseded_by: null,
            created_at: '2026-12-12T12:00:00Z',
            updated_at: '2026-12-12T12:00:00Z',
        },
        fiscal_validity_notice: 'Simulado (API DEV): sin validez fiscal',
        dev_emission_available: true,
        supersedes: [],
        reconciliation: {
            reconcilable: status === 'uncertain' || status === 'review' || status === 'queued',
            auto_count: 0,
            auto_max: 5,
            next_at: null,
            manual_requested_at: null,
            last_at: null,
            manual_min_interval_seconds: 60,
            manual_available_at: null,
        },
        authorization: null,
        active_emission_request: null,
        emission_requests: [],
        attempts: [],
        webhook_events: [],
        ...rest,
    };
}

export function authorization(hash = HASH_A, consumed = false) {
    return {
        id: AUTH_ID,
        environment: 'dev',
        request_sha256: hash,
        total: '1210.00',
        voucher_type: 'FACTURA B',
        point_of_sale_number: 1,
        billing_scope: 'products_services',
        confirmations: {},
        note: '',
        authorized_by: 'Persona Prueba',
        authorized_at: '2026-12-12T12:01:00Z',
        expires_at: '2099-12-12T14:01:00Z',
        consumed_at: consumed ? '2026-12-12T12:02:00Z' : null,
    };
}

export function emissionRequest(status: EmissionRequestSummary['status'], extra: Partial<EmissionRequestSummary> = {}): EmissionRequestSummary {
    return {
        id: REQUEST_ID,
        voucher: VOUCHER_ID,
        authorization: AUTH_ID,
        status,
        status_label: status,
        requested_by: 'Persona Prueba',
        created_at: '2026-12-12T12:02:00Z',
        claimed_at: status === 'pending' ? null : '2026-12-12T12:02:05Z',
        finished_at: status === 'pending' || status === 'processing' ? null : '2026-12-12T12:02:06Z',
        result_status: '',
        result_codes: [],
        attempt: null,
        ...extra,
    };
}

export function rejectedAttempt(): AttemptSummary {
    return {
        id: 'att-1',
        operation: 'encolar',
        environment: 'dev',
        outcome: 'provider_error',
        http_status: 200,
        duration_ms: 120,
        error_detail: '',
        created_at: '2026-12-12T12:02:06Z',
        provider: { errors: ['TFC-0000: dato inválido de prueba'], reference_echoed: true },
    };
}

export function review(hash = HASH_A): ReviewPackage {
    return {
        voucher: history().voucher,
        environment: 'dev',
        simulated: true,
        fiscal_validity_notice: 'Simulado (API DEV): sin validez fiscal',
        request: {
            cliente: { documento_tipo: 'DNI', documento_nro: '30111222', razon_social: 'Cliente Prueba', condicion_iva: 'CF' },
            comprobante: {
                fecha: '12/12/2026',
                vencimiento: '12/12/2026',
                tipo: 'FACTURA B',
                punto_venta: '1',
                total: '1210.00',
                detalle: [{ cantidad: '1', producto: { descripcion: 'Producto prueba', precio_unitario_sin_iva: '1000.00', alicuota: '21' } }],
            },
        },
        request_sha256: hash,
        calculation: { net_total: '1000.00', vat_total: '210.00', total: '1210.00' },
        rules: { payment_due_date: '', billing_scope: 'products_services', billing_period: '' },
        presend_issues: [],
        send_blockers: [{ code: 'emission_not_implemented', message: '' }],
        dev_emission_available: true,
        required_confirmations: [
            'plan_api_dev_confirmed',
            'arca_not_linked_confirmed',
            'responsable_inscripto_confirmed',
            'billing_scope_confirmed',
        ],
    };
}
