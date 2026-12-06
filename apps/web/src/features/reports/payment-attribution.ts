import type { CashClosure, ReportOperator, ReportPayment } from './types';

export const NOT_RECORDED_LABEL = 'No registrado';

type Attribution = { primary: string; secondary: string | null };

function formatSessionDate(value: string): string {
  return new Intl.DateTimeFormat('es-AR', {
    dateStyle: 'short',
    timeStyle: 'short',
    timeZone: 'America/Argentina/Buenos_Aires',
  }).format(new Date(value));
}

/**
 * Caja de una línea de pago: caja física → terminal → sesión sin nombre.
 * La sesión POS se identifica por quién la abrió y cuándo; eso dice qué caja
 * es, no quién cobró.
 */
export function paymentRegisterLabel(
  payment: Pick<ReportPayment, 'register' | 'terminal' | 'cash_session'>,
): Attribution {
  if (payment.register) {
    return { primary: payment.register.name, secondary: null };
  }
  if (payment.terminal) {
    return { primary: payment.terminal.name, secondary: payment.terminal.code || null };
  }
  const session = payment.cash_session;
  if (!session) {
    return { primary: 'Sin caja', secondary: null };
  }
  const parts: string[] = [];
  if (session.opened_by_name) parts.push(`abierta por ${session.opened_by_name}`);
  if (session.opened_at) parts.push(formatSessionDate(session.opened_at));
  return {
    primary: session.origin === 'pos' ? 'Caja POS sin nombre' : 'Caja sin nombre',
    secondary: parts.length ? `Sesión ${parts.join(' · ')}` : null,
  };
}

/** Quien registró el pago, sin suponer: si el servidor no lo sabe, «No registrado». */
export function paymentOperatorLabel(payment: Pick<ReportPayment, 'operator'>): Attribution {
  return actorLabel(payment.operator);
}

/**
 * Actor con evidencia (pago, cierre de caja), distinguiendo usuario de Gestión
 * y empleado POS. Sin evidencia: «No registrado», nunca otra persona.
 */
export function actorLabel(operator: ReportOperator | null | undefined): Attribution {
  if (!operator) {
    return { primary: NOT_RECORDED_LABEL, secondary: null };
  }
  if (operator.kind === 'employee') {
    return {
      primary: operator.name,
      secondary: operator.code ? `Empleado POS · ${operator.code}` : 'Empleado POS',
    };
  }
  return { primary: operator.name, secondary: 'Usuario de Gestión' };
}

/** Texto de «Cierre:» / «Cerró» de una sesión cerrada. */
export function closerText(closure: Pick<CashClosure, 'closed_by_actor' | 'closed_by'>): string {
  // Servidor anterior sin `closed_by_actor`: solo hay usuario de Gestión.
  if (closure.closed_by_actor === undefined) {
    return closure.closed_by?.name ?? NOT_RECORDED_LABEL;
  }
  const label = actorLabel(closure.closed_by_actor);
  return label.secondary ? `${label.primary} (${label.secondary})` : label.primary;
}
