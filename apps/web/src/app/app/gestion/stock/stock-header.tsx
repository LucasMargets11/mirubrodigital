"use client";

import { AppPageHeader } from '@/components/navigation/app-page-header';
import { ModuleTabs, type ModuleTab } from '@/components/navigation/module-tabs';

const STOCK_TABS: ModuleTab[] = [
    { href: '/app/gestion/stock', label: 'Inventario', exact: true },
    { href: '/app/gestion/stock/movimientos', label: 'Movimientos' },
    { href: '/app/gestion/stock/traslados', label: 'Traslados' },
    { href: '/app/gestion/stock/ubicaciones', label: 'Ubicaciones' },
    { href: '/app/gestion/stock/compras', label: 'Compras' },
    { href: '/app/gestion/stock/importar', label: 'Importar' },
    { href: '/app/gestion/stock/valorizacion', label: 'Valorización' },
];

export function StockHeader() {
    return (
        <div className="space-y-4">
            <AppPageHeader
                title="Stock"
                description="Gestioná inventario por ubicación, movimientos, traslados, compras, importaciones y valorización."
            />
            <ModuleTabs
                tabs={STOCK_TABS}
                ariaLabel="Secciones de Stock"
            />
        </div>
    );
}
