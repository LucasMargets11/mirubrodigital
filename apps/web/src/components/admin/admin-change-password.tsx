'use client';

import { useRef, useState } from 'react';

import { Modal } from '@/components/ui/modal';
import { ADMIN_LOGIN_PATH } from '@/components/admin/admin-session-keeper';
import {
    FieldMessage,
    INPUT_CLASS,
    LABEL_CLASS,
    describedBy,
} from '@/components/admin/whatsapp-admin-shared';
import { adminChangePassword, type AdminChangePasswordInput } from '@/lib/admin/client';

/**
 * ADMIN-AUTH-01F.1 — cambio de la contraseña propia desde el pie de cuenta
 * del panel. Exige contraseña actual + código de la app autenticadora; el
 * backend revoca todas las sesiones de admin y el panel vuelve al login.
 * Nada del formulario se persiste: se limpia al cerrar, al fallar el código
 * y antes de redirigir.
 */

type Field = keyof AdminChangePasswordInput;
type FieldErrors = Partial<Record<Field, string>>;

const EMPTY: AdminChangePasswordInput = {
    current_password: '',
    new_password: '',
    new_password_confirm: '',
    otp_code: '',
};

const OTP_PATTERN = /^\d{6}$/;
const PREFIX = 'admin-change-password';

const MESSAGES: Record<string, string> = {
    invalid_credentials: 'La contraseña actual o el código de verificación no son válidos.',
    password_mismatch: 'La confirmación no coincide con la nueva contraseña.',
    password_unchanged: 'La nueva contraseña debe ser distinta de la actual.',
    weak_password: 'La nueva contraseña no cumple los requisitos.',
    invalid_request: 'Completá todos los campos.',
    mfa_unavailable: 'No se pudo verificar el segundo factor. Contactá a un superadmin.',
    too_many_attempts: 'Demasiados intentos. Esperá unos minutos antes de reintentar.',
    unauthorized: 'No pudimos validar tu sesión. Recargá la página e intentá de nuevo.',
    unavailable: 'No pudimos completar el cambio ahora. Intentá nuevamente más tarde.',
    network: 'Error de red. Verificá tu conexión e intentá de nuevo.',
};

export function validateChangePassword(values: AdminChangePasswordInput): FieldErrors {
    const errors: FieldErrors = {};
    if (!values.current_password) errors.current_password = 'Ingresá tu contraseña actual.';
    if (!values.new_password) errors.new_password = 'Ingresá la nueva contraseña.';
    else if (values.new_password === values.current_password) {
        errors.new_password = 'Debe ser distinta de la actual.';
    }
    if (!values.new_password_confirm) errors.new_password_confirm = 'Repetí la nueva contraseña.';
    else if (values.new_password && values.new_password_confirm !== values.new_password) {
        errors.new_password_confirm = 'No coincide con la nueva contraseña.';
    }
    if (!OTP_PATTERN.test(values.otp_code)) errors.otp_code = 'Ingresá los 6 dígitos de tu app autenticadora.';
    return errors;
}

function PasswordField({ field, label, autoComplete, value, error, disabled, onChange }: {
    field: Field;
    label: string;
    autoComplete: string;
    value: string;
    error?: string;
    disabled: boolean;
    onChange: (value: string) => void;
}) {
    const id = `${PREFIX}-${field}`;
    return (
        <div>
            <label htmlFor={id} className={LABEL_CLASS}>{label}</label>
            <input id={id} type="password" className={INPUT_CLASS} autoComplete={autoComplete} value={value}
                disabled={disabled} onChange={(e) => onChange(e.target.value)} {...describedBy(id, error)} />
            <FieldMessage id={id} error={error} />
        </div>
    );
}

export function AdminChangePasswordModal({ open, onClose }: { open: boolean; onClose: () => void }) {
    const [values, setValues] = useState<AdminChangePasswordInput>(EMPTY);
    const [fieldErrors, setFieldErrors] = useState<FieldErrors>({});
    const [message, setMessage] = useState<string | null>(null);
    const [details, setDetails] = useState<string[]>([]);
    const [pending, setPending] = useState(false);
    const [done, setDone] = useState(false);
    const submitting = useRef(false);

    const reset = () => {
        setValues(EMPTY);
        setFieldErrors({});
        setMessage(null);
        setDetails([]);
    };

    const close = () => {
        if (pending || done) return;
        reset();
        onClose();
    };

    const set = (field: Field) => (value: string) => setValues((prev) => ({ ...prev, [field]: value }));

    const submit = async (event?: React.FormEvent) => {
        event?.preventDefault();
        if (submitting.current) return;
        const errors = validateChangePassword(values);
        setFieldErrors(errors);
        setMessage(null);
        setDetails([]);
        if (Object.keys(errors).length > 0) return;

        submitting.current = true;
        setPending(true);
        const result = await adminChangePassword(values);
        if (result.status !== 'error') {
            // Éxito o sesión ya cerrada: nada sensible queda en memoria.
            reset();
            setDone(true);
            window.location.assign(ADMIN_LOGIN_PATH);
            return;
        }
        submitting.current = false;
        setPending(false);
        setMessage(MESSAGES[result.code] ?? 'No se pudo cambiar la contraseña. No se modificó nada.');
        if (result.code === 'weak_password') {
            setDetails(result.errors ?? []);
            setFieldErrors({ new_password: 'Elegí una contraseña más segura.' });
        } else if (result.code === 'password_mismatch') {
            setFieldErrors({ new_password_confirm: 'No coincide con la nueva contraseña.' });
        } else if (result.code === 'password_unchanged') {
            setFieldErrors({ new_password: 'Debe ser distinta de la actual.' });
        } else if (result.code === 'invalid_credentials' || result.code === 'too_many_attempts') {
            // Credenciales rechazadas: se borran y se piden de nuevo (el TOTP no se reusa).
            setValues((prev) => ({ ...prev, current_password: '', otp_code: '' }));
        }
    };

    const footer = (
        <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
            <button type="button" onClick={close} disabled={pending || done}
                className="rounded-md border border-slate-300 px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50">
                Cancelar
            </button>
            <button type="submit" form={`${PREFIX}-form`} disabled={pending || done}
                className="rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-50">
                {pending || done ? 'Cambiando…' : 'Cambiar contraseña y cerrar sesiones'}
            </button>
        </div>
    );

    return (
        <Modal open={open} title="Cambiar contraseña" eyebrow="Mi cuenta" onClose={close} footer={footer}>
            <form id={`${PREFIX}-form`} onSubmit={submit} noValidate className="space-y-4">
                <p className="rounded-md border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800">
                    Al cambiar la contraseña se cerrarán <strong>todas</strong> tus sesiones de administración,
                    incluida esta, en todos los dispositivos. Vas a tener que volver a iniciar sesión.
                </p>
                <PasswordField field="current_password" label="Contraseña actual" autoComplete="current-password"
                    value={values.current_password} error={fieldErrors.current_password} disabled={pending || done}
                    onChange={set('current_password')} />
                <PasswordField field="new_password" label="Nueva contraseña" autoComplete="new-password"
                    value={values.new_password} error={fieldErrors.new_password} disabled={pending || done}
                    onChange={set('new_password')} />
                <PasswordField field="new_password_confirm" label="Confirmar nueva contraseña"
                    autoComplete="new-password" value={values.new_password_confirm}
                    error={fieldErrors.new_password_confirm} disabled={pending || done}
                    onChange={set('new_password_confirm')} />
                <div>
                    <label htmlFor={`${PREFIX}-otp_code`} className={LABEL_CLASS}>Código de verificación</label>
                    <input id={`${PREFIX}-otp_code`} className={INPUT_CLASS} inputMode="numeric"
                        autoComplete="one-time-code" maxLength={6} value={values.otp_code} disabled={pending || done}
                        onChange={(e) => set('otp_code')(e.target.value.replace(/\D/g, ''))}
                        {...describedBy(`${PREFIX}-otp_code`, fieldErrors.otp_code)} />
                    <FieldMessage id={`${PREFIX}-otp_code`} error={fieldErrors.otp_code} />
                    <p className="mt-1 text-xs text-slate-500">Los 6 dígitos actuales de tu app autenticadora.</p>
                </div>
                {message ? (
                    <div role="alert" className="rounded-md border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-800">
                        <p>{message}</p>
                        {details.length > 0 ? (
                            <ul className="mt-1 list-disc pl-5">
                                {details.map((d) => <li key={d}>{d}</li>)}
                            </ul>
                        ) : null}
                    </div>
                ) : null}
            </form>
        </Modal>
    );
}
