import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, waitFor, fireEvent, act } from '@testing-library/react';

const postAdminSessionRefresh = vi.fn();
const getAdminSessionStatus = vi.fn();
vi.mock('@/lib/admin/client', () => ({
  postAdminSessionRefresh: () => postAdminSessionRefresh(),
  getAdminSessionStatus: () => getAdminSessionStatus(),
}));

import { AdminSessionRecovery } from '@/components/admin/admin-session-recovery';
import { RECOVERY_STORE_KEY } from '@/lib/admin/session-coordination';

const TIMING = () => {
  const now = Math.round(Date.now() / 1000);
  return { access_expires_at: now + 900, session_expires_at: now + 3600, server_time: now };
};

let assign: ReturnType<typeof vi.fn>;
let reload: ReturnType<typeof vi.fn>;

beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  postAdminSessionRefresh.mockReset();
  getAdminSessionStatus.mockReset();
  assign = vi.fn();
  reload = vi.fn();
  vi.stubGlobal('location', { ...window.location, assign, reload });
});
afterEach(() => vi.unstubAllGlobals());

describe('ADMIN-AUTH-01F — AdminSessionRecovery', () => {
  it('silently renews and reloads once', async () => {
    postAdminSessionRefresh.mockResolvedValue({ status: 'ok', timing: TIMING() });
    render(<AdminSessionRecovery />);
    expect(screen.getByRole('status')).toHaveTextContent('Restaurando');
    await waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
    expect(postAdminSessionRefresh).toHaveBeenCalledTimes(1);
    expect(assign).not.toHaveBeenCalled();
    expect(window.sessionStorage.getItem(RECOVERY_STORE_KEY)).not.toBeNull();
  });

  it('goes to login when the session cannot be renewed', async () => {
    postAdminSessionRefresh.mockResolvedValue({ status: 'unauthorized', code: 'missing_cookie' });
    render(<AdminSessionRecovery />);
    await waitFor(() => expect(assign).toHaveBeenCalledWith('/admin/login'));
    expect(reload).not.toHaveBeenCalled();
  });

  it('breaks a recovery loop: a second 401 right after a renewal goes to login', async () => {
    window.sessionStorage.setItem(RECOVERY_STORE_KEY, String(Date.now() / 1000 - 5));
    render(<AdminSessionRecovery />);
    await waitFor(() => expect(assign).toHaveBeenCalledWith('/admin/login'));
    expect(postAdminSessionRefresh).not.toHaveBeenCalled();
  });

  it('network failure keeps the session, offers retry and retries when back online', async () => {
    postAdminSessionRefresh.mockResolvedValue({ status: 'network' });
    render(<AdminSessionRecovery />);
    expect(await screen.findByRole('alert')).toHaveTextContent('Tu sesión no se cerró');
    expect(assign).not.toHaveBeenCalled();
    expect(reload).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Reintentar' }));
    await waitFor(() => expect(postAdminSessionRefresh).toHaveBeenCalledTimes(2));

    postAdminSessionRefresh.mockResolvedValue({ status: 'ok', timing: TIMING() });
    await screen.findByRole('alert');
    await act(async () => {
      window.dispatchEvent(new Event('online'));
    });
    await waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
  });

  it('a revoked refresh with valid cookies (another tab won) reloads instead of logging out', async () => {
    postAdminSessionRefresh.mockResolvedValue({ status: 'unauthorized', code: 'revoked' });
    getAdminSessionStatus.mockResolvedValue({ status: 'ok', timing: TIMING() });
    render(<AdminSessionRecovery />);
    await waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
    expect(assign).not.toHaveBeenCalled();
  });
});
