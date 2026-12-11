'use client';

import { createContext, useContext, type ReactNode } from 'react';

/**
 * Permisos de la sesión que usa el detalle de un pedido (componente cliente).
 * Los resuelve el layout de servidor de /pedidos/[id] con getSession(); la API
 * vuelve a validar todo (esto solo decide qué se muestra).
 */
export type OrderDetailPermissions = {
    /** Cobrar: manage_cash (mismo permiso que la caja) y módulo de caja del plan. */
    canCollectPayment: boolean;
};

const OrderDetailPermissionsContext = createContext<OrderDetailPermissions>({ canCollectPayment: false });

export function OrderDetailPermissionsProvider({ value, children }: { value: OrderDetailPermissions; children: ReactNode }) {
    return <OrderDetailPermissionsContext.Provider value={value}>{children}</OrderDetailPermissionsContext.Provider>;
}

export function useOrderDetailPermissions(): OrderDetailPermissions {
    return useContext(OrderDetailPermissionsContext);
}

export function canCollectOrderPayment(session: {
    permissions?: Record<string, boolean> | null;
    features?: Record<string, boolean> | null;
} | null | undefined): boolean {
    if (!session) return false;
    if (!session.permissions?.manage_cash) return false;
    // Plan sin módulo de caja: la API responde plan_entitlement_required.
    return session.features?.cash !== false;
}
