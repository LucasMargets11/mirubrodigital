import type { CustomerSummary } from '@/features/customers/types';

export type ProductCategory = {
    id: string;
    name: string;
    is_active: boolean;
    products_count: number;
    created_at: string;
    updated_at: string;
};

export type ProductCategorySummary = {
    id: string;
    name: string;
};

export type Product = {
    id: string;
    category: ProductCategorySummary | null;
    category_id?: string | null;
    name: string;
    sku: string | null;
    barcode: string | null;
    cost?: string;
    price: string;
    stock_min: string;
    /** Físico en la ubicación principal. */
    stock_quantity?: string | null;
    /** Bloque A: reservado por pedidos confirmados. */
    reserved_quantity?: string | number | null;
    /** Bloque A: físico − reservado (puede ser negativo). */
    available_quantity?: string | number | null;
    /** Bloque A: max(físico − reservado, 0), lo vendible. */
    sellable_quantity?: string | number | null;
    is_active: boolean;
    /** IMP-1: precio no aprobado todavía (importación). No se puede activar ni vender. */
    price_pending?: boolean;
    /** IMP-1: costo no aprobado todavía. Ausente sin manage_products. */
    cost_pending?: boolean;
    created_at: string;
    updated_at: string;
};

export type ProductSummary = {
    id: string;
    category: ProductCategorySummary | null;
    name: string;
    sku: string | null;
    barcode: string | null;
    stock_min: string;
    is_active: boolean;
};

export type ProductStock = {
    id: number;
    product: ProductSummary;
    /** Físico en la ubicación principal. `status` se calcula sobre este valor. */
    quantity: string;
    /** Bloque A: reservado por pedidos confirmados. */
    reserved_quantity?: string;
    /** Bloque A: físico − reservado. Puede ser negativo (faltante de reserva). */
    available_quantity?: string;
    /** Bloque A: max(físico − reservado, 0), lo que Caja puede vender. */
    sellable_quantity?: string;
    status: 'ok' | 'low' | 'out';
    updated_at: string;
};

export type StockMovement = {
    id: string;
    product: ProductSummary;
    movement_type: 'IN' | 'OUT' | 'ADJUST' | 'WASTE';
    quantity: string;
    note: string;
    created_at: string;
};

export type ProductPayload = {
    category_id?: string | null;
    name: string;
    sku?: string;
    barcode?: string;
    cost: number;
    price: number;
    stock_min: number;
    is_active?: boolean;
};

export type StockMovementPayload = {
    product_id: string;
    movement_type: StockMovement['movement_type'];
    quantity: number;
    note?: string;
};

export type SaleStatus = 'completed' | 'cancelled';
export type PaymentMethod = 'cash' | 'transfer' | 'card' | 'other';

export type SaleItem = {
    id: string;
    product_id?: string | null;
    product_name: string;
    quantity: string;
    unit_price: string;
    line_total: string;
};

export type SaleInvoiceSummary = {
    id: string;
    full_number: string;
    status: 'issued' | 'voided';
};

export type SalePayment = {
    id: string;
    method: 'cash' | 'debit' | 'credit' | 'transfer' | 'wallet' | 'account' | 'other';
    method_label?: string;
    amount: string;
    reference: string;
    created_at: string;
};

export type Sale = {
    id: string;
    number: number;
    status: SaleStatus;
    status_label: string;
    payment_method: PaymentMethod;
    payment_method_label: string;
    customer_id: string | null;
    customer_name: string | null;
    customer?: CustomerSummary | null;
    cash_session_id?: string | null;
    subtotal: string;
    discount: string;
    total: string;
    notes: string;
    created_at: string;
    items_count?: number;
    items?: SaleItem[];
    invoice?: SaleInvoiceSummary | null;
    paid_total?: string;
    balance?: string;
    payments?: SalePayment[];
};

export type SalesFilters = {
    search?: string;
    status?: string;
    payment_method?: string;
    date_from?: string;
    date_to?: string;
};

export type SaleItemPayload = {
    product_id: string;
    quantity: number;
    unit_price?: number;
};

export type SalePayload = {
    customer_id?: string | null;
    payment_method: PaymentMethod;
    discount?: number;
    notes?: string;
    items: SaleItemPayload[];
    cash_session_id?: string | null;
};

/**
 * Bloque VAL — valorización FÍSICA (incluye lo reservado) a precio y costo
 * actuales del catálogo. Importes en string con 2 decimales: cada saldo
 * producto × ubicación se redondea a centavos y todo lo demás es suma de esos
 * importes, así que fila, desglose y total cierran sin recalcular en el
 * navegador. Los campos de costo solo llegan con `manage_products`.
 */
export type InventoryValuationItem = {
    product_id: string;
    name: string;
    sku: string | null;
    is_active: boolean;
    /** Físico del alcance (negocio o ubicación). */
    qty: string;
    price: string;
    sale_value: string;
    stock_min: string;
    status: 'ok' | 'low' | 'out';
    negative_stock: boolean;
    missing_price: boolean;
    cost?: string;
    cost_value?: string;
    potential_profit?: string;
    margin_pct?: string | null;
    missing_cost?: boolean;
};

export type InventoryValuationTotals = {
    total_cost_value: string | null;
    total_sale_value: string;
    total_potential_profit: string | null;
    items_count: number;
};

export type InventoryValuationScope = {
    type: 'business' | 'location';
    location_id: string | null;
    location_name: string | null;
    active_locations_count: number;
};

export type InventoryValuationLocationTotal = {
    location_id: string;
    location_name: string;
    is_primary: boolean;
    total_sale_value: string;
    total_cost_value: string | null;
    total_potential_profit: string | null;
};

export type InventoryValuationAnomalies = {
    negative_items_count: number;
    negative_sale_value: string;
    negative_cost_value: string | null;
    missing_cost_items_count: number | null;
    missing_price_items_count: number;
    inactive_with_stock_count: number;
};

export type InventoryValuationResponse = {
    scope: InventoryValuationScope;
    totals: InventoryValuationTotals;
    by_location: InventoryValuationLocationTotal[];
    anomalies: InventoryValuationAnomalies;
    pagination: { count: number; limit: number; offset: number };
    items: InventoryValuationItem[];
};

export type InventoryValuationFilters = {
    search?: string;
    status?: string;
    sort?: 'profit_desc' | 'sale_value_desc' | 'qty_desc' | 'name_asc';
    /** Oculta los productos en cero del alcance; conserva los negativos. */
    hideZero?: boolean;
    active?: 'true' | 'false' | 'all';
    /** Vacío = todo el negocio. */
    locationId?: string;
    limit?: number;
    offset?: number;
};

export type InventorySummaryStats = {
    total_products: number;
    low_stock: number;
    out_of_stock: number;
    healthy_products: number;
    healthy_ratio: number | null;
    low_ratio: number | null;
    out_ratio: number | null;
};

export type SalesTodaySummary = {
    total_amount: string;
    orders_count: number;
    average_ticket: string;
};

export type SaleTimelineItem = {
    id: string;
    number: number;
    status: SaleStatus;
    payment_method: PaymentMethod;
    total: string;
    created_at: string;
    customer_name: string | null;
};

export type TopProductMetric = {
    product_id: string | null;
    name: string;
    total_qty: string;
    total_sales: string;
};

export type CommercialSettings = {
    allow_sell_without_stock: boolean;
    block_sales_if_no_open_cash_session: boolean;
    require_customer_for_sales: boolean;
    allow_negative_price_or_discount: boolean;
    warn_on_low_stock_threshold_enabled: boolean;
    low_stock_threshold_default: number;
    enable_sales_notes: boolean;
    enable_receipts: boolean;
};

/**
 * Reglas que el servidor aplica al crear una venta. GET
 * /api/v1/commercial/sale-rules/ las expone en lectura a quien puede vender
 * (`create_sales`), sin el resto de la configuración comercial.
 */
export type SaleRules = Pick<
    CommercialSettings,
    | 'require_customer_for_sales'
    | 'block_sales_if_no_open_cash_session'
    | 'allow_sell_without_stock'
    | 'allow_negative_price_or_discount'
>;

// Quotes (Presupuestos)
export type QuoteStatus = 'draft' | 'sent' | 'accepted' | 'rejected' | 'expired' | 'converted';

export type QuoteItem = {
    id: string;
    product_id?: string | null;
    product_name: string;
    quantity: string;
    unit_price: string;
    discount: string;
    total_line: string;
};

export type Quote = {
    id: string;
    number: string;
    status: QuoteStatus;
    status_label: string;
    customer_id: string | null;
    customer_name: string | null;
    customer?: CustomerSummary | null;
    customer_email: string;
    customer_phone: string;
    valid_until: string | null;
    notes: string;
    terms: string;
    currency: string;
    subtotal: string;
    discount_total: string;
    tax_total: string;
    total: string;
    created_by?: string | null;
    created_by_name?: string | null;
    created_at: string;
    updated_at: string;
    sent_at: string | null;
    items_count?: number;
    items?: QuoteItem[];
};

export type QuotesFilters = {
    search?: string;
    status?: string;
    date_from?: string;
    date_to?: string;
    ordering?: string;
};

export type QuoteItemPayload = {
    product_id?: string | null;
    name: string;
    quantity: number;
    unit_price: number;
    discount?: number;
};

export type QuotePayload = {
    customer_id?: string | null;
    customer_name?: string;
    customer_email?: string;
    customer_phone?: string;
    valid_until?: string | null;
    notes?: string;
    terms?: string;
    currency?: string;
    document_series_id?: string;
    items: QuoteItemPayload[];
};

export type OrderStatus = 'draft' | 'pending_confirmation' | 'confirmed' | 'in_preparation' | 'ready_for_delivery' | 'delivered' | 'cancelled';
export type OrderPaymentStatus = 'pending' | 'partial' | 'paid';

export type OrderItem = {
    id: string;
    product: string; // product id
    product_sku?: string;
    product_name: string;
    description: string;
    unit_price: string;
    quantity: string;
    discount: string;
    subtotal: string;
    reserved_quantity: string;
    delivered_quantity: string;
};

export type OrderPayment = {
    id: string;
    amount: string;
    payment_date: string;
    payment_method: string;
    notes?: string;
};

export type OrderHistory = {
    id: string;
    action: string;
    from_status?: string;
    to_status?: string;
    user_name: string;
    created_at: string;
};

export type Order = {
    id: string;
    number: string;
    customer: string; // ID
    customer_name: string;
    status: OrderStatus;
    status_display?: string;
    payment_status: OrderPaymentStatus;
    payment_status_display?: string;
    total: string;
    total_paid: string;
    pending_balance: string;
    order_date: string;
    estimated_delivery_date?: string;
    items_count?: number;
    created_at: string;

    // Detailed (GET /sales/orders/{id}/ y respuesta de POST /sales/orders/)
    subtotal?: string;
    discount_total?: string;
    surcharge_total?: string;
    items?: OrderItem[];
    payments?: OrderPayment[];
    history?: OrderHistory[];
    notes?: string;
    quote?: string | null;
    sale?: string | null;
};

export type CreateOrderPayload = {
    customer: string;
    items: { product_id: string; quantity: number | string; unit_price?: number | string; discount?: number | string }[];
    notes?: string;
    estimated_delivery_date?: string;
    quote?: string;
};

export type OrdersFilters = {
    search?: string;
    status?: string;
    payment_status?: string;
    date_from?: string;
    date_to?: string;
    page?: number;
    limit?: number;
};

// Business Configuration Models

export type TaxIdType = 'cuit' | 'cuil' | 'dni' | 'other';
export type VatCondition = 'responsable_inscripto' | 'monotributo' | 'exento' | 'consumidor_final' | 'no_responsable';

export type BusinessBillingProfile = {
    id: string;
    business: string;
    legal_name: string;
    trade_name: string;
    tax_id_type: TaxIdType;
    tax_id_type_display: string;
    tax_id: string;
    vat_condition: VatCondition;
    vat_condition_display: string;
    iibb: string;
    activity_start_date: string | null;
    commercial_address: string;
    fiscal_address: string;
    phone: string;
    email: string;
    website: string;
    is_complete: boolean;
    created_at: string;
    updated_at: string;
};

export type BusinessBillingProfilePayload = {
    legal_name?: string;
    trade_name?: string;
    tax_id_type?: TaxIdType;
    tax_id?: string;
    vat_condition?: VatCondition;
    iibb?: string;
    activity_start_date?: string | null;
    commercial_address?: string;
    fiscal_address?: string;
    phone?: string;
    email?: string;
    website?: string;
};

export type BusinessBranding = {
    id: string;
    business: string;
    logo_horizontal: string | null;
    logo_horizontal_url: string | null;
    logo_square: string | null;
    logo_square_url: string | null;
    accent_color: string;
    /** Slice 6D: WhatsApp público (normalizado `+<E.164>` por el backend). */
    whatsapp_phone?: string;
    created_at: string;
    updated_at: string;
};

export type BusinessBrandingPayload = {
    accent_color?: string;
    whatsapp_phone?: string;
};

export type DocumentType = 'invoice' | 'quote' | 'receipt' | 'credit_note' | 'debit_note' | 'delivery_note';
export type DocumentLetter = 'A' | 'B' | 'C' | 'E' | 'M' | 'X' | 'P';

export type DocumentSeries = {
    id: string;
    business: string;
    business_name: string;
    document_type: DocumentType;
    document_type_display: string;
    letter: DocumentLetter;
    prefix: string;
    suffix: string;
    point_of_sale: number;
    next_number: number;
    is_active: boolean;
    is_default: boolean;
    branch: string | null;
    created_at: string;
    updated_at: string;
};

export type DocumentSeriesPayload = {
    document_type: DocumentType;
    letter: DocumentLetter;
    prefix?: string;
    suffix?: string;
    point_of_sale?: number;
    is_active?: boolean;
    is_default?: boolean;
    branch?: string | null;
};
