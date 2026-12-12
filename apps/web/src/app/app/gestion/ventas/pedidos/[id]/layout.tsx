import type { ReactNode } from 'react';

import { canCollectOrderPayment, canConfirmOrder } from '@/features/gestion/order-payment-access';
import { OrderDetailPermissionsProvider } from '@/features/gestion/order-permissions';
import { getSession } from '@/lib/auth';

// El detalle del pedido es un componente cliente: los permisos de la sesión se
// resuelven acá (servidor) y se le pasan por contexto. La API valida igual.
export default async function OrderDetailLayout({ children }: { children: ReactNode }) {
    const session = await getSession();
    return (
        <OrderDetailPermissionsProvider value={{ canCollectPayment: canCollectOrderPayment(session), canConfirm: canConfirmOrder(session) }}>
            {children}
        </OrderDetailPermissionsProvider>
    );
}
