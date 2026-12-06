/**
 * Texto legible de un error de la API operativa (POS).
 *
 * `error` puede ser un string o un objeto estructurado `{ code, message, ... }`
 * (p. ej. OUT_OF_STOCK de la venta: «Lata: quedan 3 disponibles en Local.»).
 *
 * Bloque TJ.2: también interpreta los errores de validación por campo de DRF,
 * p. ej. `{"payments": ["La suma de pagos (…) no coincide con el total de la
 * venta (…)."]}` o `{"items": [{"quantity": ["…"]}]}`. Muestra el texto del
 * servidor tal cual (sin atribuirle una causa que el servidor no confirma),
 * hasta {@link MAX_FIELD_MESSAGES} mensajes y {@link MAX_MESSAGE_LENGTH}
 * caracteres cada uno. Si no reconoce la forma devuelve `undefined` y quien
 * llama usa su mensaje genérico. Nunca devuelve HTML ni trazas.
 */

const MAX_FIELD_MESSAGES = 2;
const MAX_MESSAGE_LENGTH = 200;

function isSafeText(value: string): boolean {
  const text = value.trim();
  if (!text) return false;
  // HTML (páginas de error), trazas de Python o volcados: no se muestran.
  if (/<[a-z!/][^>]*>/i.test(text)) return false;
  if (/traceback|\bfile ".*", line \d+/i.test(text)) return false;
  return true;
}

function clip(text: string): string {
  const clean = text.trim().replace(/\s+/g, ' ');
  return clean.length > MAX_MESSAGE_LENGTH ? `${clean.slice(0, MAX_MESSAGE_LENGTH - 1)}…` : clean;
}

/** Mensajes de un valor de error DRF: string, lista o dict anidado (≤ 3 niveles). */
function collectMessages(value: unknown, out: string[], depth = 0): void {
  if (out.length >= MAX_FIELD_MESSAGES || depth > 3) return;
  if (typeof value === 'string') {
    if (isSafeText(value) && !out.includes(clip(value))) out.push(clip(value));
    return;
  }
  if (Array.isArray(value)) {
    for (const item of value) collectMessages(item, out, depth + 1);
    return;
  }
  if (value && typeof value === 'object') {
    for (const item of Object.values(value as Record<string, unknown>)) {
      collectMessages(item, out, depth + 1);
    }
  }
}

export function posApiErrorText(payload: unknown): string | undefined {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) return undefined;
  const { error, detail } = payload as { error?: unknown; detail?: unknown };
  if (typeof error === 'string' && isSafeText(error)) return clip(error);
  if (error && typeof error === 'object') {
    const message = (error as { message?: unknown }).message;
    if (typeof message === 'string' && isSafeText(message)) return clip(message);
  }
  if (typeof detail === 'string' && isSafeText(detail)) return clip(detail);

  // Errores por campo (DRF ValidationError): { campo: [mensajes] | {…} }.
  const messages: string[] = [];
  for (const [field, value] of Object.entries(payload as Record<string, unknown>)) {
    if (field === 'error' || field === 'detail' || field === 'code') continue;
    collectMessages(value, messages);
    if (messages.length >= MAX_FIELD_MESSAGES) break;
  }
  return messages.length ? messages.join(' · ') : undefined;
}
