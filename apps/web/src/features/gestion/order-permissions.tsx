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
    /** «Confirmar Pedido»: confirm_orders, el mismo permiso que exige la API. */
    canConfirm: boolean;
};

const OrderDetailPermissionsContext = createContext<OrderDetailPermissions>({ canCollectPayment: false, canConfirm: false });

export function OrderDetailPermissionsProvider({ value, children }: { value: OrderDetailPermissions; children: ReactNode }) {
    return <OrderDetailPermissionsContext.Provider value={value}>{children}</OrderDetailPermissionsContext.Provider>;
}

export function useOrderDetailPermissions(): OrderDetailPermissions {
    return useContext(OrderDetailPermissionsContext);
}
