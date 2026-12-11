import { describe, expect, it } from 'vitest';

import {
    GESTION_DASHBOARD_PATH,
    canEnterGestion,
    canViewGestionDashboard,
    gestionHomePath,
    visibleReportTabs,
} from '@/lib/gestion/access';

// Mapas efectivos como los devuelve /auth/me (rol staff + valores por persona).
const SELLER = {
    view_dashboard: false, view_products: true, view_stock: true, view_sales: true, create_sales: true,
    view_quotes: true, create_quotes: true, view_orders: true, create_orders: true, edit_orders: true,
    view_customers: true, view_reports_sales: false, view_reports_products: false, view_reports_cash: false,
};
const DEPOT = { ...SELLER, create_quotes: false, edit_orders: false, deliver_orders: true, receive_stock: true, transfer_stock: true };
const ADMIN = { ...SELLER, view_dashboard: true, view_cash: true, view_finance: true, view_reports_cash: true };

function session(permissions: Record<string, boolean>, features: Record<string, boolean> = {}, enabled = ['gestion']) {
    return {
        permissions,
        features,
        services: { enabled, default: enabled[0] ?? null, available: [] },
    } as any;
}

describe('acceso a Gestión', () => {
    it('el vendedor sin tablero entra por sus módulos, a Ventas', () => {
        const s = session(SELLER);
        expect(canViewGestionDashboard(s)).toBe(false);
        expect(canEnterGestion(s)).toBe(true);
        expect(gestionHomePath(s)).toBe('/app/gestion/ventas');
    });

    it('depósito sin tablero también entra', () => {
        expect(canEnterGestion(session(DEPOT))).toBe(true);
        expect(gestionHomePath(session(DEPOT))).toBe('/app/gestion/ventas');
    });

    it('con tablero, el destino es el Resumen', () => {
        expect(gestionHomePath(session(ADMIN))).toBe(GESTION_DASHBOARD_PATH);
        expect(gestionHomePath(session({ view_dashboard: true }))).toBe(GESTION_DASHBOARD_PATH);
    });

    it('sin ningún módulo ni tablero no entra', () => {
        const s = session({ view_dashboard: false, manage_customer_notes: true });
        expect(canEnterGestion(s)).toBe(false);
        expect(gestionHomePath(s)).toBeNull();
    });

    it('sin el servicio Gestión no entra aunque tenga permisos', () => {
        expect(canEnterGestion(session(ADMIN, {}, ['menu_qr']))).toBe(false);
    });

    it('el plan manda: un módulo apagado no habilita la entrada ni es destino', () => {
        const onlyStock = { view_dashboard: false, view_stock: true, view_sales: true };
        const s = session(onlyStock, { sales: false });
        expect(gestionHomePath(s)).toBe('/app/gestion/stock');
        expect(canEnterGestion(session({ view_dashboard: false, view_sales: true }, { sales: false }))).toBe(false);
    });

    it('vender sin ver el listado alcanza para entrar a Ventas', () => {
        expect(gestionHomePath(session({ view_dashboard: false, create_sales: true }))).toBe('/app/gestion/ventas');
    });

    it('Reportes: Resumen solo con tablero; las demás pestañas por su permiso y el plan', () => {
        const withCash = session({ view_dashboard: false, view_reports_cash: true });
        expect(visibleReportTabs(withCash).map((t) => t.label)).toEqual(['Caja']);
        expect(gestionHomePath(withCash)).toBe('/app/gestion/reportes/caja');
        expect(visibleReportTabs(session({ view_dashboard: false, view_reports_cash: true }, { reports: false }))).toEqual([]);
        expect(visibleReportTabs(session(ADMIN)).map((t) => t.label)).toEqual(['Resumen', 'Caja']);
    });
});
