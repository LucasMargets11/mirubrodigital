from django import forms
from django.contrib import admin

from .models import (
    AgentCapabilityAttestation, AgentChannel, AgentCredential, AgentInstance, ConversationControl, Lead,
    TakeoverCommand, YCloudConnection, YCloudConnectionEvent, embedded_signup_claim,
)


@admin.register(AgentInstance)
class AgentInstanceAdmin(admin.ModelAdmin):
    list_display = ["external_id", "name", "is_enabled", "dedicated_business", "created_at", "disabled_at"]
    list_filter = ["is_enabled"]
    search_fields = ["external_id", "name"]
    # El alcance se cambia solo con `provision_agent --dedicated-business-id /
    # --shared-instance` (valida los canales existentes bajo lock).
    readonly_fields = ["id", "created_at", "dedicated_business"]
    ordering = ["external_id"]

    def get_readonly_fields(self, request, obj=None):
        # external_id es inmutable una vez creado (AgentInstance.save()).
        if obj is None:
            return self.readonly_fields
        fields = [*self.readonly_fields, "external_id"]
        if obj.is_dedicated:
            # Rehabilitar una dedicada exige `provision_agent --resume-instance`
            # (verifica que no haya canales de otro negocio).
            fields += ["is_enabled", "disabled_at"]
        return fields


@admin.register(AgentCredential)
class AgentCredentialAdmin(admin.ModelAdmin):
    """Solo lectura: el alta/rotación es por `provision_agent` (cifra el
    secreto). `encrypted_secret` nunca se muestra ni se edita."""

    list_display = ["key_id", "agent_instance", "status", "created_at", "revoked_at"]
    list_filter = ["status"]
    search_fields = ["key_id", "agent_instance__external_id"]
    fields = ["id", "agent_instance", "key_id", "status", "created_at", "revoked_at"]
    readonly_fields = fields
    ordering = ["-created_at"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class AgentChannelAdminForm(forms.ModelForm):
    """PROD-14: muestra como error de formulario lo que `AgentChannel.save()`
    igual rechaza bajo el lock por WABA (la garantía es el save, no el form)."""

    class Meta:
        model = AgentChannel
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # YC-1: un canal YCloud nace solo con `ycloud_connection --link` (con su
        # conexión en la misma transacción); acá no se ofrece el proveedor.
        if 'provider' in self.fields and (self.instance is None or self.instance._state.adding):
            self.fields['provider'].choices = [
                choice for choice in self.fields['provider'].choices if choice[0] != AgentChannel.Provider.YCLOUD
            ]

    def clean(self):
        cleaned = super().clean()
        business = cleaned.get('business')
        if cleaned.get('is_active') and business is not None and embedded_signup_claim(
            business.pk, cleaned.get('waba_id') or '', {cleaned.get('phone_number_id')},
        ) is not None:
            raise forms.ValidationError('La WABA o el número están vinculados por otro comercio (Embedded Signup).')
        return cleaned


@admin.register(AgentChannel)
class AgentChannelAdmin(admin.ModelAdmin):
    form = AgentChannelAdminForm
    list_display = ["provider", "phone_number_id", "business", "agent_instance", "is_active", "created_at", "deactivated_at"]
    list_filter = ["provider", "is_active"]
    search_fields = ["phone_number_id", "agent_instance__external_id"]
    raw_id_fields = ["business"]
    readonly_fields = ["id", "created_at"]
    ordering = ["-created_at"]

    def get_readonly_fields(self, request, obj=None):
        # YC-1: un canal YCloud no se edita acá (identidad inmutable por trigger;
        # se revoca con `ycloud_connection --revoke`).
        if obj is not None and obj.provider == AgentChannel.Provider.YCLOUD:
            return [field.name for field in self.model._meta.fields]
        if obj is not None:
            return [*self.readonly_fields, "provider"]
        return self.readonly_fields


@admin.register(YCloudConnection)
class YCloudConnectionAdmin(admin.ModelAdmin):
    """YC-1: solo lectura y SIN secretos (ni cifrados). Todo cambio pasa por
    `manage.py ycloud_connection` (auditado)."""

    list_display = ["id", "business", "status", "credential_generation", "created_at", "revoked_at"]
    list_filter = ["status"]
    fields = [
        "id", "business", "agent_instance", "channel", "webhook_endpoint_id", "status", "restriction_scope",
        "restriction_code", "restricted_at", "restriction_cleared_at", "credential_generation",
        "autoreply_approved_at", "autoreply_approved_generation", "data_processing_authorization_ref",
        "data_processing_reviewed_at", "history_import", "revoked_at", "revoked_code", "created_at", "updated_at",
    ]
    readonly_fields = fields
    raw_id_fields = ["business", "channel"]
    ordering = ["-created_at"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(YCloudConnectionEvent)
class YCloudConnectionEventAdmin(YCloudConnectionAdmin):
    list_display = ["connection", "kind", "outcome", "effect", "occurred_at", "received_at"]
    list_filter = ["kind", "outcome"]
    fields = [
        "id", "connection", "provider_event_id", "kind", "detail_code", "waba_id", "phone_number_id", "occurred_at",
        "received_at", "outcome", "effect",
    ]
    readonly_fields = fields
    raw_id_fields = ["connection"]
    ordering = ["-received_at"]


@admin.register(AgentCapabilityAttestation)
class AgentCapabilityAttestationAdmin(YCloudConnectionAdmin):
    list_display = ["agent_instance", "credential", "capability", "contract_version", "attested_at", "revoked_at"]
    list_filter = ["capability"]
    fields = ["id", "agent_instance", "credential", "capability", "contract_version", "build_ref", "attested_at",
              "revoked_at"]
    readonly_fields = fields
    raw_id_fields = []
    ordering = ["-attested_at"]


@admin.register(Lead)
class LeadAdmin(admin.ModelAdmin):
    list_display = ["id", "business", "source", "status", "outcome", "needs_attention_at", "created_at"]
    list_filter = ["source", "status", "outcome"]
    raw_id_fields = ["business", "assigned_to", "customer", "appointment", "closed_by", "acknowledged_by"]
    readonly_fields = ["id", "created_at", "updated_at"]
    ordering = ["-created_at"]


class _ReadOnlyAdmin(admin.ModelAdmin):
    """Solo lectura: el estado lo mueven la acción humana y la entrega al agente
    (services.takeover), nunca una edición manual."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(ConversationControl)
class ConversationControlAdmin(_ReadOnlyAdmin):
    list_display = ["external_conversation_id", "business", "state", "command_version", "agent_applied_version",
                    "last_error_code", "updated_at"]
    list_filter = ["state"]
    search_fields = ["external_conversation_id"]
    raw_id_fields = ["business", "taken_by"]
    ordering = ["-updated_at"]

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields]


@admin.register(TakeoverCommand)
class TakeoverCommandAdmin(_ReadOnlyAdmin):
    # Sin secretos ni payload: el comando no los guarda.
    list_display = ["conversation_control", "version", "action", "status", "result", "attempts", "last_status",
                    "last_error", "next_attempt_at", "created_at"]
    list_filter = ["status", "action", "result"]
    search_fields = ["conversation_control__external_conversation_id", "event_id"]
    raw_id_fields = ["conversation_control", "requested_by", "requested_from_lead"]
    ordering = ["-created_at"]

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields]
