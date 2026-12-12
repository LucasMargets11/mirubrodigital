import type { Order } from '../types';

/**
 * Respuesta de POST /api/v1/sales/orders/ y de GET /api/v1/sales/orders/{id}/
 * (OrderSerializer). Mismas claves que ORDER_DETAIL_KEYS en
 * services/api/src/apps/sales/tests/test_order_create_contract.py.
 * Datos ficticios: 2 × 1500 + (700 − 100) = 3600.
 */
export const ORDER_DETAIL_RESPONSE = {
    id: '6f1d1b2e-0000-4000-8000-00000000c0de',
    business: 7,
    number: 'O-000042',
    customer: '0b7f4c4e-0000-4000-8000-0000000c1e17',
    customer_name: 'Cliente ficticio',
    quote: null,
    sale: null,
    status: 'draft',
    status_display: 'Borrador',
    payment_status: 'pending',
    payment_status_display: 'Pendiente',
    order_date: '2026-12-10',
    estimated_delivery_date: null,
    subtotal: '3600.00',
    discount_total: '0.00',
    surcharge_total: '0.00',
    total: '3600.00',
    total_paid: '0.00',
    pending_balance: '3600.00',
    notes: '',
    metadata: {},
    created_by: 3,
    created_at: '2026-12-10T19:38:54.123456-03:00',
    updated_at: '2026-12-10T19:38:54.223456-03:00',
    deleted_at: null,
    items: [
        {
            id: 'i-1', product: 'p-a', product_sku: 'DEMO-A', product_name: 'Producto A (ficticio)',
            quantity: '2.00', unit_price: '1500.00', discount: '0.00', subtotal: '3000.00',
            reserved_quantity: '0.00', delivered_quantity: '0.00',
        },
        {
            id: 'i-2', product: 'p-b', product_sku: 'DEMO-B', product_name: 'Producto B (ficticio)',
            quantity: '1.00', unit_price: '700.00', discount: '100.00', subtotal: '600.00',
            reserved_quantity: '0.00', delivered_quantity: '0.00',
        },
    ],
    payments: [],
    history: [],
} as const;

export const ORDER_DETAIL_KEYS = [
    'business', 'created_at', 'created_by', 'customer', 'customer_name', 'deleted_at', 'discount_total',
    'estimated_delivery_date', 'history', 'id', 'items', 'metadata', 'notes', 'number', 'order_date',
    'payment_status', 'payment_status_display', 'payments', 'pending_balance', 'quote', 'sale', 'status',
    'status_display', 'subtotal', 'surcharge_total', 'total', 'total_paid', 'updated_at',
];

export const orderFixture = (overrides: Record<string, unknown> = {}): Order =>
    ({ ...ORDER_DETAIL_RESPONSE, ...overrides }) as unknown as Order;
