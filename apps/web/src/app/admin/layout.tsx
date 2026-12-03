import { ReactNode } from 'react';
import { redirect } from 'next/navigation';
import { headers } from 'next/headers';

import { resolveAdminSession } from '@/lib/admin';
import { AdminShell } from '@/components/admin/admin-shell';
import { AdminForbidden } from '@/components/admin/admin-forbidden';

/**
 * /admin layout — protects the entire admin panel (except login/mfa-setup).
 *
 * Public paths that skip auth gate:
 *  - /admin/login      → admin login form (credentials + MFA)
 *  - /admin/mfa-setup  → initial TOTP enrollment after bootstrap login
 *
 * All other /admin/* paths require a Platform Admin identity resolved ONLY by
 * /api/v1/platform-admin/me/ (ADMIN-AUTH-01E). The commercial /auth/me/ is
 * never called here: it is not an admin contract and, for staff, it used to
 * create a "<name> HQ" business (W2).
 *  - no valid admin session (401) → /admin/login
 *  - session without admin identity (403) → AdminForbidden
 */
const PUBLIC_PATHS = ['/admin/login', '/admin/mfa-setup'];

export default async function AdminLayout({ children }: { children: ReactNode }) {
  // Detect current path via x-pathname set by middleware.ts
  const headersList = await headers();
  const pathname = headersList.get('x-pathname') ?? '';

  // Public admin pages (login, mfa-setup) skip auth gate
  if (PUBLIC_PATHS.some((p) => pathname.startsWith(p))) {
    return <>{children}</>;
  }

  const resolution = await resolveAdminSession();
  if (resolution.status === 'unauthenticated') {
    redirect('/admin/login');
  }
  if (resolution.status === 'forbidden') {
    return <AdminForbidden />;
  }

  return <AdminShell session={resolution.session}>{children}</AdminShell>;
}
