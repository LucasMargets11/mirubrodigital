'use client';

import { useState } from 'react';
import { RefreshCw } from 'lucide-react';

import { AdminWhatsAppChannelActions } from '@/components/admin/admin-whatsapp-channel-actions';
import { AdminWhatsAppLink } from '@/components/admin/admin-whatsapp-link';
import { EmptyState } from '@/components/admin/empty-state';
import { ErrorState } from '@/components/admin/error-state';
import { LoadingState } from '@/components/admin/loading-state';
import { SectionCard } from '@/components/admin/section-card';
import { StatusBadge } from '@/components/admin/status-badge';
import { Button } from '@/components/ui/button';
import { useAdminWhatsAppConnections } from '@/features/reception/hooks';
import type { AttentionState } from '@/features/reception/receptionist-config-form';
import type { AdminWhatsAppChannel, AdminWhatsAppConnections, WhatsAppMetaVerification } from '@/features/reception/types';
import { ApiError } from '@/lib/api/client';
import { formatDateTimeAR } from '@/lib/dates';

const OK = 'bg-emerald-100 text-emerald-700';
const WARN = 'bg-amber-100 text-amber-800';
const BAD = 'bg-red-100 text-red-700';
const NEUTRAL = 'bg-slate-100 text-slate-600';

/**
 * Textos de `local_status` (PROD-08E1). El backend decide el estado: el
 * frontend nunca recalcula reglas de autorización. Un código no listado se
 * muestra como no reconocido, nunca como válido.
 */
const LOCAL_STATUS: Record<string, { label: string; color: string }> = {
    credential_ready: { label: 'Credencial vigente (estado local)', color: OK },
    channel_not_active: { label: 'Canal desactivado', color: NEUTRAL },
    whatsapp_authorization_missing: { label: 'Sin autorización', color: WARN },
    whatsapp_authorization_owner_mismatch: { label: 'Autorización inconsistente', color: BAD },
    whatsapp_authorization_revoked: { label: 'Autorización revocada', color: BAD },
    whatsapp_authorization_invalid: { label: 'Autorización inválida', color: BAD },
    whatsapp_authorization_expired: { label: 'Autorización vencida', color: WARN },
    whatsapp_waba_missing: { label: 'WABA no informada', color: WARN },
    agent_instance_disabled: { label: 'Instancia deshabilitada', color: WARN },
};

const AUTH_KIND: Record<string, string> = { business: 'Del comercio', platform: 'De plataforma' };
const AUTH_STATUS: Record<string, string> = { active: 'activa', revoked: 'revocada', invalid: 'inválida' };

function localStatus(code: string) {
    return LOCAL_STATUS[code] ?? { label: `Estado no reconocido (${code})`, color: BAD };
}

function date(value: string | null | undefined): string {
    return value ? formatDateTimeAR(value) : 'Sin dato';
}

/**
 * PROD-10D1 — Evidencia de Meta (`meta_verification`, PROD-10C1/10C2). Una
 * evidencia `valid` es una observación histórica: nunca se presenta como
 * conectividad actual. Ausente (contrato anterior) o desconocida = sin
 * evidencia, nunca positiva.
 */
const EVIDENCE: Record<string, { label: string; color: string }> = {
    valid: { label: 'Recursos verificados en Meta', color: OK },
    missing: { label: 'Sin verificación en Meta', color: NEUTRAL },
    invalidated: { label: 'Verificación anterior ya no vigente', color: WARN },
    rejected: { label: 'Meta rechazó la última verificación', color: BAD },
};

function observed(value: boolean | null | undefined, yes: string, no: string): string {
    if (value === true) return yes;
    if (value === false) return no;
    return 'Sin dato';
}

type ValidEvidence = Extract<WhatsAppMetaVerification, { status: 'valid' }>;
type RejectedEvidence = Extract<WhatsAppMetaVerification, { status: 'rejected' }>;

function Evidence({ evidence }: { evidence: WhatsAppMetaVerification | undefined }) {
    const status = evidence?.status ?? 'missing';
    const badge = EVIDENCE[status] ?? { label: 'Verificación no reconocida', color: NEUTRAL };
    const valid = status === 'valid' ? (evidence as ValidEvidence) : null;
    const rejected = status === 'rejected' ? (evidence as RejectedEvidence) : null;
    return (
        <div className="space-y-2 rounded-md bg-slate-50 p-3">
            <div className="flex flex-wrap items-center gap-2">
                <StatusBadge label={badge.label} colorClass={badge.color} />
                {valid ? <span className="text-xs text-slate-500">Observado el {date(valid.verified_at)}</span> : null}
                {rejected ? (
                    <span className="text-xs text-slate-500">
                        Comprobado el {date(rejected.checked_at)}{rejected.code ? ` · ${rejected.code}` : ''}
                    </span>
                ) : null}
            </div>
            {valid ? (
                <dl className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
                    <Field label="Número">{valid.phone?.display_phone_number ?? 'Sin dato'}</Field>
                    <Field label="Nombre verificado">{valid.phone?.verified_name ?? 'Sin dato'}</Field>
                    <Field label="Plataforma">{valid.phone?.platform_type ?? 'Sin dato'}</Field>
                    <Field label="Calidad">{valid.phone?.quality_rating ?? 'Sin dato'}</Field>
                    <Field label="App de Mi Rubro en la WABA">
                        {observed(valid.app_subscribed_observed, 'Suscripta (observado)', 'No suscripta (observado)')}
                    </Field>
                    <Field label="Callback alternativo">
                        {observed(valid.override_callback_observed, 'Configurado (observado)', 'No configurado (observado)')}
                    </Field>
                </dl>
            ) : null}
            <p className="text-xs text-slate-500">
                Funcionamiento real sin comprobar: no confirma mensajes recibidos, webhook activo ni respuestas del agente.
            </p>
        </div>
    );
}

/**
 * PROD-12D — Si la conexión requiere intervención (`attention`, regla del
 * backend) y por qué. Sin el dato (contrato anterior) no se muestra nada.
 */
function attentionReason(code: string, channel: AdminWhatsAppChannel): string {
    if (code === 'agent_requests_refused') {
        const refusal = channel.credential_refusals;
        return (
            'El agente pidió la credencial y Mi Rubro la rechazó'
            + (refusal ? ` (último: ${date(refusal.last_refused_at)}${refusal.code ? ` · ${refusal.code}` : ''})` : '')
            + '. Los mensajes que llegan mientras tanto no se guardan ni se recuperan después.'
        );
    }
    if (code === 'meta_verification_rejected') return 'Meta rechazó la última verificación del canal.';
    if (code === 'authorization_expiring_soon') {
        return `La autorización vence el ${date(channel.authorization?.expires_at)}: rotala antes de esa fecha.`;
    }
    return LOCAL_STATUS[code]?.label ?? `Motivo no reconocido (${code})`;
}

function Intervention({ channel }: { channel: AdminWhatsAppChannel }) {
    const attention = channel.attention;
    if (!attention?.required) return null;
    return (
        <div role="alert" className="space-y-1 rounded-md bg-red-50 p-3 text-sm text-red-800">
            <p className="font-medium">Requiere intervención</p>
            {attention.reasons.map((code) => <p key={code}>· {attentionReason(code, channel)}</p>)}
        </div>
    );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
    return (
        <div className="min-w-0">
            <dt className="text-xs uppercase tracking-wide text-slate-400">{label}</dt>
            <dd className="break-words text-sm text-slate-700">{children}</dd>
        </div>
    );
}

type Manage = {
    businessId: number;
    businessName: string;
    attention: AttentionState;
    channels: AdminWhatsAppChannel[];
    busy: boolean;
    setBusy: (busy: boolean) => void;
    restrictiveOnly: boolean;
};

function ChannelItem({ channel, manage }: { channel: AdminWhatsAppChannel; manage: Manage | null }) {
    const status = localStatus(channel.local_status);
    const auth = channel.authorization;
    const instance = channel.agent_instance;

    return (
        <li className="space-y-3 rounded-lg border border-slate-200 p-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
                <p className="text-sm text-slate-500">
                    Phone Number ID{' '}
                    <span className="font-mono font-medium text-slate-900">{channel.phone_number_id}</span>
                </p>
                <StatusBadge label={status.label} colorClass={status.color} />
            </div>
            <Intervention channel={channel} />
            <dl className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
                {channel.waba_id ? (
                    <Field label="WABA ID"><span className="font-mono">{channel.waba_id}</span></Field>
                ) : null}
                <Field label="Canal">
                    {channel.is_active ? 'Activo' : `Desactivado · ${date(channel.deactivated_at)}`}
                </Field>
                <Field label="Instancia del agente">
                    {instance.name} · {instance.is_enabled ? 'habilitada' : `deshabilitada · ${date(instance.disabled_at)}`}
                </Field>
                <Field label="Autorización">
                    {auth
                        ? `${AUTH_KIND[auth.kind] ?? 'Tipo no reconocido'} · ${AUTH_STATUS[auth.status] ?? 'estado no reconocido'}`
                        : 'Sin autorización'}
                </Field>
                {auth ? (
                    <Field label="Vencimiento">
                        {auth.expires_at ? `${date(auth.expires_at)}${auth.expired ? ' · vencida' : ''}` : 'Sin vencimiento informado'}
                    </Field>
                ) : null}
                {auth?.revoked_at ? <Field label="Revocada">{date(auth.revoked_at)}</Field> : null}
                <Field label="Alta del canal">{date(channel.created_at)}</Field>
            </dl>
            <Evidence evidence={channel.meta_verification} />
            {manage ? (
                <AdminWhatsAppChannelActions
                    businessId={manage.businessId}
                    businessName={manage.businessName}
                    channel={channel}
                    channels={manage.channels}
                    attention={manage.attention}
                    disabled={manage.busy}
                    onBusyChange={manage.setBusy}
                    restrictiveOnly={manage.restrictiveOnly}
                />
            ) : null}
        </li>
    );
}

function Body({ data, manage }: { data: AdminWhatsAppConnections; manage: Omit<Manage, 'channels' | 'restrictiveOnly'> | null }) {
    const restrictiveOnly = data.access_scope === 'restrictive_only';
    return (
        <div className="space-y-4">
            {restrictiveOnly ? (
                <p role="status" className="rounded-md bg-amber-50 p-3 text-sm text-amber-800">
                    Acceso de emergencia: este cliente no tiene Recepcionista IA con acceso comercial vigente. Solo se
                    permiten operaciones restrictivas (desactivar canales y revocar autorizaciones).
                </p>
            ) : null}
            <p className="text-xs text-slate-500">
                Estado local registrado en Mi Rubro, evaluado el {date(data.evaluated_at)}.{' '}
                {data.external_verification.performed
                    ? null
                    : 'No se realizó verificación externa con Meta: no indica WhatsApp conectado, agente online ni envío disponible.'}
            </p>
            {data.channels.length === 0 ? (
                <EmptyState
                    title="Sin canales WhatsApp registrados"
                    description="Este cliente no tiene canales asociados a una instancia del agente."
                />
            ) : (
                <ul className="space-y-3">
                    {data.channels.map((channel) => (
                        <ChannelItem
                            key={channel.id}
                            channel={channel}
                            manage={manage ? { ...manage, channels: data.channels, restrictiveOnly } : null}
                        />
                    ))}
                </ul>
            )}
        </div>
    );
}

function errorMessage(error: unknown): string {
    if (error instanceof ApiError && error.status === 403) return 'Tu rol de Platform Admin no puede ver las conexiones WhatsApp.';
    return 'No pudimos cargar las conexiones WhatsApp. Intentá nuevamente en unos minutos.';
}

type SectionProps = {
    businessId: number;
    /** PROD-10D1/10D2: solo superadmin vincula, verifica, suscribe y rota (el backend decide). */
    canLink?: boolean;
    businessName?: string;
    /** Atención automática según la configuración ya leída por el bloque. */
    attention?: AttentionState;
    /**
     * PROD-10D3: montaje de emergencia (cliente sin Recepcionista vigente). Sin
     * conexiones accesibles (404) no se muestra nada; cualquier otro error sí.
     */
    emergency?: boolean;
};

/**
 * PROD-08E2 — Canales y autorizaciones WhatsApp del cliente: estado local
 * de PROD-08E1 y evidencia de Meta (10D1). Sin polling; «Actualizar» vuelve
 * a consultar. Vincular (superadmin) usa el POST de PROD-10C1.
 */
export function AdminWhatsAppConnectionsSection({
    businessId, canLink = false, businessName = '', attention = 'unknown', emergency = false,
}: SectionProps) {
    const query = useAdminWhatsAppConnections(businessId);
    // PROD-10D2: una operación administrativa a la vez en toda la sección.
    const [busy, setBusy] = useState(false);
    const manage = canLink ? { businessId, businessName, attention, busy, setBusy } : null;

    const restrictiveOnly = query.data?.access_scope === 'restrictive_only';
    if (emergency && (query.isLoading || (query.error instanceof ApiError && query.error.status === 404))) return null;

    let body: React.ReactNode;
    if (query.isLoading) body = <LoadingState message="Cargando conexiones…" className="py-8" />;
    else if (query.isError || !query.data) {
        body = <ErrorState title="Conexiones no disponibles" message={errorMessage(query.error)} retry={() => void query.refetch()} />;
    } else body = <Body data={query.data} manage={manage} />;

    return (
        <SectionCard
            title="Conexiones WhatsApp"
            description="Canales y autorizaciones registrados en Mi Rubro, con la última verificación observada en Meta."
            actions={(
                <div className="flex flex-wrap items-start gap-2">
                {canLink && !restrictiveOnly && !emergency ? (
                    <AdminWhatsAppLink
                        key={businessId}
                        businessId={businessId}
                        businessName={businessName}
                        attention={attention}
                        disabled={busy}
                        onBusyChange={setBusy}
                    />
                ) : null}
                <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={() => void query.refetch()}
                    disabled={query.isFetching}
                >
                    <RefreshCw className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
                    {query.isFetching && !query.isLoading ? 'Actualizando…' : 'Actualizar'}
                </Button>
                </div>
            )}
        >
            {body}
        </SectionCard>
    );
}
