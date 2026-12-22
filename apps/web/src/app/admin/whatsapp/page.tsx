import { Metadata } from 'next';

import { getAdminSession, getAdminWhatsAppList, getAdminWhatsAppOverview } from '@/lib/admin';
import { AdminPageHeader } from '@/components/admin/admin-page-header';
import { WHATSAPP_OPS_TABS, type WhatsAppOpsTab } from '@/lib/admin/whatsapp';
import { WhatsAppOpsContent } from './whatsapp-ops-content';

export const metadata: Metadata = {
  title: 'WhatsApp | Mi Rubro Admin',
};

type Props = {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
};

/** Pestaña → endpoint del backend y filtros que acepta (el resto se descarta). */
const TAB_SOURCES: Partial<Record<WhatsAppOpsTab, { endpoint: string; params: string[] }>> = {
  conexiones: { endpoint: 'channels', params: ['status', 'origin', 'attention', 'search', 'page'] },
  altas: { endpoint: 'signups', params: ['state', 'search', 'page'] },
  desconexiones: { endpoint: 'disconnections', params: ['state', 'search', 'page'] },
  credenciales: { endpoint: 'credential-incidents', params: ['state', 'search', 'page'] },
  aislamiento: { endpoint: 'isolation', params: [] },
  eliminacion: { endpoint: 'deletion-requests', params: ['state', 'page', 'pstate', 'pkind', 'ppage'] },
  auditoria: { endpoint: 'audit', params: ['action', 'search', 'page'] },
};

export default async function AdminWhatsAppPage({ searchParams }: Props) {
  const raw = await searchParams;
  const params: Record<string, string> = {};
  for (const [key, value] of Object.entries(raw)) {
    if (typeof value === 'string') params[key] = value;
  }
  const tab = (WHATSAPP_OPS_TABS.some((t) => t.value === params.tab) ? params.tab : 'resumen') as WhatsAppOpsTab;
  const source = TAB_SOURCES[tab];
  const query: Record<string, string> = {};
  for (const name of source?.params ?? []) {
    if (params[name]) query[name] = params[name];
  }

  // Eliminación de datos: avisos de Meta (`state`, `page`) y, aparte, las
  // solicitudes del procedimiento PR 4.2 (`pstate`, `pkind`, `ppage`).
  const ownQuery = { ...query };
  const privacyQuery: Record<string, string> = {};
  for (const [name, target] of [['pstate', 'state'], ['pkind', 'kind'], ['ppage', 'page']] as const) {
    if (ownQuery[name]) privacyQuery[target] = ownQuery[name];
    delete ownQuery[name];
  }

  const [overview, data, privacy, session] = await Promise.all([
    getAdminWhatsAppOverview(),
    source ? getAdminWhatsAppList<unknown>(source.endpoint, ownQuery) : Promise.resolve(null),
    tab === 'eliminacion' ? getAdminWhatsAppList<unknown>('privacy-requests', privacyQuery) : Promise.resolve(null),
    getAdminSession(),
  ]);

  return (
    <div className="space-y-6">
      <AdminPageHeader
        title="WhatsApp"
        description="Conexiones, altas, desconexiones e incidentes de todos los comercios. Estado registrado en Mi Rubro: esta vista no consulta a Meta."
      />
      <WhatsAppOpsContent
        tab={tab}
        params={query}
        overview={overview}
        data={data}
        privacy={privacy}
        canOperate={session?.internal_role === 'superadmin'}
        canRunCheck={session?.internal_role === 'superadmin' || session?.internal_role === 'operations'}
      />
    </div>
  );
}
