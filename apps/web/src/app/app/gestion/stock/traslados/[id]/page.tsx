import { redirect } from 'next/navigation';

import { AccessMessage } from '@/components/app/access-message';
import { getSession } from '@/lib/auth';

import { TransferDetailClient } from './transfer-detail-client';

type PageProps = { params: Promise<{ id: string }> };

export default async function StockTransferDetailPage({ params }: PageProps) {
    const session = await getSession();
    if (!session) {
        redirect('/entrar');
    }
    if (!(session.permissions?.view_stock ?? false)) {
        return <AccessMessage title="Sin acceso" description="Tu rol no puede ver el inventario." hint="Pedí acceso a un administrador" />;
    }
    const { id } = await params;
    return <TransferDetailClient id={id} />;
}
