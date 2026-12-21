/**
 * PROD-14 (PR 2) — Textos para el comercio. Nunca se muestran códigos ni
 * mensajes técnicos del backend o de Meta: cada código conocido tiene un texto
 * propio y el resto cae en uno genérico.
 */
import type { IncompleteReason } from './signup-session';

export const BLOCKER_MESSAGES: Record<string, string> = {
    not_configured: 'La conexión con WhatsApp todavía no está disponible. El equipo de Mi Rubro está terminando de configurarla.',
    client_not_eligible: 'Tu plan de Recepcionista IA todavía no permite conectar WhatsApp. Escribile al equipo de Mi Rubro.',
    agent_instance_unavailable: 'Tu agente todavía no está listo para recibir un número. El equipo de Mi Rubro tiene que terminar de prepararlo.',
    automatic_attention_must_be_paused:
        'Para conectar un número, la atención automática tiene que estar pausada. Pedile al equipo de Mi Rubro que la pause y volvé a intentarlo.',
};

export function blockerMessage(code: string): string {
    return BLOCKER_MESSAGES[code] ?? 'Por ahora no se puede conectar WhatsApp desde el panel. Escribile al equipo de Mi Rubro.';
}

/** Códigos de error del intento (`error.code`) o del pedido (`code`). */
const ERROR_MESSAGES: Record<string, string> = {
    // Meta / autorización
    authorization_code_invalid: 'Meta no aceptó la autorización. Volvé a conectar desde el principio.',
    exchange_outcome_unknown: 'No pudimos confirmar la autorización con Meta. Volvé a conectar desde el principio.',
    resource_scope_unverified: 'La cuenta elegida en Meta no quedó autorizada para Mi Rubro. Volvé a conectar y compartí la cuenta de WhatsApp Business completa.',
    phone_number_not_in_waba: 'El número elegido no pertenece a la cuenta de WhatsApp Business autorizada. Volvé a intentarlo.',
    onboarding_mode_mismatch: 'El tipo de conexión no coincide con el número elegido. Volvé a intentarlo.',
    coexistence_disabled: 'Ese número se usa en la app WhatsApp Business. Conectar números compartidos con la app todavía no está disponible.',
    // Aislamiento / conflictos
    phone_number_unavailable: 'Ese número ya está conectado a otra cuenta. Elegí otro número o escribile al equipo de Mi Rubro.',
    phone_number_in_progress: 'Ese número se está conectando en otra cuenta. Elegí otro número o escribile al equipo de Mi Rubro.',
    waba_shared_with_other_client: 'Esa cuenta de WhatsApp Business ya está en uso en otra cuenta de Mi Rubro. Escribile al equipo de Mi Rubro.',
    channel_credential_conflict: 'Ese número ya tiene otra conexión registrada. Escribile al equipo de Mi Rubro.',
    channel_waba_mismatch: 'Ese número ya tiene otra conexión registrada. Escribile al equipo de Mi Rubro.',
    channel_agent_instance_mismatch: 'Ese número ya tiene otra conexión registrada. Escribile al equipo de Mi Rubro.',
    // Pasos posteriores
    registration_state_unknown: 'El número quedó autorizado, pero falta activarlo para enviar mensajes. El equipo de Mi Rubro lo va a revisar con vos.',
    registration_attempts_exhausted: 'No pudimos activar el número. Escribile al equipo de Mi Rubro.',
    phone_registration_rejected: 'Meta no permitió activar el número. Escribile al equipo de Mi Rubro.',
    registration_unconfirmed: 'Meta todavía no confirmó la activación del número. Probá retomar en unos minutos.',
    automatic_attention_must_be_paused: 'Para terminar la conexión, la atención automática tiene que estar pausada. Pedile al equipo de Mi Rubro que la pause y después retomá.',
    webhook_subscription_unconfirmed: 'Falta confirmar la recepción de mensajes. Probá retomar en unos minutos.',
    channel_missing: 'La conexión quedó incompleta. Escribile al equipo de Mi Rubro.',
    credential_storage_unavailable: 'No pudimos guardar la conexión de forma segura. Probá de nuevo más tarde.',
    whatsapp_credential_unreadable: 'No pudimos continuar con la conexión. Probá retomar en unos minutos.',
    signup_in_progress: 'La conexión se está procesando. Esperá unos segundos.',
    // Intento
    attempt_expired: 'El tiempo para conectar venció. Empezá de nuevo.',
    resume_window_expired: 'Pasó el plazo para retomar esta conexión. Empezá de nuevo.',
    attempt_already_used: 'Esta conexión ya se procesó. Actualizamos el estado.',
    code_already_used: 'Esta autorización ya se usó. Actualizamos el estado.',
    attempt_not_found: 'No encontramos esta conexión. Empezá de nuevo.',
    attempt_token_invalid: 'Esta conexión la inició otra persona o en otra pestaña. Empezá de nuevo desde acá.',
    attempt_not_resumable: 'Esta conexión ya no se puede retomar. Empezá de nuevo.',
    actor_not_authorized: 'Solo el dueño o un administrador del negocio puede conectar WhatsApp.',
    embedded_signup_not_ready: 'Por ahora no se puede conectar WhatsApp. Revisá los avisos de arriba.',
    signup_canceled: 'Cancelaste la conexión en la ventana de Meta. No se conectó ningún número.',
    signup_error: 'La ventana de Meta informó un error. No se conectó ningún número.',
    http_429: 'Hiciste varios intentos seguidos. Esperá un minuto y volvé a probar.',
    http_403: 'Tu rol o tu plan no permiten conectar WhatsApp en este negocio.',
    http_404: 'La conexión con WhatsApp no está disponible.',
};

export function errorMessage(code: string | null | undefined): string {
    return (code && ERROR_MESSAGES[code]) || 'Algo salió mal al conectar WhatsApp. Probá de nuevo en unos minutos.';
}

export const INCOMPLETE_MESSAGES: Record<IncompleteReason, string> = {
    closed: 'La ventana de Meta se cerró antes de terminar. Si no se abrió, revisá que el navegador permita ventanas emergentes para Mi Rubro.',
    no_code: 'Meta no entregó la autorización. Volvé a abrir la ventana y terminá todos los pasos.',
    no_session_info: 'No recibimos los datos de la cuenta desde Meta. Volvé a abrir la ventana y terminá todos los pasos.',
    missing_phone_number: 'Meta no informó qué número elegiste. No se conectó ningún número; escribile al equipo de Mi Rubro.',
    conflicting_session_info: 'Recibimos datos contradictorios desde Meta. Volvé a abrir la ventana y terminá todos los pasos.',
};

export const SDK_ERROR_MESSAGE =
    'No pudimos cargar la ventana de Meta. Revisá tu conexión o si algún bloqueador del navegador la está impidiendo y volvé a intentarlo.';

export const MODE_LABELS: Record<string, string> = {
    cloud_api: 'Número dedicado al agente',
    coexistence: 'Compartido con la app WhatsApp Business',
};

/** PR 3: errores de la desconexión (código del pedido o de la limpieza remota). */
const DISCONNECT_ERROR_MESSAGES: Record<string, string> = {
    channel_not_found: 'No encontramos ese número en este negocio. Actualizamos el estado.',
    channel_not_active: 'Ese número ya no está activo en Mi Rubro. Actualizamos el estado.',
    channel_managed_by_team: 'Este número lo conectó el equipo de Mi Rubro. Para quitarlo, escribile al equipo.',
    channel_changed_concurrently: 'El número cambió mientras lo desconectábamos. Probá de nuevo.',
    confirmation_required: 'Falta confirmar la desconexión.',
    actor_not_authorized: 'Solo el dueño o un administrador del negocio puede desconectar WhatsApp.',
    whatsapp_credential_unreadable: 'Falta un paso que tiene que terminar el equipo de Mi Rubro. No hace falta que hagas nada.',
    http_429: 'Hiciste varios intentos seguidos. Esperá un minuto y volvé a probar.',
    http_403: 'Tu rol o tu plan no permiten desconectar WhatsApp en este negocio.',
    waba_link_in_progress: 'Hay otra conexión en curso con la misma cuenta de WhatsApp Business. Esperamos a que termine.',
};

export function disconnectErrorMessage(code: string | null | undefined): string {
    return (code && DISCONNECT_ERROR_MESSAGES[code]) || 'No pudimos desconectar el número. Probá de nuevo en unos minutos.';
}
