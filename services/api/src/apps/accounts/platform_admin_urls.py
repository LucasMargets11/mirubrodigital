from django.urls import path

from .platform_admin_views import (
    AdminMeView,
    AdminDashboardMetricsView,
)
from .platform_auth_views import (
    AdminLoginView,
    AdminMFAVerifyView,
    AdminMFARecoveryView,
    AdminMFAEnrollView,
    AdminMFAConfirmView,
    AdminMFADisableView,
    AdminLogoutView,
    AdminRefreshView,
    AdminChangePasswordView,
)
from .platform_admin_ai_usage_views import (
    AdminClientAIPoliciesView, AdminClientAIUsageHistoryView, AdminClientAIUsageView,
    AdminClientOperationalMetricsView,
)
from .platform_admin_clients_views import (
    AdminClientServicesView,
    AdminClientSubscriptionExtensionView,
    AdminClientListView,
    AdminClientDetailView,
    AdminClientKPIsView,
    AdminClientProvisioningOptionsView,
)
from .platform_admin_subscriptions_views import (
    AdminSubscriptionListView,
    AdminSubscriptionDetailView,
    AdminSubscriptionKPIsView,    AdminSubscriptionCancelView,)
from .platform_admin_notes_views import (
    AdminInternalNoteListCreateView,
)
from .platform_admin_support_views import (
    AdminTicketListView,
    AdminTicketCreateView,
    AdminTicketDetailView,
    AdminTicketUpdateView,
    AdminTicketMessageCreateView,
    AdminTicketKPIsView,
    AdminStaffListView,
)
from .platform_admin_reporting_views import (
    AdminReportingOverviewView,
    AdminReportingAlertsView,
)
from apps.billing.platform_admin_promo_views import (
    AdminPromoCodeListCreateView,
    AdminPromoCodeDetailView,
    AdminPromoCodeRedemptionsView,
    AdminPromoCodeOptionsView,
)
from .platform_admin_notification_views import (
    AdminNotificationListView,
    AdminNotificationUnreadCountView,
    AdminNotificationMarkReadView,
    AdminNotificationArchiveView,
    AdminNotificationResolveView,
)
from apps.reviews.admin_views import (
    AdminQRReviewsConfigView,
)
from apps.blog.admin_views import (
    AdminBlogPostListView,
    AdminBlogPostCreateView,
    AdminBlogPostKPIsView,
    AdminBlogPostDetailView,
    AdminBlogPostUpdateView,
    AdminBlogPostPublishView,
    AdminBlogPostUnpublishView,
    AdminBlogPostArchiveView,
    AdminBlogPostScheduleView,
    AdminBlogCategoryListCreateView,
    AdminBlogCategoryUpdateView,
)
from apps.leads.receptionist_config_views import AdminClientReceptionistConfigView
from apps.leads.whatsapp_connection_views import (
    AdminClientWhatsAppAuthorizationRevokeView, AdminClientWhatsAppAuthorizationRotateView,
    AdminClientWhatsAppChannelDeactivateView, AdminClientWhatsAppChannelSubscribeView,
    AdminClientWhatsAppChannelVerifyView, AdminClientWhatsAppConnectionsView,
)
from apps.leads.privacy_request_views import (
    AdminPrivacyApproveView, AdminPrivacyCloseView, AdminPrivacyDryRunView, AdminPrivacyExecuteView,
    AdminPrivacyIdentityView, AdminPrivacyRequestDetailView, AdminPrivacyRequestsView, AdminPrivacyResolveMetaView,
)
from apps.leads.whatsapp_operations_views import (
    AdminWhatsAppAuditView, AdminWhatsAppChannelsView, AdminWhatsAppCredentialIncidentsView,
    AdminWhatsAppDeletionRequestsView, AdminWhatsAppDisconnectionCloseView, AdminWhatsAppDisconnectionRetryView,
    AdminWhatsAppDisconnectionsView, AdminWhatsAppIncidentResolutionView, AdminWhatsAppIsolationCheckView,
    AdminWhatsAppIsolationView, AdminWhatsAppOverviewView, AdminWhatsAppSignupsView,
)

urlpatterns = [
    # ── Auth (Phase 1.1 hardening) ───────────────────────────────────────
    path('auth/login/', AdminLoginView.as_view(), name='platform-admin-login'),
    path('auth/mfa-verify/', AdminMFAVerifyView.as_view(), name='platform-admin-mfa-verify'),
    path('auth/mfa-recovery/', AdminMFARecoveryView.as_view(), name='platform-admin-mfa-recovery'),
    path('auth/mfa-enroll/', AdminMFAEnrollView.as_view(), name='platform-admin-mfa-enroll'),
    path('auth/mfa-confirm/', AdminMFAConfirmView.as_view(), name='platform-admin-mfa-confirm'),
    path('auth/mfa-disable/', AdminMFADisableView.as_view(), name='platform-admin-mfa-disable'),
    path('auth/refresh/', AdminRefreshView.as_view(), name='platform-admin-refresh'),
    path('auth/logout/', AdminLogoutView.as_view(), name='platform-admin-logout'),
    path('auth/change-password/', AdminChangePasswordView.as_view(), name='platform-admin-change-password'),
    # ── Data endpoints ───────────────────────────────────────────────────
    path('me/', AdminMeView.as_view(), name='platform-admin-me'),
    path('dashboard/metrics/', AdminDashboardMetricsView.as_view(), name='platform-admin-dashboard-metrics'),
    # ── Clients (Phase 2) ────────────────────────────────────────────────
    path('clients/', AdminClientListView.as_view(), name='platform-admin-clients'),
    path('clients/kpis/', AdminClientKPIsView.as_view(), name='platform-admin-clients-kpis'),
    path('clients/provisioning-options/', AdminClientProvisioningOptionsView.as_view(), name='platform-admin-clients-provisioning-options'),
    path('clients/<int:business_id>/', AdminClientDetailView.as_view(), name='platform-admin-client-detail'),
    path('clients/<int:business_id>/services/', AdminClientServicesView.as_view(), name='platform-admin-client-services'),
    # PROD-09D1: extensión de una bonificación vigente de Recepcionista IA.
    path(
        'clients/<int:business_id>/subscriptions/<uuid:subscription_id>/extension/',
        AdminClientSubscriptionExtensionView.as_view(), name='platform-admin-client-subscription-extension',
    ),
    path('clients/<int:business_id>/qr-reviews-config/', AdminQRReviewsConfigView.as_view(), name='platform-admin-client-qr-reviews-config'),
    # PROD-02E3B: consumo IA comercial del cliente (solo lectura).
    path('clients/<int:business_id>/ai-usage/', AdminClientAIUsageView.as_view(), name='platform-admin-client-ai-usage'),
    path('clients/<int:business_id>/ai-usage/history/', AdminClientAIUsageHistoryView.as_view(), name='platform-admin-client-ai-usage-history'),
    path('clients/<int:business_id>/ai-usage/policies/', AdminClientAIPoliciesView.as_view(), name='platform-admin-client-ai-usage-policies'),
    # PROD-02E4D: métricas operativas (OpenAI + costos estimados + WhatsApp), solo lectura.
    path(
        'clients/<int:business_id>/receptionist-config/', AdminClientReceptionistConfigView.as_view(),
        name='platform-admin-client-receptionist-config',
    ),
    path('clients/<int:business_id>/operational-metrics/', AdminClientOperationalMetricsView.as_view(), name='platform-admin-client-operational-metrics'),
    path(
        'clients/<int:business_id>/whatsapp-connections/', AdminClientWhatsAppConnectionsView.as_view(),
        name='platform-admin-client-whatsapp-connections',
    ),
    # PROD-10C2: reverificación y suscripción del webhook de un canal vinculado.
    path(
        'clients/<int:business_id>/whatsapp-connections/<uuid:channel_id>/verify/',
        AdminClientWhatsAppChannelVerifyView.as_view(), name='platform-admin-client-whatsapp-channel-verify',
    ),
    path(
        'clients/<int:business_id>/whatsapp-connections/<uuid:channel_id>/subscribe-webhook/',
        AdminClientWhatsAppChannelSubscribeView.as_view(), name='platform-admin-client-whatsapp-channel-subscribe',
    ),
    # PROD-10C3A: rotación verificada de una autorización del cliente.
    path(
        'clients/<int:business_id>/whatsapp-connections/authorizations/<uuid:authorization_id>/rotate/',
        AdminClientWhatsAppAuthorizationRotateView.as_view(),
        name='platform-admin-client-whatsapp-authorization-rotate',
    ),
    # PROD-10C3B: revocación local y desactivación (restrictivas, de emergencia).
    path(
        'clients/<int:business_id>/whatsapp-connections/authorizations/<uuid:authorization_id>/revoke/',
        AdminClientWhatsAppAuthorizationRevokeView.as_view(),
        name='platform-admin-client-whatsapp-authorization-revoke',
    ),
    path(
        'clients/<int:business_id>/whatsapp-connections/<uuid:channel_id>/deactivate/',
        AdminClientWhatsAppChannelDeactivateView.as_view(), name='platform-admin-client-whatsapp-channel-deactivate',
    ),
    # ── WhatsApp: operación centralizada (PROD-14 PR 4.1) ──────────────────
    path('whatsapp/overview/', AdminWhatsAppOverviewView.as_view(), name='platform-admin-whatsapp-overview'),
    path('whatsapp/channels/', AdminWhatsAppChannelsView.as_view(), name='platform-admin-whatsapp-channels'),
    path('whatsapp/signups/', AdminWhatsAppSignupsView.as_view(), name='platform-admin-whatsapp-signups'),
    path(
        'whatsapp/disconnections/', AdminWhatsAppDisconnectionsView.as_view(),
        name='platform-admin-whatsapp-disconnections',
    ),
    path(
        'whatsapp/disconnections/<uuid:disconnection_id>/retry/', AdminWhatsAppDisconnectionRetryView.as_view(),
        name='platform-admin-whatsapp-disconnection-retry',
    ),
    path(
        'whatsapp/disconnections/<uuid:disconnection_id>/close/', AdminWhatsAppDisconnectionCloseView.as_view(),
        name='platform-admin-whatsapp-disconnection-close',
    ),
    path(
        'whatsapp/credential-incidents/', AdminWhatsAppCredentialIncidentsView.as_view(),
        name='platform-admin-whatsapp-credential-incidents',
    ),
    path(
        'whatsapp/incidents/resolution/', AdminWhatsAppIncidentResolutionView.as_view(),
        name='platform-admin-whatsapp-incident-resolution',
    ),
    path('whatsapp/isolation/', AdminWhatsAppIsolationView.as_view(), name='platform-admin-whatsapp-isolation'),
    path(
        'whatsapp/isolation/check/', AdminWhatsAppIsolationCheckView.as_view(),
        name='platform-admin-whatsapp-isolation-check',
    ),
    path(
        'whatsapp/deletion-requests/', AdminWhatsAppDeletionRequestsView.as_view(),
        name='platform-admin-whatsapp-deletion-requests',
    ),
    path('whatsapp/audit/', AdminWhatsAppAuditView.as_view(), name='platform-admin-whatsapp-audit'),
    # ── WhatsApp: privacidad y eliminación (PROD-14 PR 4.2) ────────────────
    path('whatsapp/privacy-requests/', AdminPrivacyRequestsView.as_view(), name='platform-admin-privacy-requests'),
    path(
        'whatsapp/privacy-requests/<uuid:request_id>/', AdminPrivacyRequestDetailView.as_view(),
        name='platform-admin-privacy-request',
    ),
    path(
        'whatsapp/privacy-requests/<uuid:request_id>/identity/', AdminPrivacyIdentityView.as_view(),
        name='platform-admin-privacy-identity',
    ),
    path(
        'whatsapp/privacy-requests/<uuid:request_id>/dry-run/', AdminPrivacyDryRunView.as_view(),
        name='platform-admin-privacy-dry-run',
    ),
    path(
        'whatsapp/privacy-requests/<uuid:request_id>/approve/', AdminPrivacyApproveView.as_view(),
        name='platform-admin-privacy-approve',
    ),
    path(
        'whatsapp/privacy-requests/<uuid:request_id>/execute/', AdminPrivacyExecuteView.as_view(),
        name='platform-admin-privacy-execute',
    ),
    path(
        'whatsapp/privacy-requests/<uuid:request_id>/close/', AdminPrivacyCloseView.as_view(),
        name='platform-admin-privacy-close',
    ),
    path(
        'whatsapp/privacy-requests/<uuid:request_id>/resolve-meta/', AdminPrivacyResolveMetaView.as_view(),
        name='platform-admin-privacy-resolve-meta',
    ),
    # ── Subscriptions (Phase 2) ──────────────────────────────────────────
    path('subscriptions/', AdminSubscriptionListView.as_view(), name='platform-admin-subscriptions'),
    path('subscriptions/kpis/', AdminSubscriptionKPIsView.as_view(), name='platform-admin-subscriptions-kpis'),
    path('subscriptions/<str:subscription_id>/', AdminSubscriptionDetailView.as_view(), name='platform-admin-subscription-detail'),
    path('subscriptions/<str:subscription_id>/cancel/', AdminSubscriptionCancelView.as_view(), name='platform-admin-subscription-cancel'),
    # ── Internal Notes (Phase 2) ─────────────────────────────────────────
    path('notes/', AdminInternalNoteListCreateView.as_view(), name='platform-admin-notes'),
    # ── Support Tickets (Phase 3) ────────────────────────────────────────
    path('tickets/', AdminTicketListView.as_view(), name='platform-admin-tickets'),
    path('tickets/create/', AdminTicketCreateView.as_view(), name='platform-admin-ticket-create'),
    path('tickets/kpis/', AdminTicketKPIsView.as_view(), name='platform-admin-tickets-kpis'),
    path('tickets/<str:ticket_id>/', AdminTicketDetailView.as_view(), name='platform-admin-ticket-detail'),
    path('tickets/<str:ticket_id>/update/', AdminTicketUpdateView.as_view(), name='platform-admin-ticket-update'),
    path('tickets/<str:ticket_id>/messages/', AdminTicketMessageCreateView.as_view(), name='platform-admin-ticket-messages'),
    # ── Staff (Phase 3) ──────────────────────────────────────────────────
    path('staff/', AdminStaffListView.as_view(), name='platform-admin-staff'),
    # ── Reports / Monitoring (Phase 4) ───────────────────────────────────
    path('reports/overview/', AdminReportingOverviewView.as_view(), name='platform-admin-reports-overview'),
    path('reports/alerts/', AdminReportingAlertsView.as_view(), name='platform-admin-reports-alerts'),
    # ── Blog CMS (Phase 5) ───────────────────────────────────────────────
    path('blog/posts/', AdminBlogPostListView.as_view(), name='platform-admin-blog-posts'),
    path('blog/posts/create/', AdminBlogPostCreateView.as_view(), name='platform-admin-blog-post-create'),
    path('blog/posts/kpis/', AdminBlogPostKPIsView.as_view(), name='platform-admin-blog-post-kpis'),
    path('blog/posts/<str:post_id>/', AdminBlogPostDetailView.as_view(), name='platform-admin-blog-post-detail'),
    path('blog/posts/<str:post_id>/update/', AdminBlogPostUpdateView.as_view(), name='platform-admin-blog-post-update'),
    path('blog/posts/<str:post_id>/publish/', AdminBlogPostPublishView.as_view(), name='platform-admin-blog-post-publish'),
    path('blog/posts/<str:post_id>/unpublish/', AdminBlogPostUnpublishView.as_view(), name='platform-admin-blog-post-unpublish'),
    path('blog/posts/<str:post_id>/archive/', AdminBlogPostArchiveView.as_view(), name='platform-admin-blog-post-archive'),
    path('blog/posts/<str:post_id>/schedule/', AdminBlogPostScheduleView.as_view(), name='platform-admin-blog-post-schedule'),
    path('blog/categories/', AdminBlogCategoryListCreateView.as_view(), name='platform-admin-blog-categories'),
    path('blog/categories/<int:category_id>/', AdminBlogCategoryUpdateView.as_view(), name='platform-admin-blog-category-update'),
    # ── Notifications (Phase 10C) ────────────────────────────────────────
    path('notifications/', AdminNotificationListView.as_view(), name='platform-admin-notifications'),
    path('notifications/unread-count/', AdminNotificationUnreadCountView.as_view(), name='platform-admin-notifications-unread-count'),
    path('notifications/<uuid:notification_id>/read/', AdminNotificationMarkReadView.as_view(), name='platform-admin-notifications-read'),
    path('notifications/<uuid:notification_id>/archive/', AdminNotificationArchiveView.as_view(), name='platform-admin-notifications-archive'),
    path('notifications/<uuid:notification_id>/resolve/', AdminNotificationResolveView.as_view(), name='platform-admin-notifications-resolve'),
    # ── Promo Codes ──────────────────────────────────────────────────────
    path('promo-codes/', AdminPromoCodeListCreateView.as_view(), name='platform-admin-promo-codes'),
    path('promo-codes/options/', AdminPromoCodeOptionsView.as_view(), name='platform-admin-promo-code-options'),
    path('promo-codes/<int:promo_id>/', AdminPromoCodeDetailView.as_view(), name='platform-admin-promo-code-detail'),
    path('promo-codes/<int:promo_id>/redemptions/', AdminPromoCodeRedemptionsView.as_view(), name='platform-admin-promo-code-redemptions'),
]
