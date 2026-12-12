"""Permisos por persona (membresía) y coberturas temporales.

Dos capas por encima del mapa del rol, aplicadas solo desde
`service_permissions.membership_effective_permissions` (punto único):

1. **Permanentes** — `Membership.permissions`, JSON versionado::

       {"v": 1, "services": {"gestion": {"receive_stock": true, "view_reports": false}}}

   Sin `"v": 1` el campo se ignora entero (contenido previo desconocido). Los
   valores son literales: no se arrastran permisos derivados (p. ej. activar
   `manage_stock` no concede `receive_stock`).

2. **Coberturas** — `MembershipPermissionGrant`: un permiso de la lista cerrada
   `COVERABLE_PERMISSIONS`, con inicio y fin. Vale solo mientras
   `starts_at <= ahora < ends_at` y no fue revocada; vence sola. La duración
   máxima es `settings.MEMBER_COVERAGE_MAX_HOURS`: sin valor configurado no se
   pueden otorgar coberturas (decisión pendiente del negocio).

Restricciones comunes:
* solo capacidades del registro del servicio activo, nunca `manage_users`,
  Leads ni agenda, y dentro de `SERVICE_PERMISSION_SCOPE` cuando exista;
* un permiso que el plan no incluye no se concede (al escribir se rechaza; al
  evaluar se ignora, por si el plan cambió después);
* nunca para `owner` ni `professional`;
* nada de esto toca `RolePermissionOverride` ni a los operadores con PIN.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Dict, Iterable, Mapping, Optional

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.accounts.rbac import SERVICE_PERMISSION_SCOPE
from apps.accounts.rbac_registry import get_registry

MEMBER_PERMISSIONS_VERSION = 1

# Capacidades que nunca se personalizan por persona.
_NEVER_PER_MEMBER = frozenset({'manage_users'})
_LEADS = frozenset({'view_leads', 'manage_leads', 'manage_agent_channels', 'view_ai_usage'})
_AGENDA = frozenset({'view_appointments', 'manage_appointments', 'manage_reminder_automations'})
NON_ASSIGNABLE_PERMISSIONS = _NEVER_PER_MEMBER | _LEADS | _AGENDA

NON_CUSTOMIZABLE_ROLES = frozenset({'owner', 'professional'})

# Lista cerrada de permisos que admiten cobertura temporal.
COVERABLE_PERMISSIONS = frozenset({'view_cash', 'manage_cash'})

# Entitlement del plan que exige cada permiso (servicio → permiso → entitlement).
# Refleja los módulos que las vistas exigen hoy con `required_entitlement`
# (caja, tesorería, comprobantes, reportes, clientes): un permiso individual
# no puede abrir un módulo que el plan no incluye. No agrega restricciones que
# las vistas no tengan.
PERMISSION_ENTITLEMENTS: Dict[str, Dict[str, str]] = {
    'gestion': {
        'view_cash': 'gestion.cash',
        'manage_cash': 'gestion.cash',
        'view_reports_cash': 'gestion.reports',
        'view_finance': 'gestion.treasury',
        'manage_finance': 'gestion.treasury',
        'view_invoices': 'gestion.invoices',
        'issue_invoices': 'gestion.invoices',
        'void_invoices': 'gestion.invoices',
        'emit_dev_invoices': 'gestion.invoices',
        'view_reports': 'gestion.reports',
        'view_reports_sales': 'gestion.reports',
        'view_reports_products': 'gestion.reports',
        'export_reports': 'gestion.reports',
        'view_customers': 'gestion.customers',
        'manage_customers': 'gestion.customers',
        'manage_customer_notes': 'gestion.customers',
    },
}


# Facultades que da el ROL y que el mapa de permisos no controla: el servidor
# las decide por rol, sin mirar los permisos efectivos, así que «Quitar» no las
# revoca. Se muestran en la pantalla para no presentar el mapa como completo.
# Si cambia alguno de estos controles, actualizar esta lista (hay pruebas que
# verifican cada una contra su control real):
#   * operadores con PIN   → employee_views._can_manage_employees
#   * entrada a sucursales → access._try_resolve_inherited_membership y
#                            service_permissions.INHERITING_ROLES
#   * asistente inicial    → business.onboarding_views (rol owner/admin)
ROLE_INHERENT_POWERS: Dict[str, tuple] = {
    'admin': (
        {
            'code': 'manage_pin_operators',
            'title': 'Operadores de Caja con PIN',
            'description': 'Crear, editar, suspender y reactivar operadores con PIN, y restablecer su PIN.',
        },
        {
            'code': 'branch_access',
            'title': 'Entrar a las sucursales',
            'description': 'Opera en las sucursales del negocio. Allí rigen estos mismos permisos, incluidos los quitados.',
        },
        {
            'code': 'onboarding_assistant',
            'title': 'Asistente de configuración inicial',
            'description': 'Usar el asistente de configuración del negocio.',
        },
    ),
}


def role_inherent_powers(role: str) -> list:
    return [dict(power) for power in ROLE_INHERENT_POWERS.get(role, ())]


class MemberPermissionError(Exception):
    """Error de validación con código estable para la API."""

    def __init__(self, code: str, message: str, *, field: Optional[str] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field

    def as_dict(self) -> dict:
        # `detail` es lo que muestra el cliente web (ApiError.message).
        data = {'code': self.code, 'error': self.message, 'detail': self.message}
        if self.field:
            data['field'] = self.field
        return data


# ── Universo y plan ─────────────────────────────────────────────────────────

def assignable_permissions(service: str) -> frozenset:
    codes = {cap.code for cap in get_registry().get_by_service(service)}
    scope = SERVICE_PERMISSION_SCOPE.get(service)
    if scope is not None:
        codes &= set(scope)
    return frozenset(codes - NON_ASSIGNABLE_PERMISSIONS)


def plan_entitlements(business, service: str) -> frozenset:
    from apps.billing.runtime import resolve_subscription

    resolved = resolve_subscription(business, service_type=service)
    if not resolved.access_granted:
        return frozenset()
    return frozenset(resolved.entitlements)


def plan_allows(code: str, service: str, entitlements: Iterable[str]) -> bool:
    required = PERMISSION_ENTITLEMENTS.get(service, {}).get(code)
    return required is None or required in entitlements


# Nombre del módulo para explicar en pantalla por qué el plan bloquea un permiso.
ENTITLEMENT_LABELS = {
    'gestion.cash': 'Caja',
    'gestion.treasury': 'Tesorería',
    'gestion.invoices': 'Comprobantes',
    'gestion.reports': 'Reportes',
    'gestion.customers': 'Clientes',
}


def plan_block_reason(code: str, service: str, entitlements: Iterable[str]) -> Optional[str]:
    """Texto para la pantalla si el plan no incluye el módulo del permiso; si no, None."""
    if plan_allows(code, service, entitlements):
        return None
    required = PERMISSION_ENTITLEMENTS[service][code]
    label = ENTITLEMENT_LABELS.get(required, required)
    return f'El plan del negocio no incluye {label}: este permiso no tiene efecto aunque se permita.'


def is_customizable(membership) -> bool:
    return membership.role not in NON_CUSTOMIZABLE_ROLES


# ── Permanentes ─────────────────────────────────────────────────────────────

def has_overrides(membership) -> bool:
    """True si la membresía tiene algún valor individual válido guardado (cualquier servicio)."""
    data = membership.permissions
    if not isinstance(data, dict) or data.get('v') != MEMBER_PERMISSIONS_VERSION:
        return False
    services = data.get('services')
    return isinstance(services, dict) and any(
        isinstance(values, dict) and any(isinstance(v, bool) for v in values.values())
        for values in services.values()
    )


def stored_overrides(membership, service: str) -> Dict[str, bool]:
    """Valores válidos guardados para `service` (ignora formato desconocido)."""
    data = membership.permissions
    if not isinstance(data, dict) or data.get('v') != MEMBER_PERMISSIONS_VERSION:
        return {}
    services = data.get('services')
    if not isinstance(services, dict):
        return {}
    values = services.get(service)
    if not isinstance(values, dict):
        return {}
    allowed = assignable_permissions(service)
    return {code: value for code, value in values.items() if code in allowed and isinstance(value, bool)}


def validate_overrides(membership, service: str, payload: Mapping[str, object], entitlements: Iterable[str]) -> Dict[str, bool]:
    """Valida un reemplazo completo. `None` = «según rol» (no se guarda)."""
    if not is_customizable(membership):
        raise MemberPermissionError('role_not_customizable', 'Los permisos de este rol no se personalizan por persona.')
    if not isinstance(payload, Mapping):
        raise MemberPermissionError('invalid_payload', 'Se esperaba un objeto {permiso: true|false|null}.')
    allowed = assignable_permissions(service)
    entitlements = frozenset(entitlements)
    cleaned: Dict[str, bool] = {}
    for code, value in payload.items():
        if code not in allowed:
            raise MemberPermissionError(
                'permission_not_assignable', f'El permiso {code} no se puede asignar por persona en {service}.', field=code,
            )
        if value is None:
            continue
        if not isinstance(value, bool):
            raise MemberPermissionError('invalid_value', f'El valor de {code} debe ser true, false o null.', field=code)
        if value and not plan_allows(code, service, entitlements):
            raise MemberPermissionError(
                'plan_entitlement_required', f'El plan del negocio no incluye {code}.', field=code,
            )
        cleaned[code] = value
    return cleaned


@transaction.atomic
def replace_overrides(membership, service: str, payload: Mapping[str, object], entitlements: Iterable[str]):
    """Reemplaza los valores de `service`; devuelve (antes, después)."""
    from apps.accounts.models import Membership

    locked = Membership.objects.select_for_update().get(pk=membership.pk)
    cleaned = validate_overrides(locked, service, payload, entitlements)
    before = stored_overrides(locked, service)
    data = locked.permissions if isinstance(locked.permissions, dict) and locked.permissions.get('v') == MEMBER_PERMISSIONS_VERSION else None
    data = dict(data) if data else {'v': MEMBER_PERMISSIONS_VERSION, 'services': {}}
    services = dict(data.get('services') or {})
    if cleaned:
        services[service] = dict(sorted(cleaned.items()))
    else:
        services.pop(service, None)
    data['services'] = services
    locked.permissions = data
    locked.save(update_fields=['permissions', 'updated_at'])
    membership.permissions = locked.permissions
    return before, dict(sorted(cleaned.items()))


# ── Coberturas ──────────────────────────────────────────────────────────────

def coverage_max_duration() -> Optional[timedelta]:
    hours = getattr(settings, 'MEMBER_COVERAGE_MAX_HOURS', None)
    if hours in (None, ''):
        return None
    hours = float(hours)
    if hours <= 0:
        return None
    return timedelta(hours=hours)


def active_coverage_codes(membership, service: str, now=None) -> frozenset:
    from apps.accounts.models import MembershipPermissionGrant

    now = now or timezone.now()
    return frozenset(
        MembershipPermissionGrant.objects.filter(
            membership=membership, service=service, revoked_at__isnull=True,
            starts_at__lte=now, ends_at__gt=now, permission__in=COVERABLE_PERMISSIONS,
        ).values_list('permission', flat=True)
    )


# Tolerancia para un inicio «ahora» enviado por el cliente (relojes distintos).
_START_TOLERANCE = timedelta(minutes=2)


@transaction.atomic
def create_coverage(membership, *, service: str, permission: str, starts_at, ends_at, reason: str, actor, entitlements):
    from apps.accounts.models import Membership, MembershipPermissionGrant

    max_duration = coverage_max_duration()
    if max_duration is None:
        raise MemberPermissionError(
            'coverage_not_configured',
            'Las coberturas temporales no están habilitadas: falta definir la duración máxima.',
        )
    locked = Membership.objects.select_for_update().get(pk=membership.pk)
    if locked.status != Membership.Status.ACTIVE:
        raise MemberPermissionError('membership_inactive', 'La membresía no está activa.')
    if not is_customizable(locked):
        raise MemberPermissionError('role_not_customizable', 'Este rol no admite coberturas.')
    if permission not in COVERABLE_PERMISSIONS or permission not in assignable_permissions(service):
        raise MemberPermissionError('permission_not_coverable', f'El permiso {permission} no admite cobertura.', field='permission')
    if not plan_allows(permission, service, entitlements):
        raise MemberPermissionError('plan_entitlement_required', f'El plan del negocio no incluye {permission}.', field='permission')
    reason = (reason or '').strip()
    if not reason:
        raise MemberPermissionError('reason_required', 'El motivo es obligatorio.', field='reason')
    now = timezone.now()
    starts_at = starts_at or now
    if starts_at < now - _START_TOLERANCE:
        raise MemberPermissionError('starts_in_past', 'La cobertura no puede empezar en el pasado.', field='starts_at')
    if ends_at is None or ends_at <= starts_at:
        raise MemberPermissionError('invalid_window', 'El fin debe ser posterior al inicio.', field='ends_at')
    if ends_at - starts_at > max_duration:
        raise MemberPermissionError(
            'coverage_too_long', f'La cobertura supera la duración máxima ({max_duration}).', field='ends_at',
        )
    overlapping = MembershipPermissionGrant.objects.filter(
        membership=locked, service=service, permission=permission, revoked_at__isnull=True,
        starts_at__lt=ends_at, ends_at__gt=starts_at,
    ).exists()
    if overlapping:
        raise MemberPermissionError('coverage_overlap', 'Ya hay una cobertura de ese permiso en ese período.')
    return MembershipPermissionGrant.objects.create(
        membership=locked, service=service, permission=permission, starts_at=starts_at, ends_at=ends_at,
        reason=reason[:255], created_by=actor,
    )


@transaction.atomic
def revoke_coverage(grant, *, actor):
    from apps.accounts.models import MembershipPermissionGrant

    locked = MembershipPermissionGrant.objects.select_for_update().get(pk=grant.pk)
    now = timezone.now()
    if locked.revoked_at is not None:
        raise MemberPermissionError('already_revoked', 'La cobertura ya estaba revocada.')
    if locked.ends_at <= now:
        raise MemberPermissionError('already_ended', 'La cobertura ya terminó.')
    locked.revoked_at = now
    locked.revoked_by = actor
    locked.save(update_fields=['revoked_at', 'revoked_by'])
    return locked


# ── Aplicación (solo desde membership_effective_permissions) ────────────────

def apply_member_layers(membership, service: str, base_map: Dict[str, bool], *, now=None) -> Dict[str, bool]:
    if not is_customizable(membership):
        return base_map
    overrides = stored_overrides(membership, service)
    coverages = active_coverage_codes(membership, service, now=now)
    if not overrides and not coverages:
        return base_map
    entitlements = plan_entitlements(membership.business, service)
    result = dict(base_map)
    for code, value in overrides.items():
        if value and not plan_allows(code, service, entitlements):
            continue
        result[code] = value
    for code in coverages:
        if plan_allows(code, service, entitlements):
            result[code] = True
    return result


# ── Cambio de rol ───────────────────────────────────────────────────────────
#
# Cambiar el rol NO borra los ajustes individuales ni las coberturas: siguen
# guardados y se aplican sobre el rol nuevo. Como eso puede sorprender, el
# cambio de rol exige confirmación explícita cuando la persona tiene alguno, y
# muestra antes el efecto previsto con el rol nuevo.

def pending_coverages(membership, now=None):
    """Coberturas no revocadas que todavía no terminaron (vigentes o programadas)."""
    from apps.accounts.models import MembershipPermissionGrant

    now = now or timezone.now()
    return list(
        MembershipPermissionGrant.objects.filter(membership=membership, revoked_at__isnull=True, ends_at__gt=now)
        .order_by('starts_at')
    )


def role_change_preview(membership, new_role: str, now=None) -> dict:
    """Efecto previsto de pasar `membership` a `new_role` sobre sus ajustes y coberturas.

    `effect` de cada ajuste: `sigue_aplicando` (difiere del rol nuevo),
    `coincide_con_el_rol` (el rol nuevo ya da lo mismo), `sin_efecto_por_plan`
    o `sin_efecto_con_este_rol` (owner/professional: quedan guardados y vuelven
    a aplicarse si regresa a un rol personalizable).
    """
    from apps.accounts.service_permissions import role_default_map

    now = now or timezone.now()
    registry = {cap.code: cap.title for cap in get_registry().get_all()}
    applies = new_role not in NON_CUSTOMIZABLE_ROLES
    data = membership.permissions
    services = (
        data.get('services') if isinstance(data, dict) and data.get('v') == MEMBER_PERMISSIONS_VERSION else None
    ) or {}
    overrides = []
    for service in sorted(services):
        stored = stored_overrides(membership, service)
        if not stored:
            continue
        current_map = role_default_map(membership.business, membership.role, service)
        new_map = role_default_map(membership.business, new_role, service)
        entitlements = plan_entitlements(membership.business, service)
        for code, value in sorted(stored.items()):
            new_default = bool(new_map.get(code, False))
            if not applies:
                effect = 'sin_efecto_con_este_rol'
            elif value and not plan_allows(code, service, entitlements):
                effect = 'sin_efecto_por_plan'
            elif value == new_default:
                effect = 'coincide_con_el_rol'
            else:
                effect = 'sigue_aplicando'
            overrides.append({
                'service': service, 'code': code, 'title': registry.get(code, code), 'value': value,
                'role_default_current': bool(current_map.get(code, False)),
                'role_default_new': new_default, 'effect': effect,
            })
    coverages = [
        {
            'id': str(grant.pk), 'service': grant.service, 'permission': grant.permission,
            'title': registry.get(grant.permission, grant.permission),
            'starts_at': grant.starts_at.isoformat(), 'ends_at': grant.ends_at.isoformat(),
            'state': 'active' if grant.starts_at <= now else 'scheduled',
            'effect': 'sigue_aplicando' if applies else 'sin_efecto_con_este_rol',
        }
        for grant in pending_coverages(membership, now)
    ]
    return {
        'previous_role': membership.role,
        'new_role': new_role,
        'adjustments_apply_with_new_role': applies,
        'overrides': overrides,
        'coverages': coverages,
        'has_adjustments': bool(overrides or coverages),
    }
