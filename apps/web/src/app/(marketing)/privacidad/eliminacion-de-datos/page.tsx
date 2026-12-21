import type { Metadata } from 'next';
import { Suspense } from 'react';

import { DeletionStatus } from './deletion-status';

// PROD-14 PR 3: página de estado de una solicitud de eliminación de datos
// recibida desde Meta (Data Deletion Request Callback). Meta muestra al
// usuario el enlace con `?codigo=` que devuelve el callback.
export const metadata: Metadata = {
    title: 'Estado de tu solicitud de eliminación de datos | Mi Rubro',
    robots: { index: false, follow: false },
};

export default function EliminacionDeDatosPage() {
    return (
        <Suspense fallback={null}>
            <DeletionStatus />
        </Suspense>
    );
}
