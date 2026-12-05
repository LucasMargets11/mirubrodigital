import { redirect } from 'next/navigation';

import { AccessMessage } from '@/components/app/access-message';
import { getSession } from '@/lib/auth';

import { TransfersClient } from './transfers-client';

export default async function StockTransfersPage() {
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
    const canTransfer = session.permissions?.transfer_stock ?? session.permissions?.manage_stock ?? false;
    return <TransfersClient canTransfer={canTransfer} />;
}
