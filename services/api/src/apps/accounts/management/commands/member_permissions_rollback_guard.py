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

Acciones:

  plan     lista las cuentas que se ampliarían, sin escribir nada.
  apply    las desactiva (is_active=False) en una transacción, con una
           auditoría ACCOUNT_DISABLED por membresía que lleva el `run_id` de la
           corrida, y escribe el registro JSON en --record. No toca
           membresías, roles, ajustes ni coberturas.
  review   (solo lectura) para cada cuenta de la corrida, dice si se puede
           reactivar con evidencia o si queda para revisión manual, y muestra
           los cambios de estado auditados después del resguardo.
  restore  ya en la versión nueva, reactiva SOLO las cuentas con evidencia:
           desactivadas hoy y cuya última auditoría de estado
           (ACCOUNT_DISABLED/ACCOUNT_ENABLED) es la desactivación de ESTA
           corrida. Todo lo demás queda en revisión manual, sin tocar.

La corrida se identifica con --record (registro de `apply`) o con --run-id
(la usada por la alternativa SQL, que escribe la misma auditoría).

Cuentas que ya estaban desactivadas no entran en la corrida. Una cuenta con
membresías en varios negocios queda bloqueada en todos: el plan lo muestra.
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.accounts.member_permissions import MEMBER_PERMISSIONS_VERSION
from apps.accounts.models import AccessAuditLog, Membership

RECORD_KIND = 'member_permissions_rollback_guard'
RESTORE_REASON = f'{RECORD_KIND}_restore'
RECORD_VERSION = 2
STATUS_ACTIONS = ('ACCOUNT_DISABLED', 'ACCOUNT_ENABLED')

# Mismo criterio que widening_reasons(), en SQL (PostgreSQL).
_WIDENING_WHERE = (
    "u.is_active AND m.role <> 'owner' AND ("
    "m.status <> 'active' OR ("
    "m.permissions->>'v' = '1' "
    "AND jsonb_path_exists(m.permissions, '$.services.*.* ? (@ == false)')))"
)

# Alternativa sin la imagen nueva: selección (solo lectura) = `plan`.
FALLBACK_SELECT_SQL = (
    "SELECT DISTINCT m.user_id FROM accounts_membership m "
    "JOIN auth_user u ON u.id = m.user_id "
    f"WHERE {_WIDENING_WHERE} ORDER BY 1"
)

# Alternativa sin la imagen nueva: `apply` en UNA sola sentencia (todo o nada).
# Desactiva y escribe la misma auditoría que el comando, con el run_id que
# elige el operador (variable de psql `run_id`). Sin esa auditoría, `restore`
# no reactiva nada. Copiada en docs/deploy/PERMISOS_POR_PERSONA_DESPLIEGUE_Y_VUELTA_ATRAS.md;
# las pruebas la ejecutan y verifican que `restore --run-id` la reconoce.
FALLBACK_APPLY_SQL = (
    "WITH objetivo AS ("
    "SELECT m.user_id, m.business_id FROM accounts_membership m "
    "JOIN auth_user u ON u.id = m.user_id "
    f"WHERE {_WIDENING_WHERE}"
    "), desactivadas AS ("
    "UPDATE auth_user SET is_active = false "
    "WHERE id IN (SELECT user_id FROM objetivo) AND is_active RETURNING id"
    "), auditadas AS ("
    "INSERT INTO accounts_accessauditlog (action, actor_id, target_user_id, business_id, details, "
    "ip_address, user_agent, created_at, actor_type, actor_employee_id, entity_type, entity_id, "
    "before_json, after_json) "
    "SELECT 'ACCOUNT_DISABLED', NULL, o.user_id, o.business_id, "
    "jsonb_build_object('reason', 'member_permissions_rollback_guard', 'run_id', :'run_id', "
    "'via', 'sql', 'at', now()), "
    "NULL, '', now(), 'SYSTEM', NULL, 'user', o.user_id::text, NULL, NULL "
    "FROM objetivo o WHERE o.user_id IN (SELECT id FROM desactivadas) RETURNING target_user_id"
    ") "
    "SELECT d.id AS user_id, "
    "(SELECT count(*) FROM auditadas a WHERE a.target_user_id = d.id) AS auditorias "
    "FROM desactivadas d ORDER BY 1"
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


def _run_audits(run_id: str, reason: str = RECORD_KIND):
    action = 'ACCOUNT_DISABLED' if reason == RECORD_KIND else 'ACCOUNT_ENABLED'
    return AccessAuditLog.objects.filter(action=action, details__reason=reason, details__run_id=run_id)


def assess(user_id: int, run_id: str) -> tuple[str, str, list]:
    """('reactivar'|'revisar'|'nada', motivo, auditorías de estado posteriores al resguardo).

    Solo 'reactivar' cuando la evidencia prueba que la cuenta sigue desactivada
    por ESTA corrida y nadie cambió su estado (con auditoría) después.
    """
    User = get_user_model()
    user = User.objects.filter(pk=user_id).first()
    if user is None:
        return 'nada', 'no_existe', []
    guard_pks = set(_run_audits(run_id).filter(target_user_id=user_id).values_list('pk', flat=True))
    if not guard_pks:
        return 'revisar', 'sin_evidencia_de_esta_corrida', []
    if _run_audits(run_id, RESTORE_REASON).filter(target_user_id=user_id).exists():
        return 'nada', 'ya_restaurada', []
    first = AccessAuditLog.objects.filter(pk__in=guard_pks).order_by('created_at', 'pk').first()
    later = list(
        AccessAuditLog.objects.filter(target_user_id=user_id, action__in=STATUS_ACTIONS, created_at__gte=first.created_at)
        .exclude(pk__in=guard_pks)
        .order_by('created_at', 'pk')
    )
    if user.is_active:
        if later:
            return 'revisar', 'reactivada_durante_la_vuelta_atras', later
        return 'revisar', 'activa_sin_auditoria_que_lo_explique', later
    if later:
        return 'revisar', 'estado_cambiado_despues_del_resguardo', later
    last = (
        AccessAuditLog.objects.filter(target_user_id=user_id, action__in=STATUS_ACTIONS)
        .order_by('-created_at', '-pk').first()
    )
    if last is None or last.pk not in guard_pks:
        return 'revisar', 'ultima_auditoria_no_es_del_resguardo', later
    return 'reactivar', 'desactivada_por_esta_corrida', later


class Command(BaseCommand):
    help = 'Desactiva, revisa y restaura las cuentas que se ampliarían al volver a imágenes sin permisos por persona.'

    def add_arguments(self, parser):
        parser.add_argument('action', choices=['plan', 'apply', 'review', 'restore'])
        parser.add_argument('--record', help='Registro JSON (obligatorio para apply).')
        parser.add_argument('--run-id', help='Corrida a revisar o restaurar (la de la alternativa SQL).')

    def handle(self, *args, action, record=None, run_id=None, **options):
        record = Path(record) if record else None
        if action == 'plan':
            return self._plan()
        if action == 'apply':
            if not record:
                raise CommandError('--record es obligatorio para apply.')
            return self._apply(record)
        run_id, user_ids = self._run(record, run_id)
        self._review(run_id, user_ids, write=(action == 'restore'))

    # ── corrida ─────────────────────────────────────────────────────────────
    def _run(self, record, run_id):
        if bool(record) == bool(run_id):
            raise CommandError('Indicá la corrida con --record o con --run-id (uno solo).')
        user_ids = set()
        if record:
            if not record.exists():
                raise CommandError(f'No existe {record}.')
            payload = json.loads(record.read_text(encoding='utf-8'))
            if payload.get('kind') != RECORD_KIND or payload.get('version') != RECORD_VERSION or not payload.get('run_id'):
                raise CommandError('El archivo no es un registro de este resguardo.')
            run_id = payload['run_id']
            user_ids = {entry['user_id'] for entry in payload['users']}
        # También las cuentas con auditoría de la corrida aunque falten en el registro.
        user_ids |= set(_run_audits(run_id).values_list('target_user_id', flat=True))
        if not user_ids:
            raise CommandError(f'No hay cuentas ni auditoría para la corrida {run_id}.')
        return run_id, sorted(user_ids)

    # ── plan ────────────────────────────────────────────────────────────────
    def _plan(self):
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
        run_id = uuid.uuid4().hex
        entries = []
        with transaction.atomic():
            User = get_user_model()
            for user, items in affected_users().items():
                if not User.objects.filter(pk=user.pk, is_active=True).update(is_active=False):
                    continue
                audit_ids = [
                    AccessAuditLog.objects.create(
                        action='ACCOUNT_DISABLED', actor=None, actor_type=AccessAuditLog.ActorType.SYSTEM,
                        target_user=user, business=membership.business, entity_type='user', entity_id=str(user.pk),
                        details={'reason': RECORD_KIND, 'run_id': run_id, 'via': 'command',
                                 'widening': reasons, 'at': now.isoformat()},
                    ).pk
                    for membership, reasons in items
                ]
                entries.append({
                    'user_id': user.pk, 'audit_ids': audit_ids,
                    'memberships': [
                        {'membership_id': m.pk, 'business_id': m.business_id, 'role': m.role, 'reasons': reasons}
                        for m, reasons in items
                    ],
                })
            payload = {
                'kind': RECORD_KIND, 'version': RECORD_VERSION, 'run_id': run_id,
                'created_at': now.isoformat(), 'users': entries,
            }
            record.parent.mkdir(parents=True, exist_ok=True)
            record.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding='utf-8')
        self.stdout.write(f'Desactivadas {len(entries)} cuentas. run_id={run_id} Registro: {record}')

    # ── review / restore ────────────────────────────────────────────────────
    def _review(self, run_id: str, user_ids: list[int], write: bool):
        User = get_user_model()
        counts = {'reactivar': 0, 'revisar': 0, 'nada': 0}
        with transaction.atomic():
            for user_id in user_ids:
                verdict, why, later = assess(user_id, run_id)
                counts[verdict] += 1
                if verdict == 'reactivar' and write:
                    business_id = _run_audits(run_id).filter(target_user_id=user_id).values_list('business_id', flat=True).first()
                    User.objects.filter(pk=user_id, is_active=False).update(is_active=True)
                    AccessAuditLog.objects.create(
                        action='ACCOUNT_ENABLED', actor=None, actor_type=AccessAuditLog.ActorType.SYSTEM,
                        target_user_id=user_id, business_id=business_id, entity_type='user', entity_id=str(user_id),
                        details={'reason': RESTORE_REASON, 'run_id': run_id},
                    )
                    label = 'reactivada'
                else:
                    label = {'reactivar': 'reactivable', 'revisar': 'REVISION_MANUAL', 'nada': 'sin_cambios'}[verdict]
                self.stdout.write(f'user={user_id} {label} ({why})')
                for audit in later:
                    actor = audit.actor_id or audit.actor_type
                    self.stdout.write(f'    {audit.created_at.isoformat()} {audit.action} actor={actor} business={audit.business_id}')
        verb = 'Reactivadas' if write else 'Reactivables'
        self.stdout.write(
            f'run_id={run_id} {verb}: {counts["reactivar"]}. Revisión manual: {counts["revisar"]}. '
            f'Sin cambios: {counts["nada"]}.'
        )
