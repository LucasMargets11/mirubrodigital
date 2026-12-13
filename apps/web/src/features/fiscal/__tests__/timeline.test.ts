import { describe, expect, it } from 'vitest';

import { buildTimeline } from '../view-models';
import type { AttemptSummary } from '../types';
import { history } from './fixtures';

function reconcileAttempt(extra: Partial<AttemptSummary> = {}): AttemptSummary {
    return {
        id: 'att-manual',
        operation: 'conciliar',
        environment: 'dev',
        outcome: 'ok',
        http_status: 200,
        duration_ms: 900,
        error_detail: '',
        created_at: '2026-12-13T05:00:00Z',
        requested_by: '',
        reconcile_request: null,
        ...extra,
    };
}

describe('historial: conciliación manual y motivo', () => {
    it('muestra quién pidió la conciliación manual y la vincula con su intento', () => {
        const entries = buildTimeline(
            history({
                status: 'issued',
                attempts: [reconcileAttempt({ requested_by: 'Dueño Prueba', reconcile_request: 'mr-1' })],
                reconcile_requests: [
                    {
                        id: 'mr-1',
                        status: 'completed',
                        status_label: 'Consultada',
                        requested_by: 'Dueño Prueba',
                        requested_at: '2026-12-13T04:59:00Z',
                        voucher_status_before: 'review',
                        voucher_status_after: 'issued',
                        attempt: 'att-manual',
                        finished_at: '2026-12-13T05:00:00Z',
                        result_codes: [],
                    },
                ],
            }),
        );
        const requested = entries.find((e) => e.id === 'm-mr-1');
        expect(requested).toMatchObject({ title: 'Conciliación manual pedida', detail: 'Dueño Prueba' });
        const attempt = entries.find((e) => e.id === 't-att-manual');
        expect(attempt?.detail).toContain('pedida por Dueño Prueba');
        expect(entries.find((e) => e.id === 'mf-mr-1')).toBeUndefined();
    });

    it('muestra el motivo de una conciliación que dejó el comprobante en revisión', () => {
        const entries = buildTimeline(
            history({ status: 'review', attempts: [reconcileAttempt({ id: 'att-auto', error_detail: 'unknown_status' })] }),
        );
        const attempt = entries.find((e) => e.id === 't-att-auto');
        expect(attempt?.detail).toContain('unknown_status');
        expect(attempt?.detail).not.toContain('pedida por');
    });

    it('registra una conciliación manual que terminó sin consulta', () => {
        const entries = buildTimeline(
            history({
                status: 'review',
                reconcile_requests: [
                    {
                        id: 'mr-2',
                        status: 'not_run',
                        status_label: 'Sin consulta',
                        requested_by: 'Dueño Prueba',
                        requested_at: '2026-12-13T04:59:00Z',
                        voucher_status_before: 'review',
                        voucher_status_after: 'review',
                        attempt: null,
                        finished_at: '2026-12-13T05:00:00Z',
                        result_codes: ['environment_mismatch'],
                    },
                ],
            }),
        );
        expect(entries.find((e) => e.id === 'mf-mr-2')).toMatchObject({ detail: 'environment_mismatch', tone: 'warn' });
    });
});
