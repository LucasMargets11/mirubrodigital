import { apiGet, apiPost } from '@/lib/api/client';

import type {
    AIUsageSummary, AdminAIUsageOverview, AdminSubscriptionExtension, AdminSubscriptionExtensionResponse,
    AdminWhatsAppChannelOperationResponse, AdminWhatsAppConnections, AdminWhatsAppLinkBody, AdminWhatsAppLinkResponse,
    AdminWhatsAppDeactivateResponse, AdminWhatsAppRevokeResponse, AdminWhatsAppRotationBody,
    AdminWhatsAppRotationResponse, OperationalMetrics,
} from './types';

/** Consumo comercial de IA del negocio activo (403 `ai_service_not_contracted` sin fuente IA). */
export function getAIUsageSummary() {
    return apiGet<AIUsageSummary>('/api/v1/ai-usage/');
}

/** PROD-08D — Platform Admin: el Business sale solo de la ruta (nunca de `bid`). */
export function getAdminAIUsage(businessId: number) {
    return apiGet<AdminAIUsageOverview>(`/api/v1/platform-admin/clients/${businessId}/ai-usage/`);
}

export type MetricsRange = { date_from?: string; date_to?: string };

export function getAdminOperationalMetrics(businessId: number, range: MetricsRange) {
    const params = new URLSearchParams();
    if (range.date_from) params.set('date_from', range.date_from);
    if (range.date_to) params.set('date_to', range.date_to);
    const qs = params.toString();
    return apiGet<OperationalMetrics>(
        `/api/v1/platform-admin/clients/${businessId}/operational-metrics/${qs ? `?${qs}` : ''}`,
    );
}

/**
 * PROD-09D2 — Extiende la bonificación vigente de Recepcionista (PROD-09D1,
 * solo superadmin). El id de suscripción es el de la fuente comercial real
 * (`source_subscription.id`), nunca la suscripción principal del comercio.
 */
export function extendAdminReceptionSubscription(
    businessId: number, subscriptionId: string, body: AdminSubscriptionExtension,
) {
    return apiPost<AdminSubscriptionExtensionResponse>(
        `/api/v1/platform-admin/clients/${businessId}/subscriptions/${encodeURIComponent(subscriptionId)}/extension/`,
        body,
    );
}

/** PROD-08E2 — Estado local de canales y autorizaciones WhatsApp (solo lectura). */
export function getAdminWhatsAppConnections(businessId: number) {
    return apiGet<AdminWhatsAppConnections>(`/api/v1/platform-admin/clients/${businessId}/whatsapp-connections/`);
}

/**
 * PROD-10D1 — Vinculación asistida (PROD-10C1, solo superadmin). El token va
 * únicamente en este body: nunca en la URL, en caches ni en logs.
 */
export function linkAdminWhatsAppChannel(businessId: number, body: AdminWhatsAppLinkBody) {
    return apiPost<AdminWhatsAppLinkResponse>(`/api/v1/platform-admin/clients/${businessId}/whatsapp-connections/`, body);
}

const connectionsPath = (businessId: number) => `/api/v1/platform-admin/clients/${businessId}/whatsapp-connections`;

/** PROD-10D2 — Reverificación con la credencial guardada (PROD-10C2). Body vacío. */
export function verifyAdminWhatsAppChannel(businessId: number, channelId: string) {
    return apiPost<AdminWhatsAppChannelOperationResponse>(
        `${connectionsPath(businessId)}/${encodeURIComponent(channelId)}/verify/`, {},
    );
}

/** PROD-10D2 — Suscripción de la app central a la WABA (PROD-10C2). Body vacío. */
export function subscribeAdminWhatsAppWebhook(businessId: number, channelId: string) {
    return apiPost<AdminWhatsAppChannelOperationResponse>(
        `${connectionsPath(businessId)}/${encodeURIComponent(channelId)}/subscribe-webhook/`, {},
    );
}

/** PROD-10D2 — Rotación verificada (PROD-10C3A). El token va solo en este body. */
export function rotateAdminWhatsAppAuthorization(businessId: number, authorizationId: string, body: AdminWhatsAppRotationBody) {
    return apiPost<AdminWhatsAppRotationResponse>(
        `${connectionsPath(businessId)}/authorizations/${encodeURIComponent(authorizationId)}/rotate/`, body,
    );
}

/** PROD-10D3 — Revocación LOCAL y terminal (PROD-10C3B). Body exacto `{reason}`. */
export function revokeAdminWhatsAppAuthorization(businessId: number, authorizationId: string, reason: string) {
    return apiPost<AdminWhatsAppRevokeResponse>(
        `${connectionsPath(businessId)}/authorizations/${encodeURIComponent(authorizationId)}/revoke/`, { reason },
    );
}

/** PROD-10D3 — Desactivación de un canal (PROD-10C3B). Body exacto `{reason}`. */
export function deactivateAdminWhatsAppChannel(businessId: number, channelId: string, reason: string) {
    return apiPost<AdminWhatsAppDeactivateResponse>(
        `${connectionsPath(businessId)}/${encodeURIComponent(channelId)}/deactivate/`, { reason },
    );
}
