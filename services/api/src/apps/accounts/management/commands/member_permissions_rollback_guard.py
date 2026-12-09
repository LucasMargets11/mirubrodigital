"""Resguardo para volver a imágenes que ignoran los ajustes por persona.

Las imágenes anteriores a los permisos por persona:
  * ignoran `Membership.permissions`: una persona con un permiso QUITADO
    recupera lo que da su rol (se amplía);
  * ignoran `Membership.status`: una membresía suspendida o inactiva vuelve a
    entrar (se amplía);
  * ignoran las coberturas: quien tenía Caja temporal la pierde (se reduce,
    no hace falta hacer nada).
Lo único que esas imágenes sí aplican es `User.is_active = False` (ingreso
rechazado y sesiones abiertas en 401).

Uso, SIEMPRE con la versión nueva todavía en servicio (o con su imagen en un
contenedor de un solo uso contra la misma base):

  plan     lista las cuentas que se ampliarían, sin escribir nada.
  apply    las desactiva (is_active=False), audita y escribe el registro
           JSON en --record. No toca membresías, roles ni ajustes.
  restore  al volver a la versión nueva, reactiva SOLO las cuentas que
           desactivó este resguardo y que siguen desactivadas por él.

Cuentas que ya estaban desactivadas no se registran ni se reactivan.
Una cuenta con membresías en varios negocios queda bloqueada en todos: el
plan lo muestra para decidir antes de aplicar.
"""
from __future__ import annotations

import json
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.accounts.member_permissions import MEMBER_PERMISSIONS_VERSION
from apps.accounts.models import AccessAuditLog, Membership

RECORD_KIND = 'member_permissions_rollback_guard'
RECORD_VERSION = 1

# Alternativa sin la imagen nueva (PostgreSQL): mismas cuentas que `plan`.
# Copiada en docs/deploy/PERMISOS_POR_PERSONA_DESPLIEGUE_Y_VUELTA_ATRAS.md;
# una prueba verifica que elige las mismas cuentas que el comando.
FALLBACK_SELECT_SQL = (
    "SELECT DISTINCT m.user_id FROM accounts_membership m "
    "JOIN auth_user u ON u.id = m.user_id "
    "WHERE u.is_active AND m.role <> 'owner' AND ("
    "m.status <> 'active' OR ("
    "m.permissions->>'v' = '1' "
    "AND jsonb_path_exists(m.permissions, '$.services.*.* ? (@ == false)'))) "
    "ORDER BY 1"
)


def widening_reasons(membership) -> list[str]:
    """Motivos por los que esta membresía ganaría acceso en las imágenes viejas."""
    reasons = []
    if membership.status != Membership.Status.ACTIVE:
        reasons.append(f'membresia_{membership.status}')
    data = membership.permissions
    if isinstance(data, dict) and data.get('v') == MEMBER_PERMISSIONS_VERSION:
        for service, values in sorted((data.get('services') or {}).items()):
            if not isinstance(values, dict):
                continue
            denied = sorted(code for code, value in values.items() if value is False)
            if denied:
                reasons.append(f'quitados_{service}:' + ','.join(denied))
    return reasons


def affected_users():
    """{user: [(membership, reasons)]} de cuentas ACTIVAS que se ampliarían (sin owners)."""
    result: dict = {}
    memberships = (
        Membership.objects.select_related('user', 'business')
        .exclude(role='owner')
        .filter(user__is_active=True)
        .order_by('user_id', 'business_id')
    )
    for membership in memberships:
        reasons = widening_reasons(membership)
        if reasons:
            result.setdefault(membership.user, []).append((membership, reasons))
    return result


class Command(BaseCommand):
    help = 'Desactiva y luego restaura las cuentas que se ampliarían al volver a imágenes sin permisos por persona.'

    def add_arguments(self, parser):
        parser.add_argument('action', choices=['plan', 'apply', 'restore'])
        parser.add_argument('--record', help='Ruta del registro JSON (obligatoria para apply y restore).')

    def handle(self, *args, action, record=None, **options):
        if action in ('apply', 'restore') and not record:
            raise CommandError('--record es obligatorio para apply y restore.')
        getattr(self, f'_{action}')(Path(record) if record else None)

    # ── plan ────────────────────────────────────────────────────────────────
    def _plan(self, _record):
        affected = affected_users()
        for user, items in affected.items():
            other = Membership.objects.filter(user=user).exclude(pk__in=[m.pk for m, _ in items]).count()
            self.stdout.write(f'user={user.pk} membresias_afectadas={len(items)} otras_membresias={other}')
            for membership, reasons in items:
                self.stdout.write(f'  membership={membership.pk} business={membership.business_id} role={membership.role} {";".join(reasons)}')
        self.stdout.write(f'TOTAL cuentas a desactivar: {len(affected)}')

    # ── apply ───────────────────────────────────────────────────────────────
    def _apply(self, record: Path):
        if record.exists():
            raise CommandError(f'{record} ya existe: no se sobrescribe un registro de resguardo.')
        now = timezone.now()
        entries = []
        with transaction.atomic():
            affected = affected_users()
            User = get_user_model()
            for user, items in affected.items():
                updated = User.objects.filter(pk=user.pk, is_active=True).update(is_active=False)
                if not updated:
                    continue
                memberships = [
                    {'membership_id': m.pk, 'business_id': m.business_id, 'role': m.role, 'reasons': reasons}
                    for m, reasons in items
                ]
                for membership, reasons in items:
                    AccessAuditLog.objects.create(
                        action='ACCOUNT_DISABLED', actor=None, actor_type=AccessAuditLog.ActorType.SYSTEM,
                        target_user=user, business=membership.business,
                        details={'reason': RECORD_KIND, 'widening': reasons, 'at': now.isoformat()},
                    )
                entries.append({'user_id': user.pk, 'memberships': memberships})
            payload = {
                'kind': RECORD_KIND, 'version': RECORD_VERSION, 'created_at': now.isoformat(), 'users': entries,
            }
            record.parent.mkdir(parents=True, exist_ok=True)
            record.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding='utf-8')
        self.stdout.write(f'Desactivadas {len(entries)} cuentas. Registro: {record}')

    # ── restore ─────────────────────────────────────────────────────────────
    def _restore(self, record: Path):
        if not record.exists():
            raise CommandError(f'No existe {record}.')
        payload = json.loads(record.read_text(encoding='utf-8'))
        if payload.get('kind') != RECORD_KIND or payload.get('version') != RECORD_VERSION:
            raise CommandError('El archivo no es un registro de este resguardo.')
        User = get_user_model()
        restored, skipped = 0, []
        with transaction.atomic():
            for entry in payload['users']:
                user = User.objects.filter(pk=entry['user_id']).first()
                if user is None:
                    skipped.append((entry['user_id'], 'no_existe'))
                    continue
                if user.is_active:
                    skipped.append((user.pk, 'ya_activa'))
                    continue
                last = (
                    AccessAuditLog.objects.filter(target_user=user, action__in=('ACCOUNT_DISABLED', 'ACCOUNT_ENABLED'))
                    .order_by('-created_at', '-pk').first()
                )
                # Solo si la última desactivación es la de este resguardo: si alguien
                # la desactivó después a mano, queda desactivada.
                if last is None or last.action != 'ACCOUNT_DISABLED' or (last.details or {}).get('reason') != RECORD_KIND:
                    skipped.append((user.pk, 'desactivada_por_otro_motivo'))
                    continue
                User.objects.filter(pk=user.pk).update(is_active=True)
                AccessAuditLog.objects.create(
                    action='ACCOUNT_ENABLED', actor=None, actor_type=AccessAuditLog.ActorType.SYSTEM,
                    target_user=user, business=last.business,
                    details={'reason': f'{RECORD_KIND}_restore', 'record_created_at': payload.get('created_at')},
                )
                restored += 1
        self.stdout.write(f'Reactivadas {restored} cuentas.')
        for user_id, why in skipped:
            self.stdout.write(f'  omitida user={user_id} ({why})')
