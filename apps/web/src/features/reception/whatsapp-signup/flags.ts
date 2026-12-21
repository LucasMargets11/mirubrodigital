/**
 * PROD-14 (PR 2) — Bandera de despliegue del frontend, apagada por defecto.
 * Solo evita montar la sección (sin pedidos ni SDK); no autoriza nada: con la
 * bandera encendida el backend sigue decidiendo (`WHATSAPP_EMBEDDED_SIGNUP_ENABLED`).
 */
export function whatsappSignupUiEnabled(): boolean {
    return process.env.NEXT_PUBLIC_WHATSAPP_EMBEDDED_SIGNUP_ENABLED === 'true';
}
