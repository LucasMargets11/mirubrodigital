import type { ProductSummary } from '../types';

/** Ubicación de stock (bloque B, `GET /api/v1/inventory/locations/`). */
export type StockLocation = {
    id: string;
    name: string;
    is_primary: boolean;
    is_active: boolean;
    created_at: string;
    updated_at: string;
};

/**
 * Columna de la consulta de inventario. `id: null` es la «Local principal»
 * virtual de un negocio que todavía no la materializó: es de lectura y nunca
 * se envía como `location_id`.
 */
export type StockByLocationColumn = {
    id: string | null;
    name: string;
    is_primary: boolean;
};

export type StockByLocationEntry = {
    location_id: string | null;
    location_name: string;
    is_primary: boolean;
    /** Cantidades como texto con 2 decimales ("13.00"). */
    physical_quantity: string;
    reserved_quantity: string;
    /** Físico − reservado. Puede ser negativo (faltante de reserva). */
    available_quantity: string;
    /** max(disponible, 0). */
    sellable_quantity: string;
};

export type PrimaryStockStatus = 'ok' | 'low' | 'out';

export type StockByLocationRow = {
    product: ProductSummary;
    /** Total físico del producto en el negocio. No cambia con el filtro de ubicación. */
    business_physical_quantity: string;
    /** Semáforo vigente, sobre el físico de la ubicación principal. */
    primary_status: PrimaryStockStatus;
    locations: StockByLocationEntry[];
};

export type StockByLocationResponse = {
    count: number;
    next: string | null;
    previous: string | null;
    location_id: string | null;
    locations: StockByLocationColumn[];
    results: StockByLocationRow[];
};

export type StockByLocationParams = {
    search?: string;
    category?: string | null;
    status?: string;
    locationId?: string;
    productIds?: string[];
    ordering?: 'name' | '-name';
    limit?: number;
    offset?: number;
};

export type StockTransferLine = {
    id: string;
    product: ProductSummary;
    quantity: string;
    out_movement_id: string;
    in_movement_id: string;
};

export type StockTransfer = {
    id: string;
    origin_location_id: string;
    origin_location_name: string;
    destination_location_id: string;
    destination_location_name: string;
    created_by_name: string | null;
    created_at: string;
    lines: StockTransferLine[];
};

export type StockTransferPayload = {
    origin_location_id: string;
    destination_location_id: string;
    idempotency_key: string;
    lines: { product_id: string; quantity: string }[];
};

export type StockMovementType = 'IN' | 'OUT' | 'ADJUST' | 'WASTE';

/** Movimiento con ubicación (bloque D). `unit_cost` solo llega con `view_purchases`. */
export type LocatedStockMovement = {
    id: string;
    product: ProductSummary;
    movement_type: StockMovementType;
    quantity: string;
    note: string;
    location_id: string | null;
    location_name: string | null;
    created_by_name: string | null;
    created_at: string;
    unit_cost?: string | null;
    replenishment_id?: string | null;
};

export type LocatedMovementPayload = {
    product_id: string;
    movement_type: StockMovementType;
    quantity: string;
    note?: string;
    /** Omitido = principal. Nunca la columna virtual. */
    location_id?: string;
};
