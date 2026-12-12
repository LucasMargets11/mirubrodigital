import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import type { MemberCapability, MemberCoveragesResponse, MemberPermissions, UserAccount } from '@/types/owner-access';

// ── Mocks ───────────────────────────────────────────────────────────────────

const api = {
    getMemberPermissions: vi.fn(),
    updateMemberPermissions: vi.fn(),
    getMemberCoverages: vi.fn(),
    createMemberCoverage: vi.fn(),
    revokeMemberCoverage: vi.fn(),
    createMember: vi.fn(),
    changeRole: vi.fn(),
};
vi.mock('@/lib/api/owner-access', () => ({
    ownerAccessApi: new Proxy({}, { get: (_t, key: string) => (api as any)[key] ?? vi.fn() }),
}));
vi.mock('@/lib/api/client', () => ({ apiPost: vi.fn(), apiGet: vi.fn(), apiPut: vi.fn() }));

// ── Datos ficticios ─────────────────────────────────────────────────────────

const USER: UserAccount = {
    id: 7,
    email: '',
    username: 'persona.ficticia',
    full_name: 'Persona Ficticia',
    role: 'staff',
    role_display: 'Staff / Empleado',
    is_active: true,
    has_usable_password: true,
    membership_status: 'active',
    account_mode: 'owner_managed',
    business_id: 1,
    in_current_business: true,
    permissions_customized: false,
    active_coverage_until: null,
    date_joined: '2026-12-01T00:00:00Z',
    last_login: null,
};

function cap(overrides: Partial<MemberCapability>): MemberCapability {
    return {
        code: 'view_dashboard',
        title: 'Ver tablero',
        description: 'Totales del negocio',
        module: 'Tablero',
        role_default: true,
        override: null,
        plan_allows: true,
        plan_block_reason: null,
        coverable: false,
        effective: true,
        ...overrides,
    };
}

function permissionsResponse(caps: MemberCapability[], extra: Partial<MemberPermissions> = {}): MemberPermissions {
    return {
        user_id: 7,
        person: 'Persona Ficticia',
        membership_id: 70,
        role: 'staff',
        role_display: 'Staff / Empleado',
        status: 'active',
        service: 'gestion',
        customizable: true,
        overrides: {},
        capabilities: caps,
        coverage_max_hours: null,
        role_inherent_powers: [],
        ...extra,
    };
}

const DASHBOARD = cap({});
const CASH = cap({
    code: 'manage_cash', title: 'Operar Caja', module: 'Caja', role_default: false, effective: false, coverable: true,
});
const INVOICES = cap({
    code: 'issue_invoices', title: 'Emitir comprobantes', module: 'Comprobantes', role_default: false, effective: false,
    plan_allows: false, plan_block_reason: 'El plan del negocio no incluye Comprobantes: este permiso no tiene efecto aunque se permita.',
});

async function renderPermissions() {
    const { MemberPermissionsModal } = await import('@/components/app/owner-access/member-permissions-modal');
    const onClose = vi.fn();
    render(<MemberPermissionsModal isOpen onClose={onClose} user={USER} />);
    await screen.findByText('Ver tablero');
    return { onClose };
}

function chooseIn(code: string, label: string) {
    fireEvent.click(within(screen.getByTestId(`perm-${code}`)).getByRole('radio', { name: label }));
}

// ── «Permisos» ──────────────────────────────────────────────────────────────

describe('MemberPermissionsModal', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        api.getMemberPermissions.mockResolvedValue(permissionsResponse([DASHBOARD, CASH, INVOICES]));
    });

    it('muestra las tres opciones, el valor del rol y el permiso efectivo', async () => {
        await renderPermissions();
        const row = screen.getByTestId('perm-view_dashboard');
        for (const label of ['Según el rol', 'Permitir', 'Quitar']) {
            expect(within(row).getByRole('radio', { name: label })).toBeInTheDocument();
        }
        expect(within(row).getByRole('radio', { name: 'Según el rol' })).toHaveAttribute('aria-checked', 'true');
        expect(within(row).getByText(/El rol lo permite/)).toBeInTheDocument();
        expect(screen.getByTestId('effective-view_dashboard')).toHaveTextContent('Efectivo: sí');
        expect(screen.getByTestId('effective-manage_cash')).toHaveTextContent('Efectivo: no');
    });

    it('explica cuando el plan bloquea una función y no la muestra como efectiva al permitirla', async () => {
        await renderPermissions();
        expect(screen.getByText(/El plan del negocio no incluye Comprobantes/)).toBeInTheDocument();
        chooseIn('issue_invoices', 'Permitir');
        expect(screen.getByTestId('effective-issue_invoices')).toHaveTextContent('Efectivo: no');
    });

    it('previsualiza y guarda los cambios con «Según el rol» como null', async () => {
        api.updateMemberPermissions.mockResolvedValue(permissionsResponse([
            { ...DASHBOARD, override: false, effective: false },
            { ...CASH, override: true, effective: true },
            INVOICES,
        ]));
        await renderPermissions();
        chooseIn('view_dashboard', 'Quitar');
        chooseIn('manage_cash', 'Permitir');
        expect(screen.getByTestId('effective-view_dashboard')).toHaveTextContent('Efectivo: noal guardar');
        expect(screen.getByTestId('effective-manage_cash')).toHaveTextContent('Efectivo: síal guardar');
        expect(screen.getByText('2 cambio(s) sin guardar')).toBeInTheDocument();

        fireEvent.click(screen.getByRole('button', { name: 'Guardar permisos' }));
        await screen.findByText('Permisos guardados.');
        expect(api.updateMemberPermissions).toHaveBeenCalledWith(7, {
            view_dashboard: false, manage_cash: true, issue_invoices: null,
        });
        expect(screen.getByText('Sin cambios pendientes')).toBeInTheDocument();
    });

    it('muestra el error del servidor y no da por guardado', async () => {
        api.updateMemberPermissions.mockRejectedValue(new Error('El plan del negocio no incluye manage_cash.'));
        await renderPermissions();
        chooseIn('manage_cash', 'Permitir');
        fireEvent.click(screen.getByRole('button', { name: 'Guardar permisos' }));
        expect(await screen.findByRole('alert')).toHaveTextContent('El plan del negocio no incluye manage_cash.');
        expect(screen.queryByText('Permisos guardados.')).not.toBeInTheDocument();
        expect(screen.getByText('1 cambio(s) sin guardar')).toBeInTheDocument();
    });

    it('rechazo de acceso: muestra el mensaje y no permite editar', async () => {
        api.getMemberPermissions.mockRejectedValue(new Error('Solo el propietario puede administrar permisos por persona'));
        const { MemberPermissionsModal } = await import('@/components/app/owner-access/member-permissions-modal');
        render(<MemberPermissionsModal isOpen onClose={vi.fn()} user={USER} />);
        expect(await screen.findByRole('alert')).toHaveTextContent('Solo el propietario');
        expect(screen.queryByRole('radio')).not.toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Guardar permisos' })).toBeDisabled();
    });

    it('rol no personalizable: opciones deshabilitadas', async () => {
        api.getMemberPermissions.mockResolvedValue(permissionsResponse([DASHBOARD], { customizable: false }));
        await renderPermissions();
        expect(screen.getByText(/no se personalizan por persona/)).toBeInTheDocument();
        expect(within(screen.getByTestId('perm-view_dashboard')).getByRole('radio', { name: 'Quitar' })).toBeDisabled();
    });

    it('persona suspendida: muestra lo que tendrá al reactivarla, no el «no» de hoy', async () => {
        // El servidor informa efectivo=false para todo mientras está suspendida.
        api.getMemberPermissions.mockResolvedValue(permissionsResponse(
            [{ ...DASHBOARD, effective: false }, CASH, { ...INVOICES, override: true }], { status: 'suspended' },
        ));
        await renderPermissions();
        expect(screen.getByText(/hoy no tiene ningún permiso efectivo/)).toBeInTheDocument();
        expect(screen.getByTestId('effective-view_dashboard')).toHaveTextContent('Al reactivar: sí');
        expect(screen.getByTestId('effective-manage_cash')).toHaveTextContent('Al reactivar: no');
        expect(screen.getByTestId('effective-issue_invoices')).toHaveTextContent('Al reactivar: no');
        fireEvent.click(within(screen.getByTestId('perm-manage_cash')).getByRole('radio', { name: 'Permitir' }));
        expect(screen.getByTestId('effective-manage_cash')).toHaveTextContent('Al reactivar: sí');
        fireEvent.click(within(screen.getByTestId('perm-view_dashboard')).getByRole('radio', { name: 'Quitar' }));
        expect(screen.getByTestId('effective-view_dashboard')).toHaveTextContent('Al reactivar: no');
    });

    it('señala la cobertura vigente aunque el ajuste quite el permiso', async () => {
        api.getMemberPermissions.mockResolvedValue(permissionsResponse([DASHBOARD, { ...CASH, override: false, effective: true }]));
        await renderPermissions();
        expect(screen.getByText('Permitido ahora por una cobertura de Caja vigente.')).toBeInTheDocument();
    });
});

describe('previewEffective', () => {
    it('ajuste reemplaza al rol y el plan bloquea conceder', async () => {
        const { previewEffective } = await import('@/components/app/owner-access/member-permissions-modal');
        expect(previewEffective(DASHBOARD, null)).toBe(true);
        expect(previewEffective(DASHBOARD, false)).toBe(false);
        expect(previewEffective(CASH, true)).toBe(true);
        expect(previewEffective(INVOICES, true)).toBe(false);
    });
});

// ── «Cobertura de Caja» ─────────────────────────────────────────────────────

function coveragesResponse(extra: Partial<MemberCoveragesResponse> = {}): MemberCoveragesResponse {
    return {
        person: 'Persona Ficticia',
        service: 'gestion',
        coverable: ['manage_cash', 'view_cash'],
        max_hours: 12,
        enabled: true,
        disabled_reason: null,
        coverages: [{
            id: 'c-1', service: 'gestion', permission: 'manage_cash',
            starts_at: '2026-12-09T12:00:00Z', ends_at: '2026-12-09T20:00:00Z', reason: 'Cubre la Caja',
            state: 'active', person: 'Persona Ficticia', created_by: 1, created_by_name: 'Dueño Ficticio',
            created_at: '2026-12-09T12:00:00Z', revoked_at: null, revoked_by: null, revoked_by_name: null,
        }],
        ...extra,
    };
}

async function renderCoverage() {
    const { MemberCoverageModal } = await import('@/components/app/owner-access/member-coverage-modal');
    render(<MemberCoverageModal isOpen onClose={vi.fn()} user={USER} />);
    await screen.findByRole('button', { name: 'Otorgar cobertura' });
}

describe('MemberCoverageModal', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        api.getMemberCoverages.mockResolvedValue(coveragesResponse());
    });

    it('lista persona, inicio, fin, motivo y estado', async () => {
        await renderCoverage();
        const row = screen.getByTestId('coverage-c-1');
        expect(within(row).getByText('Persona Ficticia')).toBeInTheDocument();
        expect(within(row).getByText(/Operar Caja/)).toBeInTheDocument();
        expect(within(row).getByText('Cubre la Caja')).toBeInTheDocument();
        expect(within(row).getByText('Vigente')).toBeInTheDocument();
        expect(within(row).getByText('Otorgó: Dueño Ficticio')).toBeInTheDocument();
        const fmt = (iso: string) => new Date(iso).toLocaleString('es-AR', {
            day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit',
        });
        expect(row.textContent).toContain(fmt('2026-12-09T12:00:00Z'));
        expect(row.textContent).toContain(fmt('2026-12-09T20:00:00Z'));
    });

    it('sin duración máxima configurada: explica el motivo y no deja otorgar', async () => {
        const reason = 'Falta definir la duración máxima de las coberturas (MEMBER_COVERAGE_MAX_HOURS). Hasta que se configure no se pueden otorgar.';
        api.getMemberCoverages.mockResolvedValue(coveragesResponse({ enabled: false, max_hours: null, disabled_reason: reason, coverages: [] }));
        await renderCoverage();
        expect(screen.getByRole('note')).toHaveTextContent('No se pueden otorgar coberturas.');
        expect(screen.getByRole('note')).toHaveTextContent('MEMBER_COVERAGE_MAX_HOURS');
        expect(screen.getByRole('button', { name: 'Otorgar cobertura' })).toBeDisabled();
        expect(screen.getByLabelText(/Motivo/)).toBeDisabled();
        expect(api.createMemberCoverage).not.toHaveBeenCalled();
    });

    it('otorga una cobertura por permiso elegido con fecha ISO y motivo', async () => {
        api.createMemberCoverage.mockResolvedValue({});
        await renderCoverage();
        fireEvent.change(screen.getByLabelText(/Hasta/), { target: { value: '2026-12-10T18:00' } });
        fireEvent.change(screen.getByLabelText(/Motivo/), { target: { value: 'Ausencia de administración' } });
        fireEvent.click(screen.getByRole('button', { name: 'Otorgar cobertura' }));
        await waitFor(() => expect(api.createMemberCoverage).toHaveBeenCalledTimes(2));
        const [userId, payload] = api.createMemberCoverage.mock.calls[0];
        expect(userId).toBe(7);
        expect(payload).toEqual({
            permission: 'view_cash',
            ends_at: new Date('2026-12-10T18:00').toISOString(),
            reason: 'Ausencia de administración',
        });
        expect(api.createMemberCoverage.mock.calls[1][1].permission).toBe('manage_cash');
        await waitFor(() => expect(api.getMemberCoverages).toHaveBeenCalledTimes(2));
    });

    it('muestra el rechazo del servidor (p. ej. supera la duración máxima)', async () => {
        api.createMemberCoverage.mockRejectedValue(new Error('La cobertura supera la duración máxima (12:00:00).'));
        await renderCoverage();
        fireEvent.change(screen.getByLabelText(/Hasta/), { target: { value: '2026-12-11T18:00' } });
        fireEvent.change(screen.getByLabelText(/Motivo/), { target: { value: 'x' } });
        fireEvent.click(screen.getByRole('button', { name: 'Otorgar cobertura' }));
        expect(await screen.findByRole('alert')).toHaveTextContent('supera la duración máxima');
        expect(api.createMemberCoverage).toHaveBeenCalledTimes(1);
    });

    it('revoca solo después de confirmar', async () => {
        api.revokeMemberCoverage.mockResolvedValue({});
        await renderCoverage();
        fireEvent.click(within(screen.getByTestId('coverage-c-1')).getByRole('button', { name: 'Revocar' }));
        expect(api.revokeMemberCoverage).not.toHaveBeenCalled();
        fireEvent.click(screen.getByRole('button', { name: 'Revocar ahora' }));
        await waitFor(() => expect(api.revokeMemberCoverage).toHaveBeenCalledWith(7, 'c-1'));
    });

    it('vencidas y revocadas no se pueden revocar', async () => {
        const base = coveragesResponse().coverages[0];
        api.getMemberCoverages.mockResolvedValue(coveragesResponse({
            coverages: [
                { ...base, id: 'c-2', state: 'expired' },
                { ...base, id: 'c-3', state: 'revoked', revoked_at: '2026-12-09T13:00:00Z', revoked_by_name: 'Dueño Ficticio' },
            ],
        }));
        await renderCoverage();
        expect(within(screen.getByTestId('coverage-c-2')).getByText('Vencida')).toBeInTheDocument();
        expect(within(screen.getByTestId('coverage-c-3')).getByText('Revocada')).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Revocar' })).not.toBeInTheDocument();
    });
});

// ── Tabla de cuentas ────────────────────────────────────────────────────────

describe('AccountsTable: acciones por persona', () => {
    it('muestra «Permisos» y «Caja» solo para personas personalizables del negocio actual', async () => {
        const { AccountsTable } = await import('@/components/app/owner-access/accounts-table');
        render(
            <AccountsTable
                accounts={[
                    { ...USER, permissions_customized: true, active_coverage_until: '2026-12-09T20:00:00Z' },
                    { ...USER, id: 1, full_name: 'Dueño Ficticio', role: 'owner', role_display: 'Owner' },
                    { ...USER, id: 9, full_name: 'De Sucursal', in_current_business: false },
                ]}
            />,
        );
        const rows = screen.getAllByRole('row').slice(1);
        expect(within(rows[0]).getByRole('button', { name: 'Permisos' })).toBeInTheDocument();
        expect(within(rows[0]).getByRole('button', { name: 'Caja' })).toBeInTheDocument();
        expect(within(rows[0]).getByText('Personalizado')).toBeInTheDocument();
        expect(within(rows[0]).getByText(/Cobertura de Caja hasta/)).toBeInTheDocument();
        expect(within(rows[1]).queryByRole('button', { name: 'Permisos' })).not.toBeInTheDocument();
        expect(within(rows[2]).queryByRole('button', { name: 'Permisos' })).not.toBeInTheDocument();
    });

    it('«Último ingreso»: sin dato muestra «Sin registro», nunca «Nunca»', async () => {
        const { AccountsTable } = await import('@/components/app/owner-access/accounts-table');
        render(
            <AccountsTable
                accounts={[
                    { ...USER, last_login: null },
                    { ...USER, id: 8, last_login: '2026-12-09T16:14:00Z' },
                ]}
            />,
        );
        expect(screen.getByRole('columnheader', { name: 'Último ingreso' })).toBeInTheDocument();
        expect(screen.queryByText('Nunca')).not.toBeInTheDocument();
        const rows = screen.getAllByRole('row').slice(1);
        const empty = within(rows[0]).getByText('Sin registro');
        expect(empty).toHaveAttribute('title', expect.stringMatching(/se registran desde esta versión/));
        expect(within(rows[1]).queryByText('Sin registro')).not.toBeInTheDocument();
        expect(rows[1].textContent).toContain(
            new Date('2026-12-09T16:14:00Z').toLocaleString('es-AR', {
                day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false,
            }),
        );
    });

    it('acciones: columna fija a la derecha de un contenedor desplazable (el ancho real se verificó en el navegador)', async () => {
        const { AccountsTable } = await import('@/components/app/owner-access/accounts-table');
        const { container } = render(<AccountsTable accounts={[{ ...USER, membership_status: 'suspended' }]} />);
        const table = container.querySelector('table')!;
        expect(table.parentElement!.className).toContain('overflow-x-auto');
        expect(table.parentElement!.className).not.toContain('overflow-hidden');
        const cell = within(table).getByRole('button', { name: 'Permisos' }).closest('td')!;
        expect(cell.className).toContain('sticky');
        expect(cell.className).toContain('bg-white');
        // La opacidad de una fila suspendida no alcanza a la columna fija.
        expect(cell.closest('tr')!.className).not.toMatch(/(^|\s)opacity-60/);
    });
});

// ── Alta suspendida ─────────────────────────────────────────────────────────

describe('CreateMemberModal: alta suspendida', () => {
    beforeEach(() => vi.clearAllMocks());

    async function fillAndSubmit(startDisabled: boolean) {
        const { CreateMemberModal } = await import('@/components/app/owner-access/create-member-modal');
        render(<CreateMemberModal isOpen onClose={vi.fn()} />);
        fireEvent.change(screen.getByPlaceholderText('Juan'), { target: { value: 'Ana' } });
        fireEvent.change(screen.getByPlaceholderText('Pérez'), { target: { value: 'Ficticia' } });
        fireEvent.change(screen.getByPlaceholderText('juan.perez'), { target: { value: 'ana.ficticia' } });
        fireEvent.change(screen.getByPlaceholderText('Mínimo 8 caracteres'), { target: { value: 'clave-ficticia-1' } });
        if (startDisabled) fireEvent.click(screen.getByLabelText(/Crear suspendido para preparar permisos/));
        fireEvent.click(screen.getByRole('button', { name: 'Crear Usuario' }));
        await waitFor(() => expect(api.createMember).toHaveBeenCalled());
    }

    it('envía start_disabled y explica los pasos siguientes', async () => {
        api.createMember.mockResolvedValue({
            success: true, message: '', user_id: 5, username: 'ana.ficticia', full_name: 'Ana Ficticia',
            role: 'staff', role_display: 'Staff / Empleado', membership_status: 'suspended',
        });
        await fillAndSubmit(true);
        expect(api.createMember.mock.calls[0][0]).toMatchObject({ start_disabled: true, role: 'staff' });
        expect(await screen.findByText('Creado suspendido: todavía no puede entrar.')).toBeInTheDocument();
        expect(screen.getByText(/Recién entonces usá «Reactivar»/)).toBeInTheDocument();
    });

    it('sin marcar, el alta no cambia', async () => {
        api.createMember.mockResolvedValue({
            success: true, message: '', user_id: 5, username: 'ana.ficticia', full_name: 'Ana Ficticia',
            role: 'staff', role_display: 'Staff / Empleado', membership_status: 'active',
        });
        await fillAndSubmit(false);
        expect(api.createMember.mock.calls[0][0]).not.toHaveProperty('start_disabled');
        expect(await screen.findByText('Usuario creado exitosamente')).toBeInTheDocument();
        expect(screen.queryByText(/Creado suspendido/)).not.toBeInTheDocument();
    });
});

describe('MemberPermissionsModal: facultades propias del rol', () => {
    beforeEach(() => vi.clearAllMocks());

    it('administrador: lista lo que «Quitar» no revoca, fuera del mapa', async () => {
        const { MemberPermissionsModal } = await import('@/components/app/owner-access/member-permissions-modal');
        api.getMemberPermissions.mockResolvedValue(permissionsResponse([DASHBOARD], {
            role: 'admin', role_display: 'Administrador',
            role_inherent_powers: [
                { code: 'manage_pin_operators', title: 'Operadores de Caja con PIN', description: 'Crear y editar operadores.' },
                { code: 'branch_access', title: 'Entrar a las sucursales', description: 'Opera en sucursales.' },
            ],
        }));
        render(<MemberPermissionsModal isOpen onClose={vi.fn()} user={{ ...USER, role: 'admin', role_display: 'Administrador' }} />);
        const section = await screen.findByRole('region', { name: 'Facultades propias del rol' });
        expect(section).toHaveTextContent('«Quitar» no las revoca');
        expect(section).toHaveTextContent('El mapa de abajo no las incluye');
        expect(within(section).getByTestId('inherent-manage_pin_operators')).toHaveTextContent('Operadores de Caja con PIN');
        // Las facultades no aparecen como permisos con «Según el rol / Permitir / Quitar».
        expect(screen.queryByTestId('perm-manage_pin_operators')).toBeNull();
        expect(screen.getAllByRole('radiogroup')).toHaveLength(1);
    });

    it('rol sin facultades propias: no muestra la sección', async () => {
        const { MemberPermissionsModal } = await import('@/components/app/owner-access/member-permissions-modal');
        api.getMemberPermissions.mockResolvedValue(permissionsResponse([DASHBOARD]));
        render(<MemberPermissionsModal isOpen onClose={vi.fn()} user={USER} />);
        await screen.findByTestId('perm-view_dashboard');
        expect(screen.queryByRole('region', { name: 'Facultades propias del rol' })).toBeNull();
    });
});

describe('ChangeRoleModal: ajustes y coberturas se conservan', () => {
    beforeEach(() => vi.clearAllMocks());

    const PREVIEW = {
        previous_role: 'staff', new_role: 'manager', adjustments_apply_with_new_role: true, has_adjustments: true,
        overrides: [{ service: 'gestion', code: 'manage_products', title: 'Gestionar productos', value: false,
            role_default_current: true, role_default_new: true, effect: 'sigue_aplicando' }],
        coverages: [{ id: 'c1', service: 'gestion', permission: 'manage_cash', title: 'Operar caja',
            starts_at: '2026-12-10T12:00:00Z', ends_at: '2026-12-10T18:00:00Z', state: 'scheduled', effect: 'sigue_aplicando' }],
    };

    it('avisa antes, muestra el efecto del servidor y exige confirmación explícita', async () => {
        const { ChangeRoleModal } = await import('@/components/app/owner-access/member-actions-modals');
        const onClose = vi.fn();
        api.changeRole
            .mockRejectedValueOnce(Object.assign(new Error('confirmar'), {
                status: 409, payload: { code: 'member_adjustments_confirmation_required', preview: PREVIEW },
            }))
            .mockResolvedValueOnce({ success: true });
        render(<ChangeRoleModal isOpen onClose={onClose} user={{ ...USER, permissions_customized: true }} />);
        expect(screen.getByText(/Se conservan/)).toBeInTheDocument();

        fireEvent.change(screen.getByLabelText('Rol nuevo'), { target: { value: 'manager' } });
        fireEvent.click(screen.getByRole('button', { name: 'Guardar' }));
        const effect = await screen.findByRole('region', { name: 'Efecto previsto' });
        expect(api.changeRole).toHaveBeenLastCalledWith(USER.id, 'manager', false);
        expect(within(effect).getByTestId('role-preview-manage_products')).toHaveTextContent('Quitar');
        expect(within(effect).getByTestId('role-preview-manage_products')).toHaveTextContent('Sigue aplicando');
        expect(within(effect).getByTestId('role-preview-coverage-c1')).toHaveTextContent('programada');
        expect(onClose).not.toHaveBeenCalled();

        const confirm = screen.getByRole('button', { name: 'Cambiar rol y conservar ajustes' });
        expect(confirm).toBeDisabled();
        fireEvent.click(screen.getByRole('checkbox'));
        expect(confirm).toBeEnabled();
        fireEvent.click(confirm);
        await waitFor(() => expect(onClose).toHaveBeenCalled());
        expect(api.changeRole).toHaveBeenLastCalledWith(USER.id, 'manager', true);
    });

    it('elegir otro rol después del aviso vuelve a pedir el efecto previsto', async () => {
        const { ChangeRoleModal } = await import('@/components/app/owner-access/member-actions-modals');
        api.changeRole.mockRejectedValue(Object.assign(new Error('confirmar'), {
            status: 409, payload: { code: 'member_adjustments_confirmation_required', preview: PREVIEW },
        }));
        render(<ChangeRoleModal isOpen onClose={vi.fn()} user={{ ...USER, permissions_customized: true }} />);
        fireEvent.change(screen.getByLabelText('Rol nuevo'), { target: { value: 'manager' } });
        fireEvent.click(screen.getByRole('button', { name: 'Guardar' }));
        await screen.findByRole('region', { name: 'Efecto previsto' });
        fireEvent.change(screen.getByLabelText('Rol nuevo'), { target: { value: 'cashier' } });
        expect(screen.queryByRole('region', { name: 'Efecto previsto' })).toBeNull();
        expect(screen.getByRole('button', { name: 'Guardar' })).toBeEnabled();
    });
});
