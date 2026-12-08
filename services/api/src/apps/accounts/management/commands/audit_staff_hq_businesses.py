"""
ADMIN-AUTH-01E (W2 / D3) — auditoría de SOLO LECTURA de negocios de staff.

Lista las membresías de usuarios de Platform Admin y sus negocios, marcando
los que parecen creados automáticamente por `_ensure_membership` ("<nombre>
HQ", el patrón que /auth/me/ generaba para staff antes de 01E).

No modifica, elimina ni reasigna nada: corre dentro de una transacción
READ ONLY de PostgreSQL (cualquier escritura falla) y además hace rollback.
La decisión sobre cada negocio queda para un paso posterior y manual.

Uso:
    python manage.py audit_staff_hq_businesses          # tabla legible
    python manage.py audit_staff_hq_businesses --json   # JSON
"""
import json

from django.core.management.base import BaseCommand
from django.db import connection, transaction


def _auto_hq_name(user) -> str:
    """Mismo nombre que arma _ensure_membership para un usuario nuevo."""
    return f"{user.get_full_name() or user.email or user.get_username()} HQ"


def collect_staff_business_rows() -> list[dict]:
    from apps.accounts.models import AccountProfile, Membership
    from apps.billing.models import SubscriptionV2
    from apps.business.models import Subscription

    staff_ids = list(
        AccountProfile.objects.filter(is_platform_staff=True).values_list('user_id', flat=True)
    )
    rows = []
    memberships = (
        Membership.objects.filter(user_id__in=staff_ids)
        .select_related('user', 'business', 'user__account_profile')
        .order_by('user_id', 'business_id')
    )
    for m in memberships:
        business, user = m.business, m.user
        other_members = Membership.objects.filter(business=business).exclude(user=user).count()
        rows.append({
            'user_id': user.pk,
            'email': user.email,
            'internal_role': getattr(user.account_profile, 'internal_role', None),
            'membership_id': m.pk,
            'membership_role': m.role,
            'membership_status': getattr(m, 'status', None),
            'membership_created_at': m.created_at.isoformat() if m.created_at else None,
            'business_id': business.pk,
            'business_name': business.name,
            'business_status': business.status,
            'business_created_at': business.created_at.isoformat() if business.created_at else None,
            'branches': business.branches.count(),
            'other_members': other_members,
            'legacy_subscription': Subscription.objects.filter(business=business).exists(),
            'subscriptions_v2': SubscriptionV2.objects.filter(business=business).count(),
            'looks_auto_hq': business.name == _auto_hq_name(user) and other_members == 0,
        })
    return rows


class Command(BaseCommand):
    help = 'Read-only audit of businesses/memberships owned by Platform Admin staff (W2).'

    def add_arguments(self, parser):
        parser.add_argument('--json', action='store_true', help='Machine-readable JSON output')

    def handle(self, *args, **options):
        with transaction.atomic():
            if connection.vendor == 'postgresql':
                with connection.cursor() as cursor:
                    cursor.execute('SET TRANSACTION READ ONLY')
            rows = collect_staff_business_rows()
            transaction.set_rollback(True)

        if options['json']:
            self.stdout.write(json.dumps({'rows': rows, 'total': len(rows)}, indent=2))
            return
        if not rows:
            self.stdout.write('Sin membresías de staff: no hay negocios HQ que revisar.')
            return
        for r in rows:
            flag = 'AUTO-HQ?' if r['looks_auto_hq'] else '        '
            self.stdout.write(
                f"{flag} user={r['user_id']} {r['email']} ({r['internal_role']}) "
                f"→ business={r['business_id']} '{r['business_name']}' status={r['business_status']} "
                f"role={r['membership_role']} others={r['other_members']} branches={r['branches']} "
                f"sub_legacy={r['legacy_subscription']} sub_v2={r['subscriptions_v2']} "
                f"created={r['business_created_at']}"
            )
        auto = sum(r['looks_auto_hq'] for r in rows)
        self.stdout.write(f'Total: {len(rows)} membresías de staff; {auto} con patrón HQ automático.')
        self.stdout.write('Solo lectura: no se modificó nada.')
