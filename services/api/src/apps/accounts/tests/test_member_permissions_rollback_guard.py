"""Resguardo para volver a imágenes que ignoran los ajustes por persona y la
suspensión de membresías (`member_permissions_rollback_guard`). Datos ficticios.
"""
from __future__ import annotations

import io
import json
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.accounts.models import AccessAuditLog, Membership
from apps.accounts.tests import test_member_permissions as base

User = get_user_model()
Scenario, LOCMEM = base.Scenario, base.LOCMEM


@override_settings(CACHES=LOCMEM)
class RollbackGuardTests(TestCase):
    """Antes de volver a imágenes que ignoran ajustes y suspensión, se
    desactivan (is_active=False, que esas imágenes sí aplican) solo las cuentas
    que se ampliarían; al volver a la versión nueva, se restauran."""

    def setUp(self):
        self.s = Scenario()
        self.denied = self.s.member('quitado')
        self.s.configure(self.denied, {'view_dashboard': False})
        self.allowed_only = self.s.member('solo-permitir')
        self.s.configure(self.allowed_only, {'confirm_orders': True})
        self.suspended = self.s.member('suspendido')
        Membership.objects.filter(pk=self.suspended.pk).update(status=Membership.Status.SUSPENDED)
        self.plain = self.s.member('sin-ajustes')
        self.already_off = self.s.member('ya-desactivado')
        self.s.configure(self.already_off, {'view_dashboard': False})
        User.objects.filter(pk=self.already_off.user_id).update(is_active=False)
        self.tmp = Path(tempfile.mkdtemp())

    def _run(self, *args):
        out = io.StringIO()
        call_command('member_permissions_rollback_guard', *args, stdout=out)
        return out.getvalue()

    def _active(self, membership):
        return User.objects.get(pk=membership.user_id).is_active

    def test_plan_lists_only_accounts_that_would_widen(self):
        out = self._run('plan')
        self.assertIn(f'user={self.denied.user_id} ', out)
        self.assertIn('quitados_gestion:view_dashboard', out)
        self.assertIn(f'user={self.suspended.user_id} ', out)
        self.assertIn('membresia_suspended', out)
        for membership in (self.allowed_only, self.plain, self.already_off):
            self.assertNotIn(f'user={membership.user_id} ', out)
        self.assertNotIn(f'user={self.s.owner.pk} ', out)
        self.assertIn('TOTAL cuentas a desactivar: 2', out)
        self.assertTrue(all(self._active(m) for m in (self.denied, self.suspended)))

    def test_apply_blocks_them_and_restore_brings_back_only_those(self):
        record = self.tmp / 'resguardo.json'
        self._run('apply', '--record', str(record))
        self.assertFalse(self._active(self.denied))
        self.assertFalse(self._active(self.suspended))
        self.assertTrue(self._active(self.allowed_only))
        self.assertTrue(self._active(self.plain))
        self.assertTrue(User.objects.get(pk=self.s.owner.pk).is_active)
        data = json.loads(record.read_text(encoding='utf-8'))
        self.assertEqual({u['user_id'] for u in data['users']}, {self.denied.user_id, self.suspended.user_id})
        audits = AccessAuditLog.objects.filter(action='ACCOUNT_DISABLED', details__run_id=data['run_id'])
        self.assertEqual(audits.count(), 2)
        self.assertEqual(sorted(a for u in data['users'] for a in u['audit_ids']), sorted(audits.values_list('pk', flat=True)))
        # Ajustes y estados intactos: no se pierde nada para cuando se vuelva.
        self.denied.refresh_from_db()
        self.assertEqual(self.denied.permissions['services']['gestion'], {'view_dashboard': False})
        self.assertEqual(Membership.objects.get(pk=self.suspended.pk).status, Membership.Status.SUSPENDED)

        # Con la cuenta desactivada no hay ingreso ni sesión (también en esta versión).
        cache.clear()
        login = APIClient().post('/api/v1/auth/login/', {'username': self.denied.user.username, 'password': 'x'}, format='json')
        self.assertNotEqual(login.status_code, 200)

        with self.assertRaises(CommandError):
            self._run('apply', '--record', str(record))

        before = AccessAuditLog.objects.count()
        review = self._run('review', '--record', str(record))
        self.assertIn('Reactivables: 2. Revisión manual: 0.', review)
        self.assertEqual(AccessAuditLog.objects.count(), before)
        self.assertFalse(self._active(self.denied))

        out = self._run('restore', '--record', str(record))
        self.assertIn('Reactivadas: 2. Revisión manual: 0.', out)
        self.assertTrue(self._active(self.denied))
        self.assertTrue(self._active(self.suspended))
        self.assertFalse(self._active(self.already_off))
        # La suspensión sigue vigente en la versión nueva.
        self.assertEqual(Membership.objects.get(pk=self.suspended.pk).status, Membership.Status.SUSPENDED)
        # Repetir no cambia nada.
        again = self._run('restore', '--record', str(record))
        self.assertIn('Reactivadas: 0. Revisión manual: 0. Sin cambios: 2.', again)

    def _old_version_toggle(self, membership, enable):
        """Lo que hace el «Habilitar/Deshabilitar» de las imágenes anteriores."""
        User.objects.filter(pk=membership.user_id).update(is_active=enable)
        if enable:
            Membership.objects.filter(pk=membership.pk).update(status=Membership.Status.ACTIVE)
        AccessAuditLog.objects.create(
            action='ACCOUNT_ENABLED' if enable else 'ACCOUNT_DISABLED', actor=self.s.owner,
            target_user=membership.user, business=self.s.business,
            details={'previous_status': not enable, 'new_status': enable},
        )

    def test_later_changes_go_to_manual_review(self):
        record = self.tmp / 'resguardo.json'
        self._run('apply', '--record', str(record))
        # Durante la vuelta atrás, el dueño habilita y vuelve a deshabilitar a una persona.
        self._old_version_toggle(self.denied, enable=True)
        self._old_version_toggle(self.denied, enable=False)
        # Y habilita a otra, lo que en las imágenes anteriores también activa la membresía.
        self._old_version_toggle(self.suspended, enable=True)
        out = self._run('restore', '--record', str(record))
        self.assertIn(f'user={self.denied.user_id} REVISION_MANUAL (estado_cambiado_despues_del_resguardo)', out)
        self.assertIn(f'user={self.suspended.user_id} REVISION_MANUAL (reactivada_durante_la_vuelta_atras)', out)
        self.assertIn('Reactivadas: 0. Revisión manual: 2.', out)
        self.assertFalse(self._active(self.denied))

    def test_cannot_prove_it_without_audit(self):
        record = self.tmp / 'resguardo.json'
        self._run('apply', '--record', str(record))
        # Auditoría de la corrida borrada o inexistente: no hay prueba, no se reactiva.
        AccessAuditLog.objects.filter(details__reason='member_permissions_rollback_guard').delete()
        out = self._run('restore', '--record', str(record))
        self.assertIn('Reactivadas: 0. Revisión manual: 2.', out)
        self.assertIn('sin_evidencia_de_esta_corrida', out)
        self.assertFalse(self._active(self.denied))

    def test_fallback_sql_selects_the_same_accounts(self):
        from django.db import connection

        from apps.accounts.management.commands.member_permissions_rollback_guard import (
            FALLBACK_SELECT_SQL, affected_users,
        )

        with connection.cursor() as cursor:
            cursor.execute(FALLBACK_SELECT_SQL)
            sql_ids = {row[0] for row in cursor.fetchall()}
        self.assertEqual(sql_ids, {user.pk for user in affected_users()})
        self.assertEqual(sql_ids, {self.denied.user_id, self.suspended.user_id})

    def test_fallback_sql_apply_leaves_the_same_evidence(self):
        from django.db import connection

        from apps.accounts.management.commands.member_permissions_rollback_guard import FALLBACK_APPLY_SQL

        run_id = 'sql-ensayo-1'
        with connection.cursor() as cursor:
            cursor.execute(FALLBACK_APPLY_SQL.replace(":'run_id'", '%s'), [run_id])
            rows = cursor.fetchall()
        self.assertEqual({r[0] for r in rows}, {self.denied.user_id, self.suspended.user_id})
        self.assertTrue(all(r[1] >= 1 for r in rows))
        self.assertFalse(self._active(self.denied))
        self.assertTrue(self._active(self.plain))
        self.assertFalse(self._active(self.already_off))
        # Luego, una baja posterior a mano sobre una de ellas.
        self._old_version_toggle(self.suspended, enable=True)
        self._old_version_toggle(self.suspended, enable=False)
        out = self._run('restore', '--run-id', run_id)
        self.assertIn(f'user={self.denied.user_id} reactivada (desactivada_por_esta_corrida)', out)
        self.assertIn(f'user={self.suspended.user_id} REVISION_MANUAL', out)
        self.assertTrue(self._active(self.denied))
        self.assertFalse(self._active(self.suspended))
        self.assertFalse(self._active(self.already_off))

    def test_restore_rejects_foreign_files_and_unknown_runs(self):
        other = self.tmp / 'otro.json'
        other.write_text(json.dumps({'kind': 'otra-cosa', 'version': 2, 'users': []}), encoding='utf-8')
        with self.assertRaises(CommandError):
            self._run('restore', '--record', str(other))
        with self.assertRaises(CommandError):
            self._run('apply')
        with self.assertRaises(CommandError):
            self._run('restore', '--run-id', 'no-existe')
        with self.assertRaises(CommandError):
            self._run('restore')
