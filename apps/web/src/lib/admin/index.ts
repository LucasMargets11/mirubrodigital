import { ApiError } from '@/lib/api/client';
import { serverApiFetch } from '@/lib/api/server';

import type {
  AdminSession,
  AdminDashboardMetrics,
  AdminClientList,
  AdminClientDetail,
  AdminClientKPIs,
  AdminClientProvisioningOptions,
  AdminSubscriptionList,
  AdminSubscriptionDetail,
  AdminSubscriptionKPIs,
  AdminInternalNote,
  AdminTicketList,
  AdminTicketDetail,
  AdminTicketKPIs,
  AdminStaffMember,
  AdminReportingOverview,
  AdminReportingAlertsResponse,
  AdminBlogPostList,
  AdminBlogPostDetail,
  AdminBlogPostKPIs,
  AdminBlogCategory,
  AdminPromoCodeList,
  AdminPromoCodeRow,
  AdminPromoCodeRedemptionList,
  AdminPromoOptions,
  AdminPlanOption,
  AdminQRReviewsConfig,
  AdminQRReviewsConfigPatch,
} from './types';

export type AdminSessionResolution =
  | { status: 'ok'; session: AdminSession }
  | { status: 'unauthenticated' }
  | { status: 'forbidden' };

/**
 * ADMIN-AUTH-01E — identidad de Platform Admin resuelta solo con
 * /api/v1/platform-admin/me/ (nunca con /auth/me/, que es comercial).
 *  - 401: sin sesión de admin válida (sin cookies, vencida) → login.
 *  - 403 u otro error: hay sesión pero no es una identidad de admin válida
 *    (token comercial, bootstrap sin MFA, rol revocado) → prohibido.
 */
export async function resolveAdminSession(): Promise<AdminSessionResolution> {
  try {
    const session = await serverApiFetch<AdminSession>('/api/v1/platform-admin/me/');
    return { status: 'ok', session };
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) {
      return { status: 'unauthenticated' };
    }
    return { status: 'forbidden' };
  }
}

/**
 * Fetch the current platform admin session (server-side only).
 * Returns null if the user is not authenticated or not platform staff.
 */
export async function getAdminSession(): Promise<AdminSession | null> {
  const resolution = await resolveAdminSession();
  return resolution.status === 'ok' ? resolution.session : null;
}

/**
 * Fetch admin dashboard metrics (server-side only).
 */
export async function getAdminDashboardMetrics(): Promise<AdminDashboardMetrics | null> {
  try {
    return await serverApiFetch<AdminDashboardMetrics>('/api/v1/platform-admin/dashboard/metrics/');
  } catch {
    return null;
  }
}

// ── Phase 2: Clients ─────────────────────────────────────────────────────────

export async function getAdminClients(params: Record<string, string> = {}): Promise<AdminClientList | null> {
  try {
    const qs = new URLSearchParams(params).toString();
    return await serverApiFetch<AdminClientList>(`/api/v1/platform-admin/clients/?${qs}`);
  } catch {
    return null;
  }
}

export async function getAdminClientDetail(id: number): Promise<AdminClientDetail | null> {
  try {
    return await serverApiFetch<AdminClientDetail>(`/api/v1/platform-admin/clients/${id}/`);
  } catch {
    return null;
  }
}

export async function getAdminClientKPIs(): Promise<AdminClientKPIs | null> {
  try {
    return await serverApiFetch<AdminClientKPIs>('/api/v1/platform-admin/clients/kpis/');
  } catch {
    return null;
  }
}

// ── Phase 2: Subscriptions ───────────────────────────────────────────────────

export async function getAdminSubscriptions(params: Record<string, string> = {}): Promise<AdminSubscriptionList | null> {
  try {
    const qs = new URLSearchParams(params).toString();
    return await serverApiFetch<AdminSubscriptionList>(`/api/v1/platform-admin/subscriptions/?${qs}`);
  } catch {
    return null;
  }
}

export async function getAdminSubscriptionDetail(id: string): Promise<AdminSubscriptionDetail | null> {
  try {
    return await serverApiFetch<AdminSubscriptionDetail>(`/api/v1/platform-admin/subscriptions/${id}/`);
  } catch {
    return null;
  }
}

export async function getAdminSubscriptionKPIs(): Promise<AdminSubscriptionKPIs | null> {
  try {
    return await serverApiFetch<AdminSubscriptionKPIs>('/api/v1/platform-admin/subscriptions/kpis/');
  } catch {
    return null;
  }
}

// ── Phase 2: Notes ───────────────────────────────────────────────────────────

export async function getAdminNotes(targetType: string, targetId: string): Promise<{ results: AdminInternalNote[] } | null> {
  try {
    return await serverApiFetch<{ results: AdminInternalNote[] }>(
      `/api/v1/platform-admin/notes/?target_type=${encodeURIComponent(targetType)}&target_id=${encodeURIComponent(targetId)}`
    );
  } catch {
    return null;
  }
}

// ── Phase 3: Tickets ─────────────────────────────────────────────────────────

export async function getAdminTickets(params: Record<string, string> = {}): Promise<AdminTicketList | null> {
  try {
    const qs = new URLSearchParams(params).toString();
    return await serverApiFetch<AdminTicketList>(`/api/v1/platform-admin/tickets/?${qs}`);
  } catch {
    return null;
  }
}

export async function getAdminTicketDetail(id: string): Promise<AdminTicketDetail | null> {
  try {
    return await serverApiFetch<AdminTicketDetail>(`/api/v1/platform-admin/tickets/${id}/`);
  } catch {
    return null;
  }
}

export async function getAdminTicketKPIs(): Promise<AdminTicketKPIs | null> {
  try {
    return await serverApiFetch<AdminTicketKPIs>('/api/v1/platform-admin/tickets/kpis/');
  } catch {
    return null;
  }
}

export async function getAdminStaff(): Promise<{ results: AdminStaffMember[] } | null> {
  try {
    return await serverApiFetch<{ results: AdminStaffMember[] }>('/api/v1/platform-admin/staff/');
  } catch {
    return null;
  }
}

// ── Phase 4: Reports ─────────────────────────────────────────────────────────

export async function getAdminReportingOverview(): Promise<AdminReportingOverview | null> {
  try {
    return await serverApiFetch<AdminReportingOverview>('/api/v1/platform-admin/reports/overview/');
  } catch {
    return null;
  }
}

export async function getAdminReportingAlerts(severity?: string): Promise<AdminReportingAlertsResponse | null> {
  try {
    const qs = severity ? `?severity=${encodeURIComponent(severity)}` : '';
    return await serverApiFetch<AdminReportingAlertsResponse>(`/api/v1/platform-admin/reports/alerts/${qs}`);
  } catch {
    return null;
  }
}

// ── Phase 5: Blog CMS ───────────────────────────────────────────────────────

export async function getAdminBlogPosts(params: Record<string, string> = {}): Promise<AdminBlogPostList | null> {
  try {
    const qs = new URLSearchParams(params).toString();
    return await serverApiFetch<AdminBlogPostList>(`/api/v1/platform-admin/blog/posts/?${qs}`);
  } catch {
    return null;
  }
}

export async function getAdminBlogPostDetail(id: string): Promise<AdminBlogPostDetail | null> {
  try {
    return await serverApiFetch<AdminBlogPostDetail>(`/api/v1/platform-admin/blog/posts/${encodeURIComponent(id)}/`);
  } catch {
    return null;
  }
}

export async function getAdminBlogPostKPIs(): Promise<AdminBlogPostKPIs | null> {
  try {
    return await serverApiFetch<AdminBlogPostKPIs>('/api/v1/platform-admin/blog/posts/kpis/');
  } catch {
    return null;
  }
}

export async function getAdminBlogCategories(): Promise<{ results: AdminBlogCategory[] } | null> {
  try {
    return await serverApiFetch<{ results: AdminBlogCategory[] }>('/api/v1/platform-admin/blog/categories/');
  } catch {
    return null;
  }
}

// ── Promo Codes ──────────────────────────────────────────────────

export async function getAdminPromoCodes(params: Record<string, string> = {}): Promise<AdminPromoCodeList | null> {
  try {
    const qs = new URLSearchParams(params).toString();
    return await serverApiFetch<AdminPromoCodeList>(`/api/v1/platform-admin/promo-codes/?${qs}`);
  } catch {
    return null;
  }
}

export async function getAdminPromoCodeDetail(id: number): Promise<AdminPromoCodeRow | null> {
  try {
    return await serverApiFetch<AdminPromoCodeRow>(`/api/v1/platform-admin/promo-codes/${id}/`);
  } catch {
    return null;
  }
}

export async function getAdminPromoCodeRedemptions(
  id: number,
  params: Record<string, string> = {},
): Promise<AdminPromoCodeRedemptionList | null> {
  try {
    const qs = new URLSearchParams(params).toString();
    return await serverApiFetch<AdminPromoCodeRedemptionList>(
      `/api/v1/platform-admin/promo-codes/${id}/redemptions/?${qs}`,
    );
  } catch {
    return null;
  }
}

export async function getAdminPromoOptions(): Promise<AdminPromoOptions | null> {
  try {
    return await serverApiFetch<AdminPromoOptions>('/api/v1/platform-admin/promo-codes/options/');
  } catch {
    return null;
  }
}

// ── Notifications (PR-ADMIN-10C/10D) ────────────────────────────────────────

export { getAdminNotifications, getAdminUnreadCount } from './notifications';

// ── QR de Reseñas admin config ────────────────────────────────────────────

export async function getAdminQRReviewsConfig(businessId: number): Promise<import('./types').AdminQRReviewsConfig | null> {
  try {
    return await serverApiFetch<import('./types').AdminQRReviewsConfig>(
      `/api/v1/platform-admin/clients/${businessId}/qr-reviews-config/`,
    );
  } catch {
    return null;
  }
}

export type {
  AdminSession,
  AdminDashboardMetrics,
  AdminClientList,
  AdminClientDetail,
  AdminClientKPIs,
  AdminSubscriptionList,
  AdminSubscriptionDetail,
  AdminSubscriptionKPIs,
  AdminInternalNote,
  AdminTicketList,
  AdminTicketDetail,
  AdminTicketKPIs,
  AdminStaffMember,
  AdminReportingOverview,
  AdminReportingAlertsResponse,
  AdminBlogPostList,
  AdminBlogPostDetail,
  AdminBlogPostKPIs,
  AdminBlogCategory,
  AdminPromoCodeList,
  AdminPromoCodeRow,
  AdminPromoCodeRedemptionList,
  AdminPromoOptions,
  AdminPlanOption,
  AdminQRReviewsConfig,
  AdminQRReviewsConfigPatch,
  AdminClientProvisioningOptions,
};

// ── PROD-14 PR 4.1: WhatsApp (operación centralizada) ───────────────────────

export async function getAdminWhatsAppOverview(): Promise<import('./whatsapp').WhatsAppOpsOverview | null> {
  try {
    return await serverApiFetch('/api/v1/platform-admin/whatsapp/overview/');
  } catch {
    return null;
  }
}

/** Datos de una pestaña de Platform Admin › WhatsApp (null si falla). */
export async function getAdminWhatsAppList<T>(endpoint: string, params: Record<string, string> = {}): Promise<T | null> {
  try {
    const qs = new URLSearchParams(params).toString();
    return await serverApiFetch<T>(`/api/v1/platform-admin/whatsapp/${endpoint}/${qs ? `?${qs}` : ''}`);
  } catch {
    return null;
  }
}
