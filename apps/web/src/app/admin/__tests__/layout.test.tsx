import { describe, it, expect, vi, beforeEach } from 'vitest';
import type { ReactElement } from 'react';

const resolveAdminSession = vi.fn();
const getSession = vi.fn();
const redirect = vi.fn((url: string) => {
  throw new Error(`NEXT_REDIRECT:${url}`);
});
let pathname = '/admin/dashboard';

vi.mock('next/navigation', () => ({ redirect: (url: string) => redirect(url) }));
vi.mock('next/headers', () => ({
  headers: async () => new Map([['x-pathname', pathname]]),
}));
vi.mock('@/lib/admin', () => ({ resolveAdminSession: () => resolveAdminSession() }));
vi.mock('@/lib/auth', () => ({ getSession: () => getSession() }));
vi.mock('@/components/admin/admin-shell', () => ({ AdminShell: () => null }));
vi.mock('@/components/admin/admin-forbidden', () => ({ AdminForbidden: () => null }));

import AdminLayout from '@/app/admin/layout';
import { AdminShell } from '@/components/admin/admin-shell';
import { AdminForbidden } from '@/components/admin/admin-forbidden';

const SESSION = { user: { id: 1 }, internal_role: 'superadmin', authorized_sections: ['dashboard'] };

describe('ADMIN-AUTH-01E — admin layout gate', () => {
  beforeEach(() => {
    resolveAdminSession.mockReset();
    getSession.mockReset();
    redirect.mockClear();
    pathname = '/admin/dashboard';
  });

  it('renders the shell with the admin session and never calls commercial /auth/me', async () => {
    resolveAdminSession.mockResolvedValue({ status: 'ok', session: SESSION });
    const element = (await AdminLayout({ children: 'x' })) as ReactElement<{ session: unknown }>;
    expect(element.type).toBe(AdminShell);
    expect(element.props.session).toBe(SESSION);
    expect(getSession).not.toHaveBeenCalled();
  });

  it('redirects to /admin/login without an admin session', async () => {
    resolveAdminSession.mockResolvedValue({ status: 'unauthenticated' });
    await expect(AdminLayout({ children: 'x' })).rejects.toThrow('NEXT_REDIRECT:/admin/login');
    expect(getSession).not.toHaveBeenCalled();
  });

  it('shows forbidden for a session without admin identity', async () => {
    resolveAdminSession.mockResolvedValue({ status: 'forbidden' });
    const element = (await AdminLayout({ children: 'x' })) as ReactElement;
    expect(element.type).toBe(AdminForbidden);
    expect(getSession).not.toHaveBeenCalled();
  });

  it('public paths skip the gate', async () => {
    pathname = '/admin/login';
    await AdminLayout({ children: 'x' });
    expect(resolveAdminSession).not.toHaveBeenCalled();
  });
});
