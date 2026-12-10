import { ReactNode } from 'react';
import { redirect } from 'next/navigation';

import { getSession } from '@/lib/auth';
import type { Session } from '@/lib/auth/types';
import { canEnterGestion } from '@/lib/gestion/access';

export default async function GestionLayout({ children }: { children: ReactNode }) {
    const session = await getSession();

    if (!session) {
        redirect('/entrar');
    }

    // Entrar depende de los módulos permitidos (y del plan), no solo del tablero.
    // Cada pantalla conserva su autorización; el tablero exige view_dashboard.
    if (!canEnterGestion(session as Session)) {
        redirect('/app/servicios');
    }

    return (
        <section className="space-y-6">{children}</section>
    );
}
