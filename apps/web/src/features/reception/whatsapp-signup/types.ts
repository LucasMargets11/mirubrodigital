/**
 * PROD-14 (PR 2) — Contrato v1 de `/api/v1/whatsapp/embedded-signup/`
 * (backend PR 1, `services/whatsapp_embedded_signup.py`). Solo lo que el
 * panel usa; el backend es la fuente de verdad de autorización y estado.
 */

export const EMBEDDED_SIGNUP_CONTRACT_VERSION = 1;

export type EmbeddedSignupBlocker =
    | 'embedded_signup_disabled'
    | 'not_configured'
    | 'client_not_eligible'
    | 'agent_instance_unavailable'
    | 'automatic_attention_must_be_paused';

/** Valores públicos por diseño: los necesitan `FB.init` y `FB.login`. */
export type EmbeddedSignupMetaConfig = {
    app_id: string | null;
    config_id: string | null;
    graph_version: string | null;
    extras: Record<string, string>;
};

export type OnboardingMode = 'cloud_api' | 'coexistence';

/** Número activo del comercio según Mi Rubro (no consulta a Meta). */
export type ConnectedChannel = {
    id: string;
    display_phone_number: string | null;
    verified_name: string | null;
    onboarding_mode: OnboardingMode | null;
    source: 'embedded_signup' | 'assisted';
    /** PR 3 (aditivo): `authorization_revoked` = Meta retiró o rechazó el acceso. */
    status: 'active' | 'attention_required' | 'authorization_revoked';
};

/** PR 3: desconexión voluntaria (`POST channels/<id>/disconnect/`). */
export type WhatsAppDisconnection = {
    contract_version: number;
    disconnection_id: string;
    channel_id: string;
    display_phone_number: string | null;
    status: 'in_progress' | 'action_required' | 'completed';
    webhook: 'pending' | 'unsubscribed' | 'kept_in_use' | 'not_applicable' | 'access_lost' | 'unconfirmed';
    attention_paused: boolean;
    error: { code: string; retryable: boolean } | null;
    /**
     * PR 3.1: los cuatro efectos por separado. Desuscribir los webhooks NO es
     * revocar permisos en Meta: `meta_permissions` es siempre `not_revoked`.
     */
    steps?: WhatsAppDisconnectionSteps;
    created_at: string;
    completed_at: string | null;
};

export type WhatsAppDisconnectionSteps = {
    local: 'completed';
    webhooks: WhatsAppDisconnection['webhook'];
    meta_permissions: 'not_revoked';
    credential: 'deleted' | 'pending' | 'not_owned';
};

export type EmbeddedSignupStatus =
    | 'started'
    | 'exchanging'
    | 'exchanged'
    | 'registering'
    | 'registered'
    | 'linked'
    | 'completed'
    | 'failed'
    | 'canceled'
    | 'expired';

export type EmbeddedSignupAttempt = {
    contract_version: number;
    attempt_id: string;
    status: EmbeddedSignupStatus;
    onboarding_mode: OnboardingMode | null;
    error: { code: string; retryable: boolean; step: string | null } | null;
    channel: {
        id: string;
        phone_number_id: string;
        waba_id: string;
        display_phone_number: string | null;
        verified_name: string | null;
    } | null;
    steps: { registration: string | null; webhook: string | null };
    expires_at: string | null;
    resume_deadline: string | null;
};

export type EmbeddedSignupReadiness = {
    contract_version: number;
    enabled: boolean;
    coexistence_enabled: boolean;
    can_connect: boolean;
    blockers: EmbeddedSignupBlocker[] | string[];
    meta: EmbeddedSignupMetaConfig | null;
    /** PR 2 (aditivo). Ausente en un backend anterior: se trata como desconocido. */
    connection?: { channels: ConnectedChannel[] } | null;
    active_attempt?: EmbeddedSignupAttempt | null;
    /** PR 3 (aditivo): la desconexión más reciente que todavía importa mostrar. */
    disconnection?: WhatsAppDisconnection | null;
};

/** 201 de `POST attempts/`: el token de intento llega UNA sola vez. */
export type StartedAttempt = EmbeddedSignupAttempt & {
    attempt_token: string;
    meta: EmbeddedSignupMetaConfig | null;
};

export type FinishEvent = 'FINISH' | 'FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING';

export type CompleteBody = {
    attempt_token: string;
    code: string;
    event: FinishEvent;
    waba_id: string;
    phone_number_id: string;
    meta_business_id?: string;
};

export type CancelBody = {
    attempt_token: string;
    event: 'CANCEL' | 'ERROR';
    current_step?: string;
    error_code?: string;
    meta_session_id?: string;
};

/** Forma normalizada de los errores del backend. */
export type EmbeddedSignupErrorBody = {
    code: string;
    detail?: string;
    field?: string | null;
    retryable?: boolean;
    blockers?: string[];
};

/** Estados en los que el alta sigue viva del lado del servidor. */
export const PROCESSING_STATUSES: readonly EmbeddedSignupStatus[] = ['exchanging'];
export const RESUMABLE_STATUSES: readonly EmbeddedSignupStatus[] = ['exchanged', 'registering', 'registered', 'linked'];
export const TERMINAL_STATUSES: readonly EmbeddedSignupStatus[] = ['completed', 'failed', 'canceled', 'expired'];
