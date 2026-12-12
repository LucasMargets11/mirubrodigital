from __future__ import annotations

from typing import List, Optional, Sequence

from django.conf import settings
from django.contrib.auth import get_user_model
from rest_framework.request import Request

from apps.business.context import build_business_context
from apps.business.models import Business
from .models import Membership

BUSINESS_COOKIE_NAME = 'bid'
BUSINESS_COOKIE_MAX_AGE = getattr(settings, 'AUTH_COOKIE_REFRESH_MAX_AGE', 7 * 24 * 60 * 60)


def list_user_memberships(user) -> List[Membership]:
  """Memberships that grant access: only `active` ones.

  A `suspended`/`inactive` membership never resolves as the request
  membership, never appears in the session and never authorizes anything in
  its business. The user keeps every other active membership.
  """
  return list(
    Membership.objects.select_related('business', 'business__subscription')
    .filter(user=user, status=Membership.Status.ACTIVE)
    .order_by('created_at')
  )


def inactive_membership_business_ids(user) -> set:
  """Businesses where `user` has a membership that is not active."""
  return set(
    Membership.objects.filter(user=user)
    .exclude(status=Membership.Status.ACTIVE)
    .values_list('business_id', flat=True)
  )


def user_has_only_inactive_memberships(user) -> bool:
  """True when the user has memberships but none of them is active."""
  memberships = Membership.objects.filter(user=user)
  return memberships.exists() and not memberships.filter(status=Membership.Status.ACTIVE).exists()


def _requested_business_blocked(
  request: Request, requested_business_id: Optional[str], memberships: Sequence[Membership] = (),
) -> bool:
  """True when the request must be rejected instead of silently falling back to
  another business of the user:

  * the user's own membership in the requested business is not active; or
  * the requested business is a branch whose HQ membership is not active and
    the user has NO active membership of their own in that branch (the
    suspension blocks the access inherited from the HQ; a direct, active
    branch membership is evaluated by itself).
  """
  if not requested_business_id:
    return False
  blocked = getattr(request, '_inactive_membership_business_ids', None)
  if blocked is None:
    blocked = inactive_membership_business_ids(request.user)
    request._inactive_membership_business_ids = blocked
  if not blocked:
    return False
  try:
    requested = int(str(requested_business_id))
  except (TypeError, ValueError):
    return False
  if requested in blocked:
    return True
  if any(member.business_id == requested for member in memberships):
    return False  # membresía directa activa en la sucursal: vale por sí misma
  parent_id = Business.objects.filter(pk=requested).values_list('parent_id', flat=True).first()
  return parent_id is not None and parent_id in blocked


def select_membership(memberships: Sequence[Membership], requested_business_id: Optional[str]) -> Optional[Membership]:
  if not memberships:
    return None
  selected: Optional[Membership] = None
  if requested_business_id:
    requested_str = str(requested_business_id)
    selected = next((member for member in memberships if str(member.business_id) == requested_str), None)
  if selected is None and len(memberships) == 1:
    selected = memberships[0]
  if selected is None:
    selected = memberships[0]
  return selected


def _membership_cache(request: Request) -> List[Membership]:
  cached = getattr(request, '_memberships_cache', None)
  if cached is not None:
    return cached
  user = getattr(request, 'user', None)
  if not user or not user.is_authenticated:
    return []
  memberships = list_user_memberships(user)
  request._memberships_cache = memberships
  return memberships


def _try_resolve_inherited_membership(memberships: List[Membership], requested_id: str, request: Request) -> Optional[Membership]:
    """
    Attempts to resolve access to a branch for an HQ owner/admin who doesn't have direct membership.
    """
    try:
        # Optimization: verify exists and parent check
        # We need to fetch it to check parent
        target_business = Business.objects.filter(pk=requested_id).select_related('parent').first()
    except (ValueError, TypeError):
        return None
        
    if not target_business or not target_business.parent: 
        return None # Not found or is not a branch
        
    parent_id = target_business.parent.id
    # Check if user has membership in the parent business
    parent_membership = next((m for m in memberships if m.business_id == parent_id), None)
    
    # Only Owner/Admin of HQ can inherit access
    if parent_membership and parent_membership.role in ['owner', 'admin']:
        # Set the target business as the active business
        request.business = target_business
        return parent_membership
        
    return None


def resolve_request_membership(request: Request) -> Optional[Membership]:
  membership = getattr(request, 'membership', None)
  if membership is not None:
    # If already resolved, ensure business is set (might be branch or normal)
    if not getattr(request, 'business', None):
         request.business = membership.business
    return membership

  # Support header for API clients, fallback to cookie
  requested_business_id = request.META.get('HTTP_X_BUSINESS_ID') or request.COOKIES.get(BUSINESS_COOKIE_NAME)

  memberships = _membership_cache(request)
  # Suspended/inactive membership in the requested business: no access there,
  # and no silent fallback to another business (the client asked for this one).
  # Checked before the empty case so the denial carries the right reason.
  user = getattr(request, 'user', None)
  # Solo cuentas de usuario (no EmployeeIdentity de la Caja con PIN).
  is_account_user = isinstance(user, get_user_model()) and user.is_authenticated
  if is_account_user and _requested_business_blocked(request, requested_business_id, memberships):
    request._membership_inactive = True
    return None
  if not memberships:
    if is_account_user and user_has_only_inactive_memberships(user):
      request._membership_inactive = True
    return None

  # 1. Try direct membership match
  membership = select_membership(memberships, requested_business_id)
  
  # 2. If mismatch (fallback occurred) OR no selection, check inheritance for strict requested ID
  if requested_business_id:
      # If the selected membership is NOT the one requested, it means direct lookup failed.
      if membership.business_id != int(requested_business_id) if requested_business_id.isdigit() else str(membership.business_id) != requested_business_id:
          inherited = _try_resolve_inherited_membership(memberships, requested_business_id, request)
          if inherited:
              membership = inherited
              # request.business is set inside _try_resolve_inherited_membership
          else:
              # Fallback to the one select_membership picked
              request.business = membership.business
      else:
           # Exact match
           request.business = membership.business
  else:
      # No request, just fallback
      request.business = membership.business

  if membership:
    request.membership = membership

  return membership




def resolve_business_context(request: Request, membership: Membership):
  context = getattr(request, '_business_context', None)
  if context is not None:
    return context
  context = build_business_context(membership.business)
  request._business_context = context
  request.active_service = context['service']
  return context
