import { redirect } from 'next/navigation';

import { AccessMessage } from '@/components/app/access-message';
import { getSession } from '@/lib/auth';

import { MovementsClient } from './movements-client';

type PageProps = {
    searchParams?: Promise<Record<string, string | string[] | undefined>>;
};

export default async function StockMovementsPage({ searchParams }: PageProps) {
    const session = await getSession();
    if (!session) {
        redirect('/entrar');
    }
    if (session.features?.inventory === false) {
        return <AccessMessage title="Tu plan no incluye Stock" description="Actualizá el plan para habilitar inventario en tiempo real." />;
    }
    if (!(session.permissions?.view_stock ?? false)) {
        return <AccessMessage title="Sin acceso" description="Tu rol no puede ver el inventario." hint="Pedí acceso a un administrador" />;
    }
    const params = searchParams ? await searchParams : {};
    const initialLocationId = typeof params?.location === 'string' ? params.location : '';
    return <MovementsClient initialLocationId={initialLocationId} />;
}
