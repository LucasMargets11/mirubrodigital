// Regla compartida por servidor (layout de /pedidos/[id]) y cliente.
// Va en un módulo sin 'use client': el layout de servidor no puede invocar
// funciones de un módulo de cliente.
export function canCollectOrderPayment(session: {
    permissions?: Record<string, boolean> | null;
    features?: Record<string, boolean> | null;
} | null | undefined): boolean {
    if (!session) return false;
    if (!session.permissions?.manage_cash) return false;
    // Plan sin módulo de caja: la API responde plan_entitlement_required.
    return session.features?.cash !== false;
}
