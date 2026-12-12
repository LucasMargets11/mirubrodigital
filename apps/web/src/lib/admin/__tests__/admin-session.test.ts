import { describe, it, expect, vi, beforeEach } from 'vitest';

import { ApiError } from '@/lib/api/client';

const serverApiFetch = vi.fn();
vi.mock('@/lib/api/server', () => ({ serverApiFetch: (...args: unknown[]) => serverApiFetch(...args) }));

import { getAdminSession, resolveAdminSession } from '@/lib/admin';

const SESSION = {
  user: { id: 1, email: 'admin@mirubro.com', name: 'Admin' },
  internal_role: 'superadmin',
  authorized_sections: ['dashboard'],
};

describe('ADMIN-AUTH-01E — resolveAdminSession', () => {
  beforeEach(() => {
    serverApiFetch.mockReset();
  });

  it('uses only /platform-admin/me/', async () => {
    serverApiFetch.mockResolvedValue(SESSION);
    await expect(resolveAdminSession()).resolves.toEqual({ status: 'ok', session: SESSION });
    expect(serverApiFetch).toHaveBeenCalledTimes(1);
    expect(serverApiFetch).toHaveBeenCalledWith('/api/v1/platform-admin/me/');
  });

  it('401 → unauthenticated', async () => {
    serverApiFetch.mockRejectedValue(new ApiError('no auth', 401));
    await expect(resolveAdminSession()).resolves.toEqual({ status: 'unauthenticated' });
  });

  it('403 or any other failure → forbidden', async () => {
    serverApiFetch.mockRejectedValue(new ApiError('forbidden', 403));
    await expect(resolveAdminSession()).resolves.toEqual({ status: 'forbidden' });
    serverApiFetch.mockRejectedValue(new Error('network'));
    await expect(resolveAdminSession()).resolves.toEqual({ status: 'forbidden' });
  });

  it('getAdminSession keeps its contract (session | null)', async () => {
    serverApiFetch.mockResolvedValue(SESSION);
    await expect(getAdminSession()).resolves.toEqual(SESSION);
    serverApiFetch.mockRejectedValue(new ApiError('no auth', 401));
    await expect(getAdminSession()).resolves.toBeNull();
  });
});
