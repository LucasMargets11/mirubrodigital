import { beforeEach, describe, expect, it, vi } from 'vitest';

// Rutas de servidor de Gestión: entrada al layout, Resumen (tablero) y Resumen
// de Reportes. redirect() de Next corta la ejecución lanzando; acá se simula.

const sessionRef: { current: any } = { current: null };
const fetched: string[] = [];

vi.mock('next/navigation', () => ({
    redirect: (to: string) => {
        throw new Error(`REDIRECT:${to}`);
    },
}));
vi.mock('@/lib/auth', () => ({ getSession: async () => sessionRef.current }));
vi.mock('@/lib/api/server', () => ({
    serverApiFetch: async (url: string) => {
        fetched.push(url);
        return null;
    },
}));
vi.mock('@/app/app/gestion/dashboard/dashboard-client', () => ({ DashboardClient: () => null }));
vi.mock('@/app/app/gestion/reportes/summary-client', () => ({ ReportsSummaryClient: () => null }));
vi.mock('@/app/app/gestion/reportes/reportes-header', () => ({ ReportesHeader: () => null }));

import GestionLayout from '@/app/app/gestion/layout';
import GestionDashboardPage from '@/app/app/gestion/dashboard/page';
import ReportsSummaryPage from '@/app/app/gestion/reportes/page';
import ReportsLayout from '@/app/app/gestion/reportes/layout';

const SELLER = {
    view_dashboard: false, view_products: true, view_stock: true, view_sales: true, create_sales: true,
    view_orders: true, create_orders: true, view_quotes: true, view_customers: true,
};

function makeSession(permissions: Record<string, boolean>, features: Record<string, boolean> = {}) {
    return {
        permissions,
        features,
        services: { enabled: ['gestion'], default: 'gestion', available: [] },
        subscription: { plan: 'business', status: 'active' },
    };
}

async function outcome(run: () => Promise<unknown>): Promise<string> {
    try {
        await run();
        return 'RENDER';
    } catch (error) {
        return (error as Error).message;
    }
}

describe('rutas de Gestión según el tablero', () => {
    beforeEach(() => {
        fetched.length = 0;
    });

    it('sin sesión (p. ej. membresía suspendida: /auth/me da 403) va a /entrar', async () => {
        sessionRef.current = null;
        expect(await outcome(() => GestionLayout({ children: null }))).toBe('REDIRECT:/entrar');
        expect(await outcome(() => GestionDashboardPage())).toBe('REDIRECT:/entrar');
    });

    it('el vendedor sin tablero entra a Gestión (antes lo mandaba a Servicios)', async () => {
        sessionRef.current = makeSession(SELLER);
        expect(await outcome(() => GestionLayout({ children: null }))).toBe('RENDER');
    });

    it('el vendedor que abre el Resumen por URL va a Ventas sin pedir totales', async () => {
        sessionRef.current = makeSession(SELLER);
        expect(await outcome(() => GestionDashboardPage())).toBe('REDIRECT:/app/gestion/ventas');
        expect(fetched).toEqual([]);
    });

    it('Resumen de Reportes por URL sin tablero: primera pestaña permitida', async () => {
        sessionRef.current = makeSession({ ...SELLER, view_reports_sales: true });
        expect(await outcome(() => ReportsSummaryPage())).toBe('REDIRECT:/app/gestion/reportes/ventas');
    });

    it('sin módulos de Gestión ni tablero sigue yendo a Servicios', async () => {
        sessionRef.current = makeSession({ view_dashboard: false });
        expect(await outcome(() => GestionLayout({ children: null }))).toBe('REDIRECT:/app/servicios');
        expect(await outcome(() => GestionDashboardPage())).toBe('REDIRECT:/app/servicios');
    });

    it('dueño o persona con tablero conservan el Resumen', async () => {
        sessionRef.current = makeSession({ ...SELLER, view_dashboard: true });
        expect(await outcome(() => GestionLayout({ children: null }))).toBe('RENDER');
        expect(await outcome(() => GestionDashboardPage())).toBe('RENDER');
        expect(await outcome(() => ReportsSummaryPage())).toBe('RENDER');
        expect(fetched).toContain('/api/v1/inventory/summary/');
    });
    it('Reportes sin ninguna pestaña permitida: a la sección permitida, no un callejón', async () => {
        sessionRef.current = makeSession(SELLER);
        expect(await outcome(() => ReportsLayout({ children: null }))).toBe('REDIRECT:/app/gestion/ventas');
        sessionRef.current = makeSession({ ...SELLER, view_reports_cash: true });
        expect(await outcome(() => ReportsLayout({ children: null }))).toBe('RENDER');
    });
});
