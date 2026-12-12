import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';

const adminChangePassword = vi.fn();
vi.mock('@/lib/admin/client', () => ({
  adminChangePassword: (input: unknown) => adminChangePassword(input),
  adminLogout: vi.fn(),
}));
vi.mock('@/components/admin/admin-session-keeper', () => ({
  AdminSessionKeeper: () => null,
  ADMIN_LOGIN_PATH: '/admin/login',
}));
vi.mock('next/navigation', () => ({ usePathname: () => '/admin/dashboard' }));
vi.mock('@/components/admin/notification-bell', () => ({ NotificationBell: () => null }));

import { AdminChangePasswordModal } from '@/components/admin/admin-change-password';
import { AdminShell } from '@/components/admin/admin-shell';

let assign: ReturnType<typeof vi.fn>;

beforeEach(() => {
  adminChangePassword.mockReset();
  assign = vi.fn();
  vi.stubGlobal('location', { ...window.location, assign });
});
afterEach(() => {
  vi.unstubAllGlobals();
});

const field = (label: string) => screen.getByLabelText(label) as HTMLInputElement;

function fill(values: Partial<Record<'current' | 'next' | 'confirm' | 'otp', string>> = {}) {
  const v = { current: 'Actual-Clave-1', next: 'Nueva-Clave-2026', confirm: 'Nueva-Clave-2026', otp: '123456', ...values };
  fireEvent.change(field('Contraseña actual'), { target: { value: v.current } });
  fireEvent.change(field('Nueva contraseña'), { target: { value: v.next } });
  fireEvent.change(field('Confirmar nueva contraseña'), { target: { value: v.confirm } });
  fireEvent.change(field('Código de verificación'), { target: { value: v.otp } });
}

const submit = () => fireEvent.click(screen.getByRole('button', { name: /Cambiar contraseña y cerrar sesiones/ }));

describe('ADMIN-AUTH-01F.1 — AdminChangePasswordModal', () => {
  it('warns that every admin session will be closed and uses password inputs', () => {
    render(<AdminChangePasswordModal open onClose={() => {}} />);
    expect(screen.getByText(/se cerrarán/)).toHaveTextContent('todas');
    for (const label of ['Contraseña actual', 'Nueva contraseña', 'Confirmar nueva contraseña']) {
      expect(field(label).type).toBe('password');
    }
    expect(field('Código de verificación')).toHaveAttribute('autocomplete', 'one-time-code');
  });

  it('validates locally before calling the backend', () => {
    render(<AdminChangePasswordModal open onClose={() => {}} />);
    submit();
    expect(screen.getByText('Ingresá tu contraseña actual.')).toBeInTheDocument();
    expect(screen.getByText('Ingresá los 6 dígitos de tu app autenticadora.')).toBeInTheDocument();
    fill({ confirm: 'Otra-Cosa-2026' });
    submit();
    expect(screen.getByText('No coincide con la nueva contraseña.')).toBeInTheDocument();
    fill({ next: 'Actual-Clave-1', confirm: 'Actual-Clave-1' });
    submit();
    expect(screen.getByText('Debe ser distinta de la actual.')).toBeInTheDocument();
    expect(adminChangePassword).not.toHaveBeenCalled();
  });

  it('keeps only digits in the verification code', () => {
    render(<AdminChangePasswordModal open onClose={() => {}} />);
    fireEvent.change(field('Código de verificación'), { target: { value: '12 34a5' } });
    expect(field('Código de verificación').value).toBe('12345');
  });

  it('on success clears the form and goes to the admin login', async () => {
    adminChangePassword.mockResolvedValue({ status: 'ok' });
    render(<AdminChangePasswordModal open onClose={() => {}} />);
    fill();
    submit();
    await waitFor(() => expect(assign).toHaveBeenCalledWith('/admin/login'));
    expect(adminChangePassword).toHaveBeenCalledWith({
      current_password: 'Actual-Clave-1',
      new_password: 'Nueva-Clave-2026',
      new_password_confirm: 'Nueva-Clave-2026',
      otp_code: '123456',
    });
    for (const label of ['Contraseña actual', 'Nueva contraseña', 'Confirmar nueva contraseña', 'Código de verificación']) {
      expect(field(label).value).toBe('');
    }
    expect(screen.getByRole('button', { name: /Cambiando/ })).toBeDisabled();
  });

  it('goes to login when the session already ended', async () => {
    adminChangePassword.mockResolvedValue({ status: 'session_ended' });
    render(<AdminChangePasswordModal open onClose={() => {}} />);
    fill();
    submit();
    await waitFor(() => expect(assign).toHaveBeenCalledWith('/admin/login'));
  });

  it('rejected credentials: generic message, current password and code cleared', async () => {
    adminChangePassword.mockResolvedValue({ status: 'error', code: 'invalid_credentials' });
    render(<AdminChangePasswordModal open onClose={() => {}} />);
    fill();
    submit();
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'La contraseña actual o el código de verificación no son válidos.',
    );
    expect(field('Contraseña actual').value).toBe('');
    expect(field('Código de verificación').value).toBe('');
    expect(field('Nueva contraseña').value).toBe('Nueva-Clave-2026');
    expect(assign).not.toHaveBeenCalled();
  });

  it('weak password shows the backend validator messages', async () => {
    adminChangePassword.mockResolvedValue({
      status: 'error', code: 'weak_password', errors: ['Esta contraseña es demasiado común.'],
    });
    render(<AdminChangePasswordModal open onClose={() => {}} />);
    fill();
    submit();
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('no cumple los requisitos');
    expect(alert).toHaveTextContent('Esta contraseña es demasiado común.');
    expect(screen.getByText('Elegí una contraseña más segura.')).toBeInTheDocument();
  });

  it('too many attempts and network errors are reported without redirecting', async () => {
    adminChangePassword.mockResolvedValueOnce({ status: 'error', code: 'too_many_attempts', retryAfter: 900 });
    render(<AdminChangePasswordModal open onClose={() => {}} />);
    fill();
    submit();
    expect(await screen.findByRole('alert')).toHaveTextContent('Demasiados intentos');
    adminChangePassword.mockResolvedValueOnce({ status: 'error', code: 'network' });
    fill();
    submit();
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Error de red'));
    expect(assign).not.toHaveBeenCalled();
  });

  it('cancel discards everything typed', () => {
    const onClose = vi.fn();
    const { rerender } = render(<AdminChangePasswordModal open onClose={onClose} />);
    fill();
    fireEvent.click(screen.getByRole('button', { name: 'Cancelar' }));
    expect(onClose).toHaveBeenCalledTimes(1);
    rerender(<AdminChangePasswordModal open={false} onClose={onClose} />);
    rerender(<AdminChangePasswordModal open onClose={onClose} />);
    expect(field('Contraseña actual').value).toBe('');
    expect(field('Código de verificación').value).toBe('');
  });
});

describe('ADMIN-AUTH-01F.1 — account footer action', () => {
  it('opens the change-password modal from the admin shell', () => {
    render(
      <AdminShell session={{
        user: { id: 1, email: 'admin@mirubro.com', name: 'Ada Admin' },
        internal_role: 'support_agent',
        authorized_sections: ['dashboard'],
        auth: null,
      } as never}>
        <p>contenido</p>
      </AdminShell>,
    );
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    fireEvent.click(screen.getAllByRole('button', { name: 'Cambiar contraseña' })[0]);
    expect(screen.getByRole('dialog', { name: 'Cambiar contraseña' })).toBeInTheDocument();
  });
});
