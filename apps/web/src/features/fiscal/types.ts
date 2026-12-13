// Tipos de la API fiscal (emisión simulada en API DEV, incremento 4).
// Reflejan las respuestas saneadas del servidor: nunca traen credenciales,
// tokens ni cuerpos crudos del proveedor.

export type VoucherStatus =
    | 'draft'
    | 'discarded'
    | 'sending'
    | 'queued'
    | 'issued'
    | 'rejected'
    | 'uncertain'
    | 'review'
    | 'not_issued';

export type EmissionRequestStatus = 'pending' | 'processing' | 'completed' | 'blocked' | 'interrupted';

export type FiscalIssue = { code: string; message: string; [key: string]: unknown };

export type VoucherListItem = {
    id: string;
    sale: string;
    kind: string;
    voucher_type: string;
    status: VoucherStatus;
    point_of_sale_number: number | null;
    external_reference: string;
    number: number | null;
    total: string;
    created_at: string;
};

export type VoucherSummary = {
    id: string;
    sale: string;
    kind: string;
    voucher_type: string;
    status: VoucherStatus;
    status_label: string;
    point_of_sale_number: number | null;
    external_reference: string;
    number: number | null;
    cae: string;
    cae_due_date: string | null;
    fiscal_validity: string;
    fiscal_validity_label: string;
    payment_condition: number | null;
    net_total: string;
    vat_total: string;
    total: string;
    sale_total: string;
    dispatch_environment: string;
    dispatch_count: number;
    last_dispatch_at: string | null;
    review_reason: string;
    discard_reason: string;
    discarded_at: string | null;
    superseded_by: string | null;
    created_at: string | null;
    updated_at: string | null;
};

export type ReconciliationSummary = {
    reconcilable: boolean;
    auto_count: number;
    auto_max: number;
    next_at: string | null;
    manual_requested_at: string | null;
    last_at: string | null;
    manual_min_interval_seconds: number;
    manual_available_at: string | null;
};

export type AuthorizationSummary = {
    id: string;
    environment: string;
    request_sha256: string;
    total: string;
    voucher_type: string;
    point_of_sale_number: number;
    billing_scope: string;
    confirmations: Record<string, boolean>;
    note: string;
    authorized_by: string;
    authorized_at: string | null;
    expires_at: string | null;
    consumed_at: string | null;
};

export type EmissionRequestSummary = {
    id: string;
    voucher: string;
    authorization: string;
    status: EmissionRequestStatus;
    status_label: string;
    requested_by: string;
    created_at: string | null;
    claimed_at: string | null;
    finished_at: string | null;
    result_status: string;
    result_codes: string[];
    attempt: string | null;
};

export type AttemptSummary = {
    id: string;
    operation: 'numeracion' | 'encolar' | 'conciliar' | string;
    environment: string;
    outcome: string;
    http_status: number | null;
    duration_ms: number | null;
    error_detail: string;
    created_at: string | null;
    /** Quien pidió la operación (vacío en conciliaciones automáticas). */
    requested_by?: string;
    /** Conciliación manual que generó este intento, si hubo. */
    reconcile_request?: string | null;
    provider?: {
        errors?: string[];
        reference_echoed?: boolean;
        matches?: Array<{
            status: string;
            voucher_type: string;
            point_of_sale: string;
            number: string;
            total: string;
            cae_present: boolean;
        }>;
        [key: string]: unknown;
    };
};

export type WebhookEventSummary = {
    event: string;
    resource: string;
    attempt_number: number | null;
    deliveries: number;
    received_at: string | null;
    last_received_at: string | null;
};

export type VoucherHistory = {
    voucher: VoucherSummary;
    fiscal_validity_notice: string;
    dev_emission_available: boolean;
    supersedes: string[];
    reconciliation: ReconciliationSummary;
    authorization: AuthorizationSummary | null;
    active_emission_request: string | null;
    emission_requests: EmissionRequestSummary[];
    attempts: AttemptSummary[];
    reconcile_requests?: ReconcileRequestSummary[];
    webhook_events: WebhookEventSummary[];
};

export type ReconcileRequestSummary = {
    id: string;
    status: 'pending' | 'completed' | 'not_run' | string;
    status_label: string;
    requested_by: string;
    requested_at: string | null;
    voucher_status_before: string;
    voucher_status_after: string;
    attempt: string | null;
    finished_at: string | null;
    result_codes: string[];
};

export type EnqueueRequestPreview = {
    cliente?: {
        documento_tipo?: string;
        documento_nro?: string;
        razon_social?: string;
        domicilio?: string;
        condicion_iva?: string;
        condicion_pago?: string;
    };
    comprobante?: {
        fecha?: string;
        vencimiento?: string;
        tipo?: string;
        punto_venta?: string;
        moneda?: string;
        total?: string;
        bonificacion?: string;
        periodo_facturado_desde?: string;
        periodo_facturado_hasta?: string;
        detalle?: Array<{
            cantidad?: string | number;
            producto?: {
                descripcion?: string;
                precio_unitario_sin_iva?: string | number;
                alicuota?: string | number;
            };
        }>;
    };
};

export type ReviewPackage = {
    voucher: VoucherSummary;
    environment: string;
    simulated: boolean;
    fiscal_validity_notice: string;
    request: EnqueueRequestPreview;
    request_sha256: string;
    calculation: {
        net_total?: string;
        vat_total?: string;
        total?: string;
        vat?: Record<string, string>;
    } | null;
    rules: { payment_due_date: string; billing_scope: string; billing_period: string };
    presend_issues: FiscalIssue[];
    send_blockers: FiscalIssue[];
    dev_emission_available: boolean;
    required_confirmations: string[];
};

export type PrepareResponse = {
    prepared: boolean;
    dev_emission_available: boolean;
    voucher_type: string | null;
    blocking: FiscalIssue[];
    warnings: FiscalIssue[];
    voucher?: { id: string };
    review?: ReviewPackage;
};

export type DevConfirmations = {
    plan_api_dev_confirmed: boolean;
    arca_not_linked_confirmed: boolean;
    responsable_inscripto_confirmed: boolean;
    billing_scope_confirmed: boolean;
};

/** Cuerpo de error de las rutas fiscales: `{code, codes, message}`. */
export type FiscalErrorBody = { code?: string; codes?: string[]; message?: string; blocking?: FiscalIssue[] };
