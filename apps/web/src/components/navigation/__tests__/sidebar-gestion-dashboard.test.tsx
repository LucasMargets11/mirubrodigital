import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { AnchorHTMLAttributes } from 'react';

// Gestión: «Resumen» (tablero) solo con view_dashboard; «Reportes» con
// cualquier pestaña permitida; los módulos según su propio permiso.

vi.mock('next/navigation', () => ({ usePathname: () => '/app/gestion/ventas' }));
vi.mock('next/link', () => ({
    __esModule: true,
    default: ({ href, children, ...props }: AnchorHTMLAttributes<HTMLAnchorElement> & { href: string }) => (
        <a href={href} {...props}>{children}</a>
    ),
}));
vi.mock('@/features/resto/hooks', () => ({
    useRestaurantOperationSettings: () => ({ data: undefined }),
    getEffectiveRestaurantOperationSettings: (value: unknown) => value,
}));
vi.mock('@/lib/auth/client', () => ({ logout: vi.fn() }));

import { Sidebar } from '@/components/navigation/sidebar';

class ResizeObserverMock {
    observe() {}
    unobserve() {}
    disconnect() {}
}
Object.defineProperty(globalThis, 'ResizeObserver', { writable: true, value: ResizeObserverMock });

const SELLER = {
    view_dashboard: false, view_products: true, view_stock: true, view_sales: true, create_sales: true,
    view_orders: true, view_quotes: true, view_customers: true,
};

const baseProps = {
    businessName: 'Pinturería Demo',
    service: 'gestion',
    features: { products: true, inventory: true, sales: true, orders: true, quotes: true, customers: true },
    permissions: SELLER,
    userName: 'Vendedor',
    role: 'staff',
    subscriptionStatus: 'active',
    subscriptionPlan: 'business',
} satisfies Parameters<typeof Sidebar>[0];

describe('Sidebar Gestión y tablero', () => {
    it('vendedor sin tablero: módulos visibles, sin Resumen ni Reportes', () => {
        render(<Sidebar {...baseProps} />);
        expect(screen.getByRole('link', { name: 'Ventas' })).toHaveAttribute('href', '/app/gestion/ventas');
        expect(screen.getByRole('link', { name: 'Pedidos' })).toHaveAttribute('href', '/app/gestion/ventas/pedidos');
        expect(screen.getByRole('link', { name: 'Stock' })).toHaveAttribute('href', '/app/gestion/stock');
        expect(screen.queryByRole('link', { name: 'Resumen' })).not.toBeInTheDocument();
        expect(screen.queryByRole('link', { name: 'Reportes' })).not.toBeInTheDocument();
    });

    it('Reportes aparece con un reporte permitido aunque no vea el tablero', () => {
        render(<Sidebar {...baseProps} permissions={{ ...SELLER, view_reports_cash: true }} />);
        expect(screen.getByRole('link', { name: 'Reportes' })).toHaveAttribute('href', '/app/gestion/reportes');
        expect(screen.queryByRole('link', { name: 'Resumen' })).not.toBeInTheDocument();
    });

    it('con tablero: Resumen y Reportes', () => {
        render(<Sidebar {...baseProps} permissions={{ ...SELLER, view_dashboard: true }} />);
        expect(screen.getByRole('link', { name: 'Resumen' })).toHaveAttribute('href', '/app/gestion/dashboard');
        expect(screen.getByRole('link', { name: 'Reportes' })).toHaveAttribute('href', '/app/gestion/reportes');
    });
});
