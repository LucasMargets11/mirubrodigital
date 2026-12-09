/**
 * Types for Owner Access Management feature
 */

export interface Capability {
  code: string;
  title: string;
  description: string;
  module: string;
  service: string;
  granted?: boolean;
}

export interface PermissionsByModule {
  [module: string]: Capability[];
}

export interface RoleSummary {
  role: string;
  role_display: string;
  user_count: number;
  permission_count: number;
}

export interface UserAccount {
  id: number;
  email: string;
  username: string;
  full_name: string;
  role: string;
  role_display: string;
  is_active: boolean;
  has_usable_password: boolean;
  membership_status?: 'active' | 'suspended' | 'inactive';
  account_mode: 'owner_managed' | 'personal';
  /** Negocio de la membresía (puede ser una sucursal del negocio actual). */
  business_id?: number;
  /** False si la membresía es de otra sucursal: sus permisos se administran desde allá. */
  in_current_business?: boolean;
  /** Tiene permisos individuales guardados («Personalizado»). */
  permissions_customized?: boolean;
  /** Fin de la cobertura de Caja vigente, si hay una. */
  active_coverage_until?: string | null;
  date_joined: string;
  last_login: string | null;
}

export interface RoleDetail {
  role: string;
  role_display: string;
  description: string;
  service: string;
  permissions_by_module: PermissionsByModule;
  users: UserAccount[];
}

export interface AccessSummary {
  user_id: number;
  role: string;
  role_display: string;
  business_name: string;
  service: string;
  permissions_by_module: PermissionsByModule;
  pos_access_code?: string;
}

export interface PasswordResetResponse {
  success: boolean;
  message: string;
  temporary_password?: string;
  username: string;
  email: string;
}

export interface AuditLog {
  id: number;
  action: string;
  actor_email: string | null;
  actor_name: string;
  target_email: string;
  target_name: string;
  details: Record<string, any>;
  ip_address: string | null;
  created_at: string;
}

export interface DisableAccountResponse {
  success: boolean;
  message: string;
  is_active: boolean;
}

export interface PermissionUpdate {
  permission: string;
  enabled: boolean;
}

export interface BulkPermissionUpdate {
  permissions: PermissionUpdate[];
}

export interface PermissionUpdateResponse {
  success: boolean;
  message: string;
  role: string;
  service: string;
  updated_count: number;
  permissions_by_module: PermissionsByModule;
}

export interface CreateMemberPayload {
  first_name: string;
  last_name: string;
  username: string;
  password: string;
  role: string;
  email?: string;
  account_mode: 'owner_managed' | 'personal';
  force_password_change: boolean;
  /** Crea la membresía suspendida: se preparan los permisos y se habilita después. */
  start_disabled?: boolean;
}

export interface SeatInfo {
  current: number;
  source: string;
  access_granted: boolean;
  max?: number;
  limit?: number;
  plan?: string;
}

/** Normalize limit from whichever field the backend sends. */
export function getEffectiveLimit(s: SeatInfo): number {
  return s.limit ?? s.max ?? 0;
}

export interface AccountsListResponse {
  accounts: UserAccount[];
  seat_info: SeatInfo;
}

export interface CreateMemberResponse {
  success: boolean;
  message: string;
  user_id: number;
  username: string;
  full_name: string;
  role: string;
  role_display: string;
  membership_status?: 'active' | 'suspended' | 'inactive';
}

export type RoleChangeEffect = 'sigue_aplicando' | 'coincide_con_el_rol' | 'sin_efecto_por_plan' | 'sin_efecto_con_este_rol';

/** Efecto previsto de un cambio de rol sobre ajustes y coberturas (409 del servidor). */
export interface RoleChangePreview {
  previous_role: string;
  new_role: string;
  adjustments_apply_with_new_role: boolean;
  has_adjustments: boolean;
  overrides: {
    service: string;
    code: string;
    title: string;
    value: boolean;
    role_default_current: boolean;
    role_default_new: boolean;
    effect: RoleChangeEffect;
  }[];
  coverages: {
    id: string;
    service: string;
    permission: string;
    title: string;
    starts_at: string;
    ends_at: string;
    state: 'active' | 'scheduled';
    effect: RoleChangeEffect;
  }[];
}

export interface ChangeRoleResponse {
  success: boolean;
  message: string;
  user_id: number;
  role: string;
  role_display: string;
}

export interface SuspendMemberResponse {
  success: boolean;
  message: string;
  membership_status: string;
}

export interface RemoveMemberResponse {
  success: boolean;
  message: string;
  user_id: number;
  email: string;
}

/* ─── Permisos por persona y coberturas de Caja ─── */

/** Valor individual: null = «Según el rol», true = «Permitir», false = «Quitar». */
export type MemberOverride = boolean | null;

export interface MemberCapability {
  code: string;
  title: string;
  description: string;
  module: string;
  /** Lo que da el rol (con los ajustes del rol). */
  role_default: boolean;
  override: MemberOverride;
  plan_allows: boolean;
  /** Explicación cuando el plan no incluye el módulo de este permiso. */
  plan_block_reason: string | null;
  coverable: boolean;
  /** Resultado final para esta persona (rol + ajuste + cobertura vigente + plan). */
  effective: boolean;
}

export interface MemberPermissions {
  user_id: number;
  person: string;
  membership_id: number;
  role: string;
  role_display: string;
  status: 'active' | 'suspended' | 'inactive';
  service: string;
  customizable: boolean;
  overrides: Record<string, boolean>;
  capabilities: MemberCapability[];
  coverage_max_hours: number | null;
  /** Facultades que da el rol y que el mapa no controla («Quitar» no las revoca). */
  role_inherent_powers: RoleInherentPower[];
}

export interface RoleInherentPower {
  code: string;
  title: string;
  description: string;
}

export type CoverageState = 'active' | 'scheduled' | 'expired' | 'revoked';

export interface MemberCoverage {
  id: string;
  service: string;
  permission: string;
  starts_at: string;
  ends_at: string;
  reason: string;
  state: CoverageState;
  person: string | null;
  created_by: number | null;
  created_by_name: string | null;
  created_at: string;
  revoked_at: string | null;
  revoked_by: number | null;
  revoked_by_name: string | null;
}

export interface MemberCoveragesResponse {
  person: string;
  service: string;
  coverable: string[];
  max_hours: number | null;
  enabled: boolean;
  /** Por qué no se pueden otorgar coberturas (duración sin configurar, plan, suspensión). */
  disabled_reason: string | null;
  coverages: MemberCoverage[];
}

export interface CreateCoveragePayload {
  permission: string;
  starts_at?: string;
  ends_at: string;
  reason: string;
}
