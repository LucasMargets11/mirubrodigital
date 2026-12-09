"""Endpoints del dueño: permisos por persona y coberturas temporales.

Todos son solo para el owner del negocio de la sesión y actúan sobre la
membresía del usuario destino en ESE negocio (sin herencia a sucursales).

  GET  /owner/access/accounts/<user_id>/permissions/
  PUT  /owner/access/accounts/<user_id>/permissions/   {"permissions": {code: true|false|null}}
  GET  /owner/access/accounts/<user_id>/coverages/
  POST /owner/access/accounts/<user_id>/coverages/     {"permission", "ends_at", "starts_at"?, "reason"}
  POST /owner/access/accounts/<user_id>/coverages/<uuid>/revoke/

Cada escritura deja auditoría (MEMBER_PERMISSIONS_UPDATED,
MEMBER_COVERAGE_GRANTED, MEMBER_COVERAGE_REVOKED).
"""
from __future__ import annotations

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from apps.accounts import member_permissions as mp
from apps.accounts.access import resolve_request_membership
from apps.accounts.models import Membership, MembershipPermissionGrant
from apps.accounts.permissions import HasBusinessMembership
from apps.accounts.rbac import permissions_for_service
from apps.accounts.rbac_registry import get_registry
from apps.accounts.service_permissions import effective_permissions, membership_effective_permissions
from apps.business.context import build_business_context


def _owner_and_target(request: Request, user_id: int):
    """(owner_membership, target_membership, service) o una Response de error."""
    membership = resolve_request_membership(request)
    if not membership or membership.role != 'owner':
        return None, None, None, Response(
            {'error': 'Solo el propietario puede administrar permisos por persona'}, status=status.HTTP_403_FORBIDDEN,
        )
    target = Membership.objects.select_related('user', 'business').filter(
        user_id=user_id, business=membership.business,
    ).first()
    if target is None:
        return None, None, None, Response({'error': 'El usuario no pertenece a este negocio'}, status=status.HTTP_404_NOT_FOUND)
    service = build_business_context(membership.business)['service']
    return membership, target, service, None


def _audit(action: str, request: Request, owner_membership, target, details: dict):
    from apps.accounts.owner_views import _log_audit

    _log_audit(
        action=action, actor=request.user, target_user=target.user, business=owner_membership.business,
        request=request, details={'membership_id': target.pk, **details},
    )


def _coverage_data(grant: MembershipPermissionGrant, now) -> dict:
    if grant.revoked_at is not None:
        state = 'revoked'
    elif grant.ends_at <= now:
        state = 'expired'
    elif grant.starts_at > now:
        state = 'scheduled'
    else:
        state = 'active'
    return {
        'id': str(grant.pk),
        'service': grant.service,
        'permission': grant.permission,
        'starts_at': grant.starts_at.isoformat(),
        'ends_at': grant.ends_at.isoformat(),
        'reason': grant.reason,
        'state': state,
        'created_by': grant.created_by_id,
        'created_at': grant.created_at.isoformat(),
        'revoked_at': grant.revoked_at.isoformat() if grant.revoked_at else None,
        'revoked_by': grant.revoked_by_id,
    }


def _permissions_payload(target, service: str) -> dict:
    registry = get_registry()
    assignable = mp.assignable_permissions(service)
    entitlements = mp.plan_entitlements(target.business, service)
    role_map = effective_permissions(target.business, target.role, service)
    overrides = mp.stored_overrides(target, service)
    effective = membership_effective_permissions(target, service=service)
    capabilities = []
    for cap in sorted(registry.get_by_service(service), key=lambda c: (c.module, c.code)):
        if cap.code not in assignable:
            continue
        capabilities.append({
            'code': cap.code,
            'title': cap.title,
            'description': cap.description,
            'module': cap.module,
            'role_default': bool(role_map.get(cap.code, False)),
            'override': overrides.get(cap.code),
            'plan_allows': mp.plan_allows(cap.code, service, entitlements),
            'coverable': cap.code in mp.COVERABLE_PERMISSIONS,
            'effective': bool(effective.get(cap.code, False)),
        })
    return {
        'user_id': target.user_id,
        'membership_id': target.pk,
        'role': target.role,
        'role_display': dict(Membership.ROLE_CHOICES).get(target.role, target.role),
        'status': target.status,
        'service': service,
        'customizable': mp.is_customizable(target),
        'overrides': overrides,
        'capabilities': capabilities,
        'coverage_max_hours': (mp.coverage_max_duration().total_seconds() / 3600) if mp.coverage_max_duration() else None,
    }


@api_view(['GET', 'PUT'])
@permission_classes([IsAuthenticated, HasBusinessMembership])
def member_permissions(request: Request, user_id: int) -> Response:
    owner, target, service, error = _owner_and_target(request, user_id)
    if error is not None:
        return error
    if request.method == 'GET':
        response = Response(_permissions_payload(target, service))
        response['Cache-Control'] = 'no-store'
        return response

    payload = request.data.get('permissions') if isinstance(request.data, dict) else None
    try:
        before, after = mp.replace_overrides(
            target, service, payload if payload is not None else {}, mp.plan_entitlements(target.business, service),
        )
    except mp.MemberPermissionError as exc:
        return Response(exc.as_dict(), status=status.HTTP_400_BAD_REQUEST)
    if before != after:
        _audit('MEMBER_PERMISSIONS_UPDATED', request, owner, target, {
            'service': service, 'before': before, 'after': after,
        })
    target.refresh_from_db()
    return Response(_permissions_payload(target, service))


def _parse_when(value, field: str):
    if value in (None, ''):
        return None
    parsed = parse_datetime(str(value))
    if parsed is None or timezone.is_naive(parsed):
        raise mp.MemberPermissionError('invalid_datetime', f'{field} debe ser una fecha y hora ISO con zona horaria.', field=field)
    return parsed


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated, HasBusinessMembership])
def member_coverages(request: Request, user_id: int) -> Response:
    owner, target, service, error = _owner_and_target(request, user_id)
    if error is not None:
        return error
    now = timezone.now()
    if request.method == 'GET':
        grants = MembershipPermissionGrant.objects.filter(membership=target).order_by('-starts_at')[:100]
        max_duration = mp.coverage_max_duration()
        response = Response({
            'coverable': sorted(mp.COVERABLE_PERMISSIONS),
            'max_hours': max_duration.total_seconds() / 3600 if max_duration else None,
            'enabled': max_duration is not None,
            'coverages': [_coverage_data(g, now) for g in grants],
        })
        response['Cache-Control'] = 'no-store'
        return response

    data = request.data if isinstance(request.data, dict) else {}
    try:
        grant = mp.create_coverage(
            target,
            service=service,
            permission=str(data.get('permission') or ''),
            starts_at=_parse_when(data.get('starts_at'), 'starts_at'),
            ends_at=_parse_when(data.get('ends_at'), 'ends_at'),
            reason=str(data.get('reason') or ''),
            actor=request.user,
            entitlements=mp.plan_entitlements(target.business, service),
        )
    except mp.MemberPermissionError as exc:
        code = status.HTTP_409_CONFLICT if exc.code in ('coverage_not_configured', 'coverage_overlap') else status.HTTP_400_BAD_REQUEST
        return Response(exc.as_dict(), status=code)
    _audit('MEMBER_COVERAGE_GRANTED', request, owner, target, {
        'coverage_id': str(grant.pk), 'service': service, 'permission': grant.permission,
        'starts_at': grant.starts_at.isoformat(), 'ends_at': grant.ends_at.isoformat(), 'reason': grant.reason,
    })
    return Response(_coverage_data(grant, timezone.now()), status=status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsAuthenticated, HasBusinessMembership])
def revoke_member_coverage(request: Request, user_id: int, coverage_id) -> Response:
    owner, target, service, error = _owner_and_target(request, user_id)
    if error is not None:
        return error
    grant = MembershipPermissionGrant.objects.filter(pk=coverage_id, membership=target).first()
    if grant is None:
        return Response({'error': 'Cobertura no encontrada'}, status=status.HTTP_404_NOT_FOUND)
    try:
        grant = mp.revoke_coverage(grant, actor=request.user)
    except mp.MemberPermissionError as exc:
        return Response(exc.as_dict(), status=status.HTTP_409_CONFLICT)
    _audit('MEMBER_COVERAGE_REVOKED', request, owner, target, {
        'coverage_id': str(grant.pk), 'service': grant.service, 'permission': grant.permission,
        'revoked_at': grant.revoked_at.isoformat(),
    })
    return Response(_coverage_data(grant, timezone.now()))
