from apps.billing.services.ai_commercial_rules import AICommercialConflict
from rest_framework import viewsets, status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny, IsAdminUser
from rest_framework.decorators import action
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.conf import settings
import hashlib
import hmac as hmac_lib
import logging
import uuid

from apps.accounts.access import resolve_request_membership
from apps.accounts.access import BUSINESS_COOKIE_NAME
from apps.accounts.permissions import HasBusinessMembership, RequiresEmailVerified
from apps.business.models import Business
from apps.accounts.models import Membership

from .models import (
    Module, Bundle, Promotion, Subscription, Plan, SubscriptionIntent,
    PaymentEvent, BillingEvent, SubscriptionV2, PaymentAttempt,
    MpCheckoutSession, WebhookDelivery,
)
from .serializers import (
    ModuleSerializer, BundleSerializer, PromotionSerializer, 
    QuoteRequestSerializer, SubscribeRequestSerializer, SubscriptionSerializer,
    BillingProductSerializer,
)
from .services import PricingService
from .mp_service import MercadoPagoService
from .canonical_pricing import (
    get_products_catalog, get_appointments_catalog, get_inactive_product_verticals,
    is_plan_product_active,
)

logger = logging.getLogger(__name__)
User = get_user_model()


# ── Phase 2B helpers ──────────────────────────────────────────────────────────

def _resolve_subscriptionv2(business, service_type, preapproval_id=None):
    """
    Resolve the active SubscriptionV2 for a business using the most stable key available.
    Lookup order:
      1. provider_sub_id (most stable — direct MP preapproval ID)
      2. (business, service_type) non-canceled fallback
    Returns the SubscriptionV2 or None.
    """
    if preapproval_id:
        v2 = SubscriptionV2.objects.filter(provider_sub_id=preapproval_id).first()
        if v2:
            return v2
    # Secondary fallback: by (business, service_type)
    v2 = (
        SubscriptionV2.objects
        .filter(business=business, service_type=service_type)
        .exclude(status=SubscriptionV2.Status.CANCELED)
        .order_by('-created_at')
        .first()
    )
    if v2 is None:
        logger.warning(
            "[_resolve_subscriptionv2] No SubscriptionV2 found for business=%s service_type=%s preapproval_id=%s",
            business.pk, service_type, preapproval_id,
        )
    return v2


def _update_billing_event(billing_event, *, sub_v2=None, new_status, error_message=''):
    """Non-blocking helper to update a BillingEvent's status and optional V2 link."""
    if billing_event is None:
        return
    try:
        update_fields = ['status', 'updated_at'] if hasattr(BillingEvent, 'updated_at') else ['status']
        billing_event.status = new_status
        if new_status == BillingEvent.ProcessingStatus.PROCESSED:
            billing_event.processed_at = timezone.now()
            update_fields.append('processed_at')
        if sub_v2 is not None and billing_event.subscription_id is None:
            billing_event.subscription = sub_v2
            update_fields.append('subscription')
        if error_message:
            billing_event.error_message = error_message
            update_fields.append('error_message')
        billing_event.save(update_fields=update_fields)
    except Exception as exc:
        logger.warning("[_update_billing_event] Failed to update BillingEvent: %s", exc)


def _create_payment_attempt(subscription_v2, billing_event, payment_data, payment_id):
    """
    Idempotently create a PaymentAttempt for an approved/rejected MP payment.
    Safe to call multiple times for the same external_payment_id.
    Returns the PaymentAttempt or None if V2 is not available.
    """
    if subscription_v2 is None:
        logger.warning(
            "[_create_payment_attempt] Skipping — no SubscriptionV2 found (payment_id=%s)", payment_id,
        )
        return None
    if not payment_id:
        return None

    payment_id_str = str(payment_id)

    # Idempotency: if already recorded, update and return
    existing = PaymentAttempt.objects.filter(external_payment_id=payment_id_str).first()
    if existing:
        return existing

    payment_status = payment_data.get('status', 'pending')
    status_map = {
        'approved':   PaymentAttempt.Status.APPROVED,
        'authorized': PaymentAttempt.Status.APPROVED,
        'rejected':   PaymentAttempt.Status.REJECTED,
        'cancelled':  PaymentAttempt.Status.REJECTED,
        'pending':    PaymentAttempt.Status.PENDING,
        'in_process': PaymentAttempt.Status.PROCESSING,
        'refunded':   PaymentAttempt.Status.REFUNDED,
    }
    pa_status = status_map.get(payment_status, PaymentAttempt.Status.PENDING)
    is_terminal = pa_status in (
        PaymentAttempt.Status.APPROVED, PaymentAttempt.Status.REJECTED, PaymentAttempt.Status.REFUNDED,
    )

    raw_amount = payment_data.get('transaction_amount') or payment_data.get('total_paid_amount') or 0
    currency = (
        payment_data.get('currency_id')
        or (payment_data.get('transaction_details') or {}).get('currency_id')
        or 'ARS'
    )

    metadata = {
        k: payment_data.get(k)
        for k in ('status_detail', 'payment_method_id', 'payment_type_id', 'installments',
                  'transaction_details', 'external_reference')
        if payment_data.get(k) is not None
    }

    try:
        pa = PaymentAttempt.objects.create(
            subscription=subscription_v2,
            billing_event=billing_event,
            provider=PaymentAttempt.Provider.MERCADOPAGO,
            external_payment_id=payment_id_str,
            external_reference=f"PAY-{uuid.uuid4()}",
            amount=raw_amount,
            currency=currency,
            status=pa_status,
            failure_reason=payment_data.get('status_detail', '') if pa_status == PaymentAttempt.Status.REJECTED else '',
            attempt_at=timezone.now(),
            resolved_at=timezone.now() if is_terminal else None,
            metadata=metadata or None,
        )
        logger.info(
            "[_create_payment_attempt] Created PaymentAttempt %s for SubV2=%s payment_id=%s status=%s",
            pa.pk, subscription_v2.pk, payment_id, pa_status,
        )
        return pa
    except Exception as exc:
        logger.warning("[_create_payment_attempt] Failed (non-fatal): %s", exc)
        return None


class BillingViewSet(viewsets.ViewSet):
    # Default permission is strict, we override per action if needed
    permission_classes = [IsAuthenticated, HasBusinessMembership]
    # Billing views must stay accessible so users can regularize their subscription.
    billing_enforcement_bypass = True

    def get_permissions(self):
        if self.action == 'appointments_catalog':
            return [IsAdminUser()]
        if self.action in ['modules', 'bundles', 'promotions', 'quote', 'products']:
            return [AllowAny()]
        if self.action == 'subscribe':
            # subscribe() initiates commercial activation — requires verified email
            # (RequiresEmailVerified is a no-op when EMAIL_VERIFICATION_ENFORCEMENT flag is off)
            return [IsAuthenticated(), HasBusinessMembership(), RequiresEmailVerified()]
        return [IsAuthenticated(), HasBusinessMembership()]

    @action(detail=False, methods=['get'])
    def modules(self, request):
        vertical = request.query_params.get('vertical')
        qs = Module.objects.filter(is_active=True).exclude(
            vertical__in=get_inactive_product_verticals(),
        )
        if vertical:
            qs = qs.filter(vertical__in=[vertical, 'both'])
        serializer = ModuleSerializer(qs, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def bundles(self, request):
        vertical = request.query_params.get('vertical')
        # checkout=true: exclude custom/contact-only plans (no fixed price).
        # Used by the onboarding funnel; public pricing pages omit this param.
        checkout = request.query_params.get('checkout', '').lower() == 'true'
        qs = Bundle.objects.filter(is_active=True).exclude(
            vertical__in=get_inactive_product_verticals(),
        ).order_by('sort_order', 'id')
        if vertical:
            qs = qs.filter(vertical=vertical)
        if checkout:
            qs = qs.filter(fixed_price_monthly__isnull=False)
        serializer = BundleSerializer(qs, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def appointments_catalog(self, request):
        """Internal S2 inspection only; does not publish or activate offers."""
        return Response(get_appointments_catalog())

    @action(detail=False, methods=['get'])
    def products(self, request):
        """
        Return commercializable products from the canonical source.
        A product is returned only if:
          1) it is active in generated/pricing.json metadata, and
          2) it has at least one active bundle in DB for its vertical.
        """
        active_verticals = set(
            Bundle.objects.filter(is_active=True).values_list('vertical', flat=True)
        )
        canonical_products = get_products_catalog()
        commercializable = [
            p for p in canonical_products
            if p.get('vertical') in active_verticals
        ]
        serializer = BillingProductSerializer(commercializable, many=True)
        return Response(serializer.data)
        
    @action(detail=False, methods=['get'])
    def promotions(self, request):
        # vertical = request.query_params.get('vertical')
        qs = Promotion.objects.filter(is_active=True)
        serializer = PromotionSerializer(qs, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['post'])
    def quote(self, request):
        serializer = QuoteRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        
        try:
            quote = PricingService.calculate_quote(
                vertical=data['vertical'],
                billing_period=data['billing_period'],
                plan_type=data['plan_type'],
                selected_module_codes=data.get('selected_module_codes'),
                bundle_code=data.get('bundle_code')
            )
            return Response(quote)
        except ValueError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['post'])
    def subscribe(self, request):
        membership = resolve_request_membership(request)
        if membership.role not in ['owner', 'manager']:
            return Response({'detail': 'Only owners/managers can subscribe.'}, status=403)
            
        business = membership.business
        
        serializer = SubscribeRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        
        vertical_map = {'gestion': 'commercial', 'restaurante': 'restaurant', 'menu_qr': 'menu_qr'}
        # Prefer canonical service_type (set via onboarding) over legacy default_service.
        resolved_service = business.service_type or business.default_service or 'gestion'
        vertical = vertical_map.get(resolved_service, 'commercial')
        
        try:
            quote = PricingService.calculate_quote(
                vertical=vertical,
                billing_period=data['billing_period'],
                plan_type=data['plan_type'],
                selected_module_codes=data.get('selected_module_codes'),
                bundle_code=data.get('bundle_code')
            )
        except ValueError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
            
        # 2. Save Subscription
        sub, created = Subscription.objects.update_or_create(
            business=business,
            defaults={
                'plan_type': data['plan_type'],
                'billing_period': data['billing_period'],
                'currency': quote['currency'],
                'price_snapshot': quote,
                'status': 'active' 
            }
        )
        
        if data['plan_type'] == 'bundle':
            bundle = Bundle.objects.get(code=data['bundle_code'])
            sub.bundle = bundle
            sub.selected_modules.clear()
        else:
            sub.bundle = None
            codes = [m['code'] for m in quote['modules']]
            modules = Module.objects.filter(code__in=codes)
            sub.selected_modules.set(modules)
            
        sub.save()

        # ── Phase 3: ensure SubscriptionV2 is created/linked ─────────────────────
        # Close the residual birth-path gap: every subscribe call must leave a
        # traceable SubscriptionV2 record so the runtime resolver and webhooks can
        # operate without falling back to legacy heuristics.
        # Idempotent: existing non-canceled V2 is reused (no duplication).
        try:
            service_type = business.default_service or 'gestion'
            v2_plan_code = data.get('bundle_code') or data.get('plan_type') or 'start'
            v2_qs = (
                SubscriptionV2.objects
                .filter(business=business, service_type=service_type)
                .exclude(status=SubscriptionV2.Status.CANCELED)
                .order_by('-created_at')
            )
            v2 = v2_qs.first()
            if v2 is None:
                price_snap = sub.price_snapshot if hasattr(sub, 'price_snapshot') else {}
                # BIRTH PATH: SubscriptionV2 MUST start as CHECKOUT_PENDING, never
                # ACTIVE.  The runtime resolver excludes CHECKOUT_PENDING intentionally;
                # activation happens only via subscription_activator after a real payment.
                v2 = SubscriptionV2.objects.create(
                    business=business,
                    service_type=service_type,
                    plan_code=v2_plan_code,
                    provider=SubscriptionV2.Provider.MERCADOPAGO,
                    external_reference=f"SUB-{uuid.uuid4()}",
                    status=SubscriptionV2.Status.CHECKOUT_PENDING,
                    price_snapshot=price_snap if isinstance(price_snap, dict) else {},
                )
                logger.info(
                    "[BillingViewSet.subscribe] Created SubscriptionV2 %s for "
                    "business=%s service=%s plan=%s sub_created=%s",
                    v2.pk, business.pk, service_type, v2_plan_code, created,
                )
            else:
                logger.info(
                    "[BillingViewSet.subscribe] SubscriptionV2 already exists: %s "
                    "for business=%s service=%s status=%s (no duplicate created)",
                    v2.pk, business.pk, service_type, v2.status,
                )
        except Exception as _exc:
            logger.warning(
                "[BillingViewSet.subscribe] SubscriptionV2 ensure failed (non-fatal): %s",
                _exc,
            )

        return Response(SubscriptionSerializer(sub).data)

    @action(detail=False, methods=['get'])
    def subscription(self, request):
        # request.business is set by HasBusinessMembership which runs first
        business = getattr(request, 'business', None)
        if not business:
            return Response({})
        try:
            sub = Subscription.objects.get(business=business)
            return Response(SubscriptionSerializer(sub).data)
        except Subscription.DoesNotExist:
             return Response({})

class StartSubscriptionView(APIView):
    """
    POST /billing/start-subscription

    Idempotent signup + subscription checkout.

    Idempotency contract
    --------------------
    If the same user+plan already has an open MpCheckoutSession (not expired),
    the same init_point is returned and NO new MP plan is created.
    This handles double-click, browser refresh, and frontend retries safely.

    Signup path (new users)
    -----------------------
    Creates user + business + SubscriptionIntent (no legacy Subscription),
    then delegates to checkout_session_service for the MP plan creation.

    Returning user path
    -------------------
    If the email is already registered, the password must authenticate that
    account (401 with a generic message otherwise, including accounts without
    a usable password such as Google-only). Then the user's open checkout
    session for the same business + plan is reused, or a new one is created.
    No new user/business created.

    Status codes: 201 when a checkout session is created, 200 when an open
    session is reused (same checkout_session_id and init_point).

    Response
    --------
    {
        "checkout_session_id": "<uuid>",
        "init_point": "<url>",
        "status": "checkout_created",
        "reused": false
    }

    The frontend MUST poll GET /billing/checkout-sessions/<checkout_session_id>
    to determine if the subscription was activated.  The back_url redirect from
    MP is NOT sufficient confirmation.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        from .checkout_session_service import start_checkout

        email         = (request.data.get('email') or '').strip()
        password      = request.data.get('password')
        business_name = (request.data.get('business_name') or '').strip()
        plan_code     = (request.data.get('plan_code') or '').strip()
        raw_service   = (request.data.get('service') or '').strip()

        if not all([email, password, business_name, plan_code]):
            return Response({'error': 'Missing required fields'}, status=400)

        if not is_plan_product_active(plan_code):
            return Response({'error': 'Product is not available for purchase'}, status=400)

        frontend_url = getattr(settings, 'FRONTEND_URL', 'http://localhost:3000')

        # ── Case 1: returning user with an existing open session ──────────────
        existing_user = User.objects.filter(email=email).first()
        if existing_user:
            # The caller must prove ownership of the account before any checkout
            # is created or reused for it. Accounts without a usable password
            # (e.g. Google-only) never authenticate here. Same generic 401 for
            # every failure, returned before any read of plan data or any write.
            from django.contrib.auth import authenticate
            authenticated = authenticate(request=request, username=email, password=password)
            if authenticated is None or authenticated.pk != existing_user.pk:
                logger.info(
                    "[StartSubscriptionView] Returning user path rejected: invalid credentials user=%s",
                    existing_user.pk,
                )
                return Response({'error': 'Credenciales inválidas.'}, status=401)

            try:
                plan = Plan.objects.get(code=plan_code, plan_status='active')
            except Plan.DoesNotExist:
                return Response({'error': 'Invalid plan code'}, status=400)

            # Try to find or create a checkout session for this user+plan.
            try:
                result = start_checkout(
                    user=existing_user,
                    tenant=_get_returning_user_tenant(existing_user),
                    plan_code=plan_code,
                    frontend_url=frontend_url,
                )
                logger.info(
                    "[StartSubscriptionView] Returning user path user=%s plan=%s reused=%s session=%s",
                    existing_user.pk, plan_code, result.get('reused'), result.get('checkout_session_id'),
                )
                # 200 when the open session for this (user, business, plan) was
                # reused; 201 when a new checkout session was created.
                return Response(result, status=200 if result.get('reused') else 201)
            except ValueError as e:
                return Response({'error': str(e)}, status=400)
            except Exception as e:
                logger.exception("[StartSubscriptionView] start_checkout failed for existing user: %s", e)
                return Response({'error': str(e)}, status=500)

        # ── Case 2: new user signup ────────────────────────────────────────────
        try:
            plan = Plan.objects.get(code=plan_code, plan_status='active')
        except Plan.DoesNotExist:
            return Response({'error': 'Invalid plan code'}, status=400)

        allowed_services = {choice[0] for choice in Business.SERVICE_CHOICES}
        service = raw_service or None
        if service is None:
            plan_service = (plan.features_json or {}).get('service') if isinstance(plan.features_json, dict) else None
            if plan_service in allowed_services:
                service = plan_service
        if service is None:
            service = 'gestion'
        if service not in allowed_services:
            return Response({'error': 'Invalid service'}, status=400)
        if service == 'reception':
            # PROD-02B: Recepcionista IA has no public sale; a Business is never
            # born as `reception` from the public signup.
            return Response({'error': 'Product is not available for purchase'}, status=400)

        try:
            with transaction.atomic():
                user = User.objects.create_user(
                    email=email, password=password, username=email,
                )
                business = Business.objects.create(
                    name=business_name,
                    # BIRTH PATH: use canonical 'onboarding' status, not 'active' or
                    # deprecated 'pending_activation'.  Business becomes 'active' only
                    # after subscription_activator confirms a real payment.
                    status='onboarding',
                    default_service=service,
                )
                # BIRTH PATH: NO legacy Subscription is created here.
                # A Subscription with status='active' before checkout completes is a
                # phantom subscription that grants free access without real billing.
                # The canonical path: MpCheckoutSession → SubscriptionV2 → activation.
                #
                # TODO (legacy-compat): If downstream systems require a legacy
                # Subscription row before activation, create it with status='canceled'
                # here and promote it in subscription_activator.  For now, omit it
                # entirely — the runtime resolver handles the source='none' case.
                #
                # Legacy SubscriptionIntent kept for backward compatibility with
                # any external system that polls intent status.
                intent = SubscriptionIntent.objects.create(
                    tenant=business,
                    user=user,
                    plan_code=plan_code,
                    status='created',
                )

            # ── Create idempotent checkout session (outside the inner txn for clarity)
            result = start_checkout(
                user=user,
                tenant=business,
                plan_code=plan_code,
                frontend_url=frontend_url,
            )

            # Back-fill the legacy intent with the init_point for API compat.
            try:
                intent.mp_init_point = result.get('init_point')
                intent.save(update_fields=['mp_init_point'])
            except Exception:
                pass  # Non-fatal; legacy field only.

            logger.info(
                "[StartSubscriptionView] New user signup user=%s business=%s plan=%s session=%s",
                user.pk, business.pk, plan_code, result.get('checkout_session_id'),
            )
            return Response(result, status=200 if result.get('reused') else 201)

        except Exception as e:
            logger.exception("[StartSubscriptionView] Signup failed: %s", e)
            return Response({'error': str(e)}, status=500)


def _get_returning_user_tenant(user):
    """
    Business a returning user's checkout belongs to.

    Users created by this signup path have no Membership until activation
    (subscription_activator creates it), so fall back to the business created
    by their own most recent SubscriptionIntent. Without this, a retry resolved
    tenant=None and could not find the open session of the original signup,
    creating a second session and a second MP plan.
    """
    tenant = _get_first_tenant(user)
    if tenant is None:
        intent = (
            SubscriptionIntent.objects
            .filter(user=user)
            .select_related('tenant')
            .order_by('-pk')
            .first()
        )
        tenant = intent.tenant if intent else None
    return tenant


def _get_first_tenant(user):
    """Return the first business the user belongs to, or None."""
    from apps.accounts.models import Membership
    membership = (
        Membership.objects.filter(user=user, status=Membership.Status.ACTIVE)
        .select_related('business').first()
    )
    return membership.business if membership else None


class CheckoutSessionStatusView(APIView):
    """
    GET /billing/checkout-sessions/<session_id>

    Frontend polling endpoint.  Returns the current state of a checkout session
    so the return page can show the right message WITHOUT trusting the MP redirect.

    Response shape::

        {
            "checkout_session_id": "...",
            "status": "created|checkout_created|awaiting_webhook|linked|activated|failed|expired",
            "catalog_plan": {"code": "...", "name": "...", "amount": ...},
            "subscription": {
                "provider_subscription_id": "...",
                "provider_status": "...",
                "is_active": true/false
            } | null,
            "last_payment": {
                "provider_authorized_payment_id": "...",
                "provider_status": "...",
                "amount": ...
            } | null
        }

    Access: only the user who owns the session. Anonymous → 401; any other
    user (same business, staff included) or unknown UUID → 404, so the
    endpoint never reveals whether a session exists.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, session_id):
        from .models import BillingInvoiceEvent, MpCheckoutSession

        try:
            session = (
                MpCheckoutSession.objects
                .select_related('plan', 'tenant')
                .prefetch_related('subscriptions')
                .get(id=session_id, user=request.user)
            )
        except MpCheckoutSession.DoesNotExist:
            return Response({'error': 'Not found'}, status=404)

        # Subscription (latest non-canceled).
        sub = session.subscriptions.exclude(
            status=SubscriptionV2.Status.CANCELED
        ).order_by('-created_at').first()

        sub_data = None
        if sub:
            sub_data = {
                'provider_subscription_id': sub.provider_sub_id or '',
                'provider_status': sub.status,
                'is_active': sub.is_active,
                'service_type': sub.service_type or '',
                'plan_code': sub.plan_code or '',
            }

        # Last authorized payment.
        last_payment = None
        if sub:
            invoice = (
                BillingInvoiceEvent.objects
                .filter(subscription=sub)
                .order_by('-paid_at', '-created_at')
                .first()
            )
            if invoice:
                last_payment = {
                    'provider_authorized_payment_id': invoice.provider_authorized_payment_id,
                    'provider_status': invoice.provider_status,
                    'amount': str(invoice.amount),
                }

        return Response({
            'checkout_session_id': str(session.id),
            'status': session.status,
            'catalog_plan': {
                'code': session.plan.code,
                'name': session.plan.name,
                'amount': str(session.plan.price),
            },
            'subscription': sub_data,
            'last_payment': last_payment,
        })


class CheckoutSessionReconcileView(APIView):
    """
    POST /billing/checkout-sessions/<session_id>/reconcile/

    Proactively queries MercadoPago to reconcile a checkout session that has
    not yet been activated.  Called by the frontend when the user returns from
    MercadoPago via the back_url, so that activation does not depend solely on
    the asynchronous webhook delivery.

    This endpoint is safe and idempotent:
      - If the session is already activated, it returns immediately.
      - If no preapproval exists in MP yet, it records that and returns.
      - On success, it activates the subscription and marks the session active.

    Response (200 always; check 'status' field):
    {
        "session_id": "<uuid>",
        "status": "activated" | "awaiting_webhook" | "linked" | ...,
        "action_taken": [...],
        "error": null | "...",
    }

    Security:
      - Requires authentication (IsAuthenticated).
      - Session must belong to the authenticated user's business (ownership check).
        An unauthenticated or unauthorized caller receives 403 — never 404, to
        avoid session-ID enumeration.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, session_id):
        from .reconciliation import reconcile_session

        # ── Ownership check ───────────────────────────────────────────────────
        # Verify the session belongs to a business the authenticated user is
        # a member of.  Return 403 (not 404) on any mismatch to prevent
        # session-ID enumeration by unauthenticated / malicious callers.
        try:
            session_obj = MpCheckoutSession.objects.select_related('tenant').get(
                id=session_id
            )
        except MpCheckoutSession.DoesNotExist:
            # Return 403 rather than 404 to avoid leaking session existence.
            return Response(
                {'detail': 'Forbidden.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Allow access if the session was created by this user directly, OR if
        # the user is a member of the session's tenant business.
        tenant = session_obj.tenant
        user = request.user
        # Una membresía suspendida o inactiva en el negocio de la compra no
        # puede conciliar (ni como creadora de la sesión): se rechaza antes de
        # consultar o modificar nada con el proveedor.
        if tenant is not None and (
            Membership.objects.filter(user=user, business=tenant)
            .exclude(status=Membership.Status.ACTIVE).exists()
        ):
            return Response(
                {'detail': 'Forbidden.', 'code': 'membership_inactive'},
                status=status.HTTP_403_FORBIDDEN,
            )
        is_owner = (session_obj.user_id == user.pk)
        is_member = (
            tenant is not None and
            Membership.objects.filter(user=user, business=tenant, status=Membership.Status.ACTIVE).exists()
        )
        if not (is_owner or is_member):
            return Response(
                {'detail': 'Forbidden.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            result = reconcile_session(str(session_id))
        except Exception as exc:
            logger.exception(
                "[CheckoutSessionReconcileView] Unexpected error session=%s: %s",
                session_id, exc,
            )
            return Response({
                'session_id': str(session_id),
                'status': 'error',
                'action_taken': [],
                'error': 'Reconciliation failed — will retry via webhook.',
            }, status=200)  # Always 200 so the frontend doesn't treat it as fatal.

        return Response(result, status=200)


class IntentStatusView(APIView):
    permission_classes = [AllowAny]
    
    def get(self, request):
        intent_id = request.query_params.get('intent_id')
        if not intent_id:
            return Response({'error': 'intent_id required'}, status=400)
            
        try:
            intent = SubscriptionIntent.objects.get(pk=intent_id)
            is_active = (intent.tenant.status == 'active')
                
            return Response({
                'status': intent.status,
                'active': is_active,
                'tenant_id': intent.tenant.id if is_active else None
            })
        except SubscriptionIntent.DoesNotExist:
             return Response({'error': 'Not found'}, status=404)

def _appointments_quote_request(data):
    return {
        'plan_code': data.get('plan_code'),
        'billing_cycle': data.get('billing_cycle'),
        'usage_tier': data.get('usage_tier'),
        'automations': data.get('automations'),
        'automations_quantity': data.get('automations_quantity'),
        'extra_professionals': data.get('extra_professionals', 0),
    }


def _appointments_public_quote_request(data):
    from django.core.exceptions import ValidationError

    allowed_fields = {
        'plan_code',
        'billing_cycle',
        'usage_tier',
        'automations',
        'extra_professionals',
    }
    if not isinstance(data, dict):
        raise ValidationError({'detail': 'Expected a JSON object.'})

    unexpected_fields = set(data) - allowed_fields
    if unexpected_fields:
        raise ValidationError({
            field: 'This field is not accepted.'
            for field in sorted(unexpected_fields)
        })

    missing_fields = {'plan_code', 'billing_cycle'} - set(data)
    if missing_fields:
        raise ValidationError({
            field: 'This field is required.'
            for field in sorted(missing_fields)
        })

    for field in ('plan_code', 'billing_cycle'):
        if not isinstance(data[field], str):
            raise ValidationError({field: 'Must be a string.'})
    if 'usage_tier' in data and data['usage_tier'] is not None and not isinstance(data['usage_tier'], str):
        raise ValidationError({'usage_tier': 'Must be a string.'})

    return {
        field: data[field]
        for field in allowed_fields
        if field in data
    } | {'extra_professionals': data.get('extra_professionals', 0)}


def _appointments_owner_business(request):
    memberships = list(
        Membership.objects.select_related('business').filter(
            user=request.user,
            status=Membership.Status.ACTIVE,
        )
    )
    if not memberships:
        return None, Response({
            'code': 'business_membership_required',
            'detail': 'An active business membership is required.',
        }, status=status.HTTP_403_FORBIDDEN)

    business_context = (
        request.META.get('HTTP_X_BUSINESS_ID')
        or request.COOKIES.get(BUSINESS_COOKIE_NAME)
    )
    if business_context:
        membership = next(
            (item for item in memberships if str(item.business_id) == str(business_context)),
            None,
        )
        if membership is None:
            return None, Response({
                'code': 'business_membership_required',
                'detail': 'No active membership exists for the selected business.',
            }, status=status.HTTP_403_FORBIDDEN)
    elif len(memberships) == 1:
        membership = memberships[0]
    else:
        return None, Response({
            'code': 'business_context_ambiguous',
            'detail': 'Select an active business context before requesting a Turnos quote.',
        }, status=status.HTTP_403_FORBIDDEN)

    if membership.role != 'owner':
        return None, Response({
            'code': 'owner_required',
            'detail': 'Only a business owner can access Turnos billing.',
        }, status=status.HTTP_403_FORBIDDEN)
    return membership.business, None


class AppointmentsQuoteView(APIView):
    """Staff-only Turnos quote endpoint while the product remains unpublished."""
    permission_classes = [IsAdminUser]

    def post(self, request):
        from django.core.exceptions import ValidationError
        from .services.appointments_checkout import ManualContractRequired, quote_appointments

        try:
            quote = quote_appointments(**_appointments_quote_request(request.data))
        except ManualContractRequired:
            return Response({
                'status': 'contact_sales',
                'code': 'manual_contract_required',
            }, status=status.HTTP_409_CONFLICT)
        except ValidationError as exc:
            detail = exc.message_dict if hasattr(exc, 'message_dict') else exc.messages
            return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)
        return Response(quote)


class PublicAppointmentsQuoteView(APIView):
    """Owner-scoped Turnos quote using canonical server-side pricing."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from django.core.exceptions import ValidationError
        from .services.appointments_checkout import ManualContractRequired, quote_appointments

        business, error = _appointments_owner_business(request)
        if error:
            return error

        try:
            quote_request = _appointments_public_quote_request(request.data)
            quote = quote_appointments(**quote_request)
        except ManualContractRequired:
            return Response({
                'status': 'contact_sales',
                'code': 'manual_contract_required',
            }, status=status.HTTP_409_CONFLICT)
        except ValidationError as exc:
            detail = exc.message_dict if hasattr(exc, 'message_dict') else exc.messages
            return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)
        return Response(quote)


class PublicAppointmentsCheckoutView(APIView):
    """Owner-scoped Turnos checkout; unavailable until the product is active."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from django.core.exceptions import ValidationError
        from .services.appointments_checkout import (
            ManualContractRequired,
            create_appointments_checkout,
            quote_appointments,
        )

        business, error = _appointments_owner_business(request)
        if error:
            return error

        try:
            quote_request = _appointments_public_quote_request(request.data)
            quote_appointments(**quote_request)
        except ManualContractRequired:
            return Response({
                'status': 'contact_sales',
                'code': 'manual_contract_required',
            }, status=status.HTTP_409_CONFLICT)
        except ValidationError as exc:
            detail = exc.message_dict if hasattr(exc, 'message_dict') else exc.messages
            return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)

        plan_code = quote_request['plan_code']
        if not is_plan_product_active(plan_code):
            return Response({
                'status': 'unavailable',
                'code': 'product_not_active',
                'detail': 'La contratación online de Turnos todavía no está disponible.',
            }, status=status.HTTP_409_CONFLICT)

        try:
            result = create_appointments_checkout(
                user=request.user,
                business=business,
                **quote_request,
            )
        except ManualContractRequired:
            return Response({
                'status': 'contact_sales',
                'code': 'manual_contract_required',
            }, status=status.HTTP_409_CONFLICT)
        except ValidationError as exc:
            detail = exc.message_dict if hasattr(exc, 'message_dict') else exc.messages
            return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)
        except AICommercialConflict as exc:
            # PROD-02F5.1: Recepcionista ⟂ Turnos IA (or a running AI usage period).
            return Response({'code': exc.code, 'detail': str(exc)}, status=status.HTTP_409_CONFLICT)
        except ValueError as exc:
            return Response({
                'code': 'checkout_unavailable',
                'detail': str(exc),
            }, status=status.HTTP_409_CONFLICT)
        return Response(result, status=status.HTTP_200_OK if result['reused'] else status.HTTP_201_CREATED)


class PublicAppointmentsCheckoutStatusView(APIView):
    """Return only the authenticated owner's public Turnos checkout state."""
    permission_classes = [IsAuthenticated]

    def get(self, request, checkout_id):
        from .models import AppointmentsCheckout, SubscriptionV2
        from .canonical_pricing import is_plan_product_active
        from .services.appointments_checkout import expire_stale_appointments_checkouts

        business, error = _appointments_owner_business(request)
        if error:
            return error

        expire_stale_appointments_checkouts(business=business)
        checkout = AppointmentsCheckout.objects.filter(
            business=business,
        ).select_related('subscription_v2').filter(pk=checkout_id).first()
        if checkout is None:
            return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)

        has_active_subscription = SubscriptionV2.objects.filter(
            business=business,
            service_type=SubscriptionV2.ServiceType.APPOINTMENTS,
            is_active=True,
        ).exists()
        return Response({
            'checkout_id': str(checkout.pk),
            'status': checkout.status,
            'plan_code': checkout.plan_code,
            'usage_tier': checkout.usage_tier,
            'billing_cycle': checkout.billing_cycle,
            'subscription_status': (
                checkout.subscription_v2.status if checkout.subscription_v2_id else None
            ),
            'can_retry': (
                checkout.status in (
                    AppointmentsCheckout.Status.FAILED,
                    AppointmentsCheckout.Status.EXPIRED,
                )
                and is_plan_product_active(checkout.plan_code)
                and not has_active_subscription
                and checkout.failure_code != 'multiple_authorized_payments'
            ),
            'failure_code': checkout.failure_code or None,
        })


class AppointmentsCheckoutView(APIView):
    """Staff-only internal provisioning of a paid canonical Turnos checkout."""
    permission_classes = [IsAdminUser]

    def post(self, request):
        from django.core.exceptions import ValidationError
        from .services.appointments_checkout import (
            ManualContractRequired,
            create_appointments_checkout,
        )

        business_id = request.data.get('business_id')
        if not business_id:
            return Response({'detail': 'business_id is required.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            business = Business.objects.get(pk=business_id)
        except (Business.DoesNotExist, ValueError, TypeError):
            return Response({'detail': 'Business not found.'}, status=status.HTTP_404_NOT_FOUND)

        try:
            result = create_appointments_checkout(
                user=request.user,
                business=business,
                internal_provisioning=True,
                **_appointments_quote_request(request.data),
            )
        except ManualContractRequired:
            return Response({
                'status': 'contact_sales',
                'code': 'manual_contract_required',
            }, status=status.HTTP_409_CONFLICT)
        except ValidationError as exc:
            detail = exc.message_dict if hasattr(exc, 'message_dict') else exc.messages
            return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)
        except AICommercialConflict as exc:
            # PROD-02F5.1: Recepcionista ⟂ Turnos IA (or a running AI usage period).
            return Response({'code': exc.code, 'detail': str(exc)}, status=status.HTTP_409_CONFLICT)
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response(result, status=status.HTTP_200_OK if result['reused'] else status.HTTP_201_CREATED)


class MercadoPagoWebhookView(APIView):
    """
    POST /billing/mercadopago/webhook

    Every inbound call is persisted as a WebhookDelivery BEFORE any business
    logic runs. Duplicate detection uses x-request-id + payload hash.
    Signature is verified via HMAC-SHA256 (MP_WEBHOOK_SECRET env var).

    Slice 5B.4 — all topics (subscription_preapproval,
    subscription_authorized_payment AND payment) go through the same
    delivery lifecycle (apps.billing.webhook_lifecycle): one inline attempt
    here, then automatic retries with backoff (Celery Beat
    `billing.retry_failed_webhooks`) up to DEAD_LETTER.

    HTTP semantics towards Mercado Pago:
      - delivery could NOT be persisted          → 503 (MP retries)
      - invalid signature                         → 400 (unchanged)
      - duplicate                                 → 200
      - persisted (whatever the inline attempt's
        outcome, including a transient failure)   → 200 — MiRubro owns the retry.

    Activation rule (STRICT):
      Tenants are NEVER activated from:
        - the MP redirect / back_url
        - the subscription_preapproval webhook alone
      Activation happens ONLY when subscription_authorized_payment is received
      AND the server-to-server fetch from MP confirms status='authorized'.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        from .webhook_processor import receive_webhook, dispatch_webhook
        from .webhook_lifecycle import sanitize_error
        from .models import WebhookDelivery

        # ── Step 1: Persist delivery and verify signature ─────────────────────
        # Must run before any other `request.data` access on this request: DRF
        # parses `.data` by reading the raw stream directly (without caching
        # `.body`) the first time it's touched, so a later `.body` access
        # (inside receive_webhook) raises RawPostDataException.
        try:
            delivery, sig_valid = receive_webhook(request)
        except Exception as exc:
            # Nothing durable exists for this notification: never ack it.
            logger.error(
                "[MPWebhook] delivery could not be persisted — responding 503 so MP retries: %s",
                sanitize_error(f'{type(exc).__name__}: {exc}'),
            )
            return Response({'detail': 'Temporarily unavailable'}, status=503)

        # Respond 200 immediately for duplicates (idempotent).
        if delivery.processing_status == WebhookDelivery.ProcessingStatus.DUPLICATED:
            return Response(status=200)

        if not sig_valid:
            return Response({'detail': 'Invalid signature'}, status=400)

        logger.info(
            "[MPWebhook] delivery=%s topic=%s resource_id=%s flow=%s x_request_id=%s",
            delivery.id, delivery.topic, delivery.resource_id, delivery.flow or '-',
            delivery.x_request_id,
        )

        # ── Step 2: one inline processing attempt ─────────────────────────────
        # Never raises; a transient failure leaves the delivery FAILED with a
        # next_retry_at, so acknowledging with 200 is correct.
        dispatch_webhook(delivery)
        return Response(status=200)

    # ── Backward-compatible wrappers (logic lives in payment_webhook.py) ──────

    def process_payment_event(self, payment_id, billing_event=None, query_params=None):
        """Direct (non-lifecycle) entry kept for existing callers/tests."""
        from .payment_webhook import process_payment_event
        from .webhook_lifecycle import WebhookTransientError, sanitize_error

        query_params = query_params or {}
        try:
            return process_payment_event(
                payment_id, flow=query_params.get('flow'), ref=query_params.get('ref'),
                billing_event=billing_event,
            )
        except WebhookTransientError as exc:
            logger.warning(
                "[MPWebhook] payment_id=%s transient failure (%s): %s",
                payment_id, exc.category, sanitize_error(exc),
            )
            return None

    def process_tip_payment(self, external_reference: str, payment_status: str, payment_id):
        from .payment_webhook import process_tip_payment
        process_tip_payment(external_reference, payment_status, payment_id)


# ---------------------------------------------------------------------------
# DEV: Mercado Pago diagnostics ping (never expose tokens in response)
# ---------------------------------------------------------------------------

_MP_PLACEHOLDER_PATTERNS = ('xxxx', 'placeholder', 'your_token', 'changeme', 'APP_USR-0000', 'TEST-0000')



def _is_placeholder(value: str | None) -> bool:
    """Return True if the value looks like a template placeholder, not a real credential."""
    if not value:
        return False
    lower = value.lower()
    return any(p in lower for p in _MP_PLACEHOLDER_PATTERNS)


class DevMercadoPagoPingView(APIView):
    """
    GET /api/v1/billing/dev/mercadopago/ping
    GET /api/v1/billing/dev/mp/status   (alias)
    Quick health-check for MP credentials. Returns diagnostic info without
    exposing the access token. Only available when DJANGO_DEBUG=True.
    """
    permission_classes = [AllowAny]

    def get(self, request):
        if not getattr(settings, 'DEBUG', False):
            return Response({'detail': 'Not available in production.'}, status=403)

        access_token = getattr(settings, 'MP_ACCESS_TOKEN', None)
        webhook_secret = getattr(settings, 'MP_WEBHOOK_SECRET', None)
        # BASE_PUBLIC_URL = API server public URL (for notification_url / webhooks)
        # PUBLIC_MENU_BASE_URL / FRONTEND_URL = frontend public URL (for back_urls)
        api_public_url = getattr(settings, 'BASE_PUBLIC_URL', None)
        frontend_public_url = (
            getattr(settings, 'PUBLIC_MENU_BASE_URL', None)
            or getattr(settings, 'FRONTEND_URL', None)
        )
        # Use api_public_url for the rest of this view's display
        base_public_url = api_public_url or frontend_public_url

        warnings: list[str] = []

        token_is_placeholder = _is_placeholder(access_token)
        if token_is_placeholder:
            warnings.append('MP_ACCESS_TOKEN looks like a placeholder. Paste a real TEST token from mercadopago.com → Credenciales de prueba.')
        if not access_token:
            warnings.append('MP_ACCESS_TOKEN is not set. The tip create-preference endpoint will return 503.')

        api_url_is_placeholder = _is_placeholder(api_public_url)
        if api_url_is_placeholder:
            warnings.append(
                'BASE_PUBLIC_URL looks like a placeholder. '
                'Run `ngrok http 8000`, copy the HTTPS URL, set BASE_PUBLIC_URL=https://xxxx.ngrok-free.app in services/api/.env, '
                'and restart the API container.'
            )
        if not api_public_url or api_url_is_placeholder:
            warnings.append('MP webhook notifications and back_urls will NOT work correctly without a valid BASE_PUBLIC_URL.')

        if not webhook_secret:
            warnings.append('MP_WEBHOOK_SECRET is not set. Webhook signature verification is disabled (DEV bypass active).')
        elif _is_placeholder(webhook_secret):
            warnings.append('MP_WEBHOOK_SECRET looks like a placeholder. Set the same value you configure in the MP Webhooks panel.')

        result: dict = {
            'mp_access_token_set': bool(access_token) and not token_is_placeholder,
            'mp_access_token_placeholder': token_is_placeholder,
            'mp_access_token_prefix': (access_token[:15] + '…') if access_token else None,
            'mp_webhook_secret_set': bool(webhook_secret) and not _is_placeholder(webhook_secret),
            # API public URL — used for notification_url (must reach Django port 8000 via ngrok)
            'api_public_url': api_public_url if not api_url_is_placeholder else f'PLACEHOLDER: {api_public_url}',
            'api_public_url_valid': bool(api_public_url) and not api_url_is_placeholder,
            'webhook_url': f"{api_public_url.rstrip('/')}/api/v1/billing/mercadopago/webhook" if (api_public_url and not api_url_is_placeholder) else '(not set — set BASE_PUBLIC_URL to your ngrok URL)',
            # Frontend public URL — used for back_urls (user browser redirect after payment)
            'frontend_public_url': frontend_public_url,
            'mp_client_id_set': bool(getattr(settings, 'MP_CLIENT_ID', None)),
        }

        # Try a live MP API call — use payment search (very cheap, verifies auth)
        mp_reachable = False
        mp_error = None
        if access_token and not token_is_placeholder:
            try:
                from .mp_service import MercadoPagoService
                sdk = MercadoPagoService().sdk
                # GET /v1/payments/search with limit=1 — works with any valid token
                resp = sdk.payment().search({"limit": 1, "offset": 0})
                mp_reachable = resp.get('status') == 200
                if not mp_reachable:
                    mp_error = (
                        f"MP API returned {resp.get('status')}: "
                        f"{resp.get('response', {}).get('message', str(resp.get('response', '')))}"
                    )
            except Exception as exc:
                mp_error = str(exc)
        elif token_is_placeholder:
            mp_error = 'Skipped live ping — token is a placeholder.'

        result['mp_api_reachable'] = mp_reachable
        if mp_error:
            result['mp_error'] = mp_error
        if warnings:
            result['warnings'] = warnings

        return Response(result)


class ValidatePromoCodeView(APIView):
    """
    POST /api/v1/billing/promo-codes/validate/

    Validates a promotional code for a given plan + billing period + business.
    Returns discount details on success, or an error code on failure.

    This endpoint is informational — it does NOT create a PromoCodeRedemption.
    Redemption creation happens inside start_checkout() when the user confirms.

    Request body
    ------------
    {
        "code": "PROMO10",
        "plan_code": "start",
        "billing_period": "monthly"   // optional, defaults to 'monthly'
    }

    Success response (HTTP 200)
    ---------------------------
    {
        "valid": true,
        "code": "PROMO10",
        "discount_type": "percent",
        "discount_value": "10.00",
        "duration_cycles": 1,
        "original_amount": "29900.00",
        "discounted_amount": "26910.00",
        "summary": "10% de descuento durante 1 mes. Luego pagás $29.900/mes."
    }

    Failure response (HTTP 200 — never 4xx for validation errors)
    -------------------------------------------------------------
    {
        "valid": false,
        "error_code": "CODE_NOT_FOUND",
        "detail": "El código promocional no existe."
    }
    """

    # No HasBusinessMembership — onboarding users don't yet have an active membership.
    permission_classes = [IsAuthenticated]
    # Bypass billing enforcement so onboarding users (no active plan) can call this.
    billing_enforcement_bypass = True

    def post(self, request):
        from .promo_service import validate_promo_code

        code = (request.data.get('code') or '').strip()
        plan_code = (request.data.get('plan_code') or '').strip()
        billing_period = (request.data.get('billing_period') or 'monthly').strip()

        if not plan_code:
            return Response({'detail': 'plan_code es requerido.'}, status=status.HTTP_400_BAD_REQUEST)

        # Resolve plan
        try:
            plan = Plan.objects.get(code=plan_code, plan_status='active')
        except Plan.DoesNotExist:
            return Response(
                {'detail': f"Plan '{plan_code}' no encontrado o inactivo."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Resolve business — works for both onboarding and established users.
        business = _resolve_business_for_request(request)
        if business is None:
            return Response(
                {'detail': 'No se encontró el negocio asociado a tu cuenta.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        result = validate_promo_code(
            code=code,
            plan_code=plan_code,
            billing_period=billing_period,
            business=business,
            plan_price=plan.price,
        )

        if not result['valid']:
            return Response(result, status=status.HTTP_200_OK)

        return Response({
            'valid': True,
            'code': result['promo_code'].code,
            'discount_type': result['discount_type'],
            'discount_value': str(result['discount_value']),
            'duration_cycles': result['duration_cycles'],
            'original_amount': str(result['original_amount']),
            'discounted_amount': str(result['discounted_amount']),
            'summary': result['summary'],
        }, status=status.HTTP_200_OK)


def _resolve_business_for_request(request) -> 'Business | None':
    """
    Resolve the Business for the current request.

    Prefers the membership resolved by the standard access layer (supports
    X-Business-ID header for multi-tenant users).  Falls back to the user's
    first membership — matching the onboarding path where no header is sent.
    """
    membership = resolve_request_membership(request)
    if membership is not None:
        return membership.business

    # Onboarding fallback: user has a membership but access layer didn't resolve it
    # (e.g., no X-Business-ID header and HasBusinessMembership wasn't in the chain).
    first = (
        Membership.objects
        .select_related('business')
        .filter(user=request.user)
        .order_by('id')
        .first()
    )
    return first.business if first else None
