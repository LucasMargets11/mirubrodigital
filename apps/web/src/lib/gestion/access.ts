import type { Session } from '@/lib/auth/types';

/**
 * Acceso a Gestión Comercial.
 *
 * Entrar a `/app/gestion` depende de los permisos efectivos de sus módulos
 * (ya resueltos por la API para la membresía activa, incluidos los valores por
 * persona) y del plan (`features`), no solo de `view_dashboard`.
 * `view_dashboard` habilita únicamente el tablero (Resumen) y sus totales.
 * Cada pantalla conserva su propia autorización.
 *
 * La membresía activa la garantiza la sesión: con la membresía suspendida o
 * inactiva `/auth/me` responde 403 y no hay sesión.
 */

export const GESTION_DASHBOARD_PATH = '/app/gestion/dashboard';

type AccessSession = Pick<Session, 'permissions' | 'features' | 'services'>;

export type GestionSection = {
    href: string;
    /** Alcanza con cualquiera de estos permisos. */
    permissions: string[];
    /** Módulo del plan (`features[clave] === false` lo excluye). */
    feature?: string;
};

/** Secciones de Reportes, en orden. «Resumen» es el tablero. */
export const GESTION_REPORT_TABS: Array<{ href: string; label: string; permission: string; feature?: string }> = [
    { href: '/app/gestion/reportes', label: 'Resumen', permission: 'view_dashboard' },
    { href: '/app/gestion/reportes/ventas', label: 'Ventas', permission: 'view_reports_sales', feature: 'reports' },
    { href: '/app/gestion/reportes/pagos', label: 'Pagos', permission: 'view_reports_sales', feature: 'reports' },
    { href: '/app/gestion/reportes/caja', label: 'Caja', permission: 'view_reports_cash', feature: 'reports' },
    { href: '/app/gestion/reportes/productos', label: 'Productos', permission: 'view_reports_products', feature: 'reports' },
];

/**
 * Módulos de Gestión que habilitan la entrada, en el orden en que se elige el
 * destino de quien no ve el tablero (primero lo operativo).
 */
export const GESTION_SECTIONS: GestionSection[] = [
    { href: '/app/gestion/ventas', permissions: ['view_sales', 'create_sales'], feature: 'sales' },
    { href: '/app/gestion/ventas/pedidos', permissions: ['view_orders'], feature: 'orders' },
    { href: '/app/gestion/ventas/presupuestos', permissions: ['view_quotes'], feature: 'quotes' },
    { href: '/app/gestion/stock', permissions: ['view_stock'], feature: 'inventory' },
    { href: '/app/gestion/productos', permissions: ['view_products'], feature: 'products' },
    { href: '/app/gestion/facturas', permissions: ['view_invoices'], feature: 'invoices' },
    { href: '/app/gestion/finanzas', permissions: ['view_finance'], feature: 'treasury' },
    ...GESTION_REPORT_TABS.filter((tab) => tab.permission !== 'view_dashboard').map((tab) => ({
        href: tab.href,
        permissions: [tab.permission],
        feature: tab.feature,
    })),
    { href: '/app/gestion/configuracion', permissions: ['manage_commercial_settings'], feature: 'settings' },
];

function has(session: AccessSession, permission: string): boolean {
    return session.permissions?.[permission] === true;
}

function featureEnabled(session: AccessSession, feature?: string): boolean {
    if (!feature) return true;
    const features = session.features as Record<string, boolean | undefined> | undefined;
    return features?.[feature] !== false;
}

export function gestionServiceEnabled(session: AccessSession): boolean {
    return session.services?.enabled?.includes('gestion') ?? false;
}

export function canViewGestionDashboard(session: AccessSession): boolean {
    return has(session, 'view_dashboard');
}

export function allowedGestionSections(session: AccessSession): GestionSection[] {
    return GESTION_SECTIONS.filter(
        (section) => featureEnabled(session, section.feature) && section.permissions.some((perm) => has(session, perm)),
    );
}

export function visibleReportTabs(session: AccessSession) {
    return GESTION_REPORT_TABS.filter((tab) => has(session, tab.permission) && featureEnabled(session, tab.feature));
}

/** ¿Puede entrar a `/app/gestion`? Servicio habilitado y algún módulo permitido (o el tablero). */
export function canEnterGestion(session: AccessSession): boolean {
    if (!gestionServiceEnabled(session)) return false;
    return canViewGestionDashboard(session) || allowedGestionSections(session).length > 0;
}

/** Destino de entrada: el tablero si lo puede ver; si no, el primer módulo permitido. */
export function gestionHomePath(session: AccessSession): string | null {
    if (!canEnterGestion(session)) return null;
    if (canViewGestionDashboard(session)) return GESTION_DASHBOARD_PATH;
    return allowedGestionSections(session)[0]?.href ?? null;
}
