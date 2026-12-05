import { redirect } from 'next/navigation';

import { AccessMessage } from '@/components/app/access-message';
import { RegistersAdmin } from '@/features/cash/components/registers-admin';
import { getSession } from '@/lib/auth';
import type { Session } from '@/lib/auth/types';

export default async function OperacionCajaCajasPage() {
    const session = await getSession();

    if (!session) {
        redirect('/entrar');
    }

    const resolvedSession = session as Session;
    // A13: administrar cajas exige `manage_settings`; operar la caja
    // (`manage_cash`) no alcanza. El servidor valida lo mismo.
    const canManage = resolvedSession.permissions?.manage_settings ?? false;

    if (!canManage) {
        return (
            <AccessMessage
                title="No podés administrar cajas"
                description="Tu rol puede operar la caja, pero no crear ni desactivar cajas."
                hint="Pedile acceso a un administrador"
            />
        );
    }

    return <RegistersAdmin canManage={canManage} />;
}
