"""Rutas máquina-a-máquina del agente (montadas en /api/v1/integrations/agent/).

Separadas de la API humana del CRM (/api/v1/leads/, `urls.py`).
"""
from django.urls import path, re_path

from .ai_telemetry_views import AgentAIExecutionView
from .views import (
    AgentAppointmentContextView, AgentLeadSyncView, AgentReceptionistConfigView, AgentWhatsAppAccountUpdatesView,
    AgentWhatsAppCredentialRejectionsView, AgentWhatsAppCredentialV3View, AgentWhatsAppCredentialView,
    AgentYCloudAccountEventsView, AgentYCloudWebhookSecretView,
)

urlpatterns = [
    # PROD-02E4A: telemetría operativa de IA (no autoriza ejecuciones).
    path('ai-executions/', AgentAIExecutionView.as_view(), name='agent-ai-executions'),
    path(
        'leads/<uuid:external_lead_id>/appointment-context/',
        AgentAppointmentContextView.as_view(), name='agent-appointment-context',
    ),
    path('leads/<uuid:external_lead_id>/', AgentLeadSyncView.as_view(), name='agent-lead-sync'),
    # PROD-03C: configuración de Recepcionista IA (solo lectura, HMAC).
    re_path(
        r'^businesses/(?P<business_id>[0-9]{1,18})/channels/(?P<phone_number_id>[0-9]{1,32})/receptionist-config/$',
        AgentReceptionistConfigView.as_view(), name='agent-receptionist-config',
    ),
    # PROD-04C: credencial WhatsApp del canal (HMAC, nonce fail-closed, no-store).
    re_path(
        r'^channels/(?P<phone_number_id>[0-9]{1,32})/whatsapp-credential/$',
        AgentWhatsAppCredentialView.as_view(), name='agent-whatsapp-credential',
    ),
    # YC-1: contrato v3 (discriminado por proveedor), secreto del webhook YCloud
    # y eventos de cuenta YCloud. Detrás de AGENT_WHATSAPP_CREDENTIAL_V3_ENABLED.
    re_path(
        r'^channels/(?P<phone_number_id>[0-9]{1,32})/whatsapp-credential/v3/$',
        AgentWhatsAppCredentialV3View.as_view(), name='agent-whatsapp-credential-v3',
    ),
    re_path(
        r'^ycloud/connections/(?P<endpoint_ref>[0-9a-f]{64})/webhook-secret/$',
        AgentYCloudWebhookSecretView.as_view(), name='agent-ycloud-webhook-secret',
    ),
    path(
        'whatsapp/ycloud-account-events/', AgentYCloudAccountEventsView.as_view(),
        name='agent-ycloud-account-events',
    ),
    # PROD-14 PR 3: account_update de Meta reenviado por el agente (HMAC).
    path('whatsapp/account-updates/', AgentWhatsAppAccountUpdatesView.as_view(), name='agent-whatsapp-account-updates'),
    # PROD-14 PR 3.1: rechazos de credencial de Meta informados por el agente (HMAC).
    path(
        'whatsapp/credential-rejections/', AgentWhatsAppCredentialRejectionsView.as_view(),
        name='agent-whatsapp-credential-rejections',
    ),
]
