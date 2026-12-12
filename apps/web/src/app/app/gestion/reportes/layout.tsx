import { ReactNode } from 'react';
import { redirect } from 'next/navigation';

import { getSession } from '@/lib/auth';
import type { Session } from '@/lib/auth/types';
import { GESTION_REPORT_TABS, gestionHomePath } from '@/lib/gestion/access';

import { ReportesHeader } from './reportes-header';

type ReportsLayoutProps = {
    children: ReactNode;
};

// Pestañas compartidas con el control de acceso de Gestión (lib/gestion/access).
const subTabs = GESTION_REPORT_TABS;

export default async function ReportsLayout({ children }: ReportsLayoutProps) {
    const session = await getSession();

    if (!session) {
        redirect('/entrar');
    }

    const resolved = session as Session;
    const permissions = resolved.permissions ?? {};
    const features = resolved.features ?? {};
    
    const visibleTabs = subTabs.filter((tab) => {
        if (!permissions?.[tab.permission]) {
            return false;
        }
        if (tab.feature && features?.[tab.feature] === false) {
            return false;
        }
        return true;
    });

    if (visibleTabs.length === 0) {
        // Sin ninguna pestaña permitida: a la sección de Gestión que sí puede usar.
        redirect((gestionHomePath(resolved) ?? '/app/servicios') as any);
    }

    return (
        <section className="space-y-6">
            <ReportesHeader tabs={visibleTabs} />
            {children}
        </section>
    );
}
