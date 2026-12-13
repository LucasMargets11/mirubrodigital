"""API de facturación electrónica.

F1: configuración, preparación y estado. Incremento 3: revisión, detalle e
historial, y —solo con DEBUG— autorización, solicitud de emisión **simulada**
en API DEV y conciliación. Ninguna vista llama al proveedor: la emisión y la
conciliación las ejecuta un proceso aparte (`fiscal_dev_worker`).
"""
from __future__ import annotations

import logging

from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import HasBusinessMembership, HasEntitlement, HasPermission
from apps.catalog.models import Product
from apps.sales.models import Sale

from . import dev_operations as ops
from .crypto import FiscalCredentialsError
from .emission import EmissionBlocked, EmissionError
from .permissions import HasAllPermissions
from .emission_gate import send_blockers
from .models import DevEmissionRequest, ElectronicVoucher, FiscalPointOfSale, FiscalSettings, ProductFiscalData
from .preparation import prepare_invoice
from .readiness import business_readiness
from .serializers import (
    CredentialsInputSerializer,
    DevAuthorizationInputSerializer,
    DevEmissionRequestInputSerializer,
    ElectronicVoucherDetailSerializer,
    ElectronicVoucherSerializer,
    FiscalPointOfSaleSerializer,
    FiscalSettingsSerializer,
    PrepareInvoiceSerializer,
    ProductFiscalDataSerializer,
)

logger = logging.getLogger(__name__)

BASE_PERMISSIONS = [IsAuthenticated, HasBusinessMembership, HasEntitlement, HasPermission]
ENTITLEMENT = 'gestion.invoices'
MANAGE = 'manage_fiscal_settings'


class FiscalReadinessView(APIView):
    permission_classes = BASE_PERMISSIONS
    required_entitlement = ENTITLEMENT
    required_permission = (MANAGE, 'issue_invoices')

    def get(self, request):
        return Response(business_readiness(request.business))


class FiscalSettingsView(APIView):
    permission_classes = BASE_PERMISSIONS
    required_entitlement = ENTITLEMENT
    required_permission = MANAGE

    def get(self, request):
        fiscal = FiscalSettings.objects.filter(business=request.business).first()
        if fiscal is None:
            return Response({'configured': False, 'settings': None})
        return Response({'configured': True, 'settings': FiscalSettingsSerializer(fiscal).data})

    def put(self, request):
        fiscal, _ = FiscalSettings.objects.get_or_create(business=request.business)
        serializer = FiscalSettingsSerializer(fiscal, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response({'configured': True, 'settings': serializer.data})


class FiscalPointOfSaleListView(APIView):
    permission_classes = BASE_PERMISSIONS
    required_entitlement = ENTITLEMENT
    required_permission = MANAGE

    def get(self, request):
        points = FiscalPointOfSale.objects.filter(business=request.business)
        return Response(FiscalPointOfSaleSerializer(points, many=True).data)

    def post(self, request):
        serializer = FiscalPointOfSaleSerializer(data=request.data, context={'business': request.business})
        serializer.is_valid(raise_exception=True)
        point = serializer.save(business=request.business)
        return Response(FiscalPointOfSaleSerializer(point).data, status=status.HTTP_201_CREATED)


class FiscalPointOfSaleCredentialsView(APIView):
    """Carga o reemplazo de credenciales. Nunca las devuelve."""
    permission_classes = BASE_PERMISSIONS
    required_entitlement = ENTITLEMENT
    required_permission = MANAGE

    def put(self, request, pk: int):
        point = get_object_or_404(FiscalPointOfSale, pk=pk, business=request.business)
        serializer = CredentialsInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            point.set_credentials(serializer.validated_data)
        except FiscalCredentialsError:
            logger.warning('fiscal credentials not saved: encryption unavailable (business=%s pos=%s)',
                           request.business.pk, point.number)
            return Response(
                {'code': 'fiscal_encryption_unavailable',
                 'message': 'No se pueden guardar credenciales: falta la clave de cifrado del servidor.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(FiscalPointOfSaleSerializer(point).data)


class ProductFiscalDataView(APIView):
    permission_classes = BASE_PERMISSIONS
    required_entitlement = ENTITLEMENT
    required_permission = MANAGE

    def _product(self, request, product_id):
        return get_object_or_404(Product, pk=product_id, business=request.business)

    def get(self, request, product_id):
        product = self._product(request, product_id)
        data = ProductFiscalData.objects.filter(product=product).first()
        if data is None:
            return Response({'product': str(product.pk), 'vat_rate': '', 'unit_code': None, 'updated_at': None})
        return Response(ProductFiscalDataSerializer(data).data)

    def put(self, request, product_id):
        product = self._product(request, product_id)
        data = ProductFiscalData.objects.filter(product=product).first()
        serializer = ProductFiscalDataSerializer(data, data=request.data, partial=data is not None)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save(product=product, business=request.business, updated_by=request.user)
        return Response(ProductFiscalDataSerializer(instance).data)


class SalePrepareInvoiceView(APIView):
    permission_classes = BASE_PERMISSIONS
    required_entitlement = ENTITLEMENT
    required_permission = 'issue_invoices'

    def post(self, request, sale_id):
        sale = get_object_or_404(Sale.objects.select_related('customer', 'business'), pk=sale_id, business=request.business)
        serializer = PrepareInvoiceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = prepare_invoice(
            sale,
            payment_condition=serializer.validated_data['payment_condition'],
            point_of_sale_id=serializer.validated_data.get('point_of_sale_id'),
            user=request.user,
        )
        body = {
            'prepared': result.prepared,
            'emission_available': False,
            'dev_emission_available': ops.dev_emission_available(request.business.pk),
            'voucher_type': result.voucher_type,
            'calculation': result.calculation,
            'blocking': [issue.as_dict() for issue in result.blocking],
            'warnings': [issue.as_dict() for issue in result.warnings],
        }
        if not result.prepared:
            return Response(body, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
        body['voucher'] = ElectronicVoucherDetailSerializer(result.voucher).data
        body['send_blockers'] = [issue.as_dict() for issue in send_blockers(result.voucher)]
        body['review'] = ops.review_package(result.voucher)
        return Response(body, status=status.HTTP_201_CREATED)


class SaleVoucherListView(APIView):
    permission_classes = BASE_PERMISSIONS
    required_entitlement = ENTITLEMENT
    required_permission = 'view_invoices'

    def get(self, request, sale_id):
        sale = get_object_or_404(Sale, pk=sale_id, business=request.business)
        vouchers = ElectronicVoucher.objects.filter(sale=sale, business=request.business).select_related('point_of_sale')
        return Response(ElectronicVoucherSerializer(vouchers, many=True).data)


# ------------------------------------------------------------- incremento 3

DEV_EMIT = ('issue_invoices', 'emit_dev_invoices')


class DevOnlyMixin:
    """Rutas de emisión DEV: sin DEBUG responden 404, como si no existieran."""

    def initial(self, request, *args, **kwargs):
        from django.conf import settings
        from django.http import Http404

        if not settings.DEBUG:
            raise Http404()
        return super().initial(request, *args, **kwargs)


def _error(exc: EmissionError, http_status: int) -> Response:
    return Response({'code': exc.code, 'codes': list(exc.codes), 'message': str(exc)}, status=http_status)


def _operation_error(exc: EmissionError) -> Response:
    if isinstance(exc, ops.TooSoon):
        return _error(exc, status.HTTP_429_TOO_MANY_REQUESTS)
    if isinstance(exc, (ops.Conflict, EmissionBlocked)):
        return _error(exc, status.HTTP_409_CONFLICT)
    if isinstance(exc, ops.OperationError) and 'not_reconcilable' not in exc.codes:
        return _error(exc, status.HTTP_400_BAD_REQUEST)
    return _error(exc, status.HTTP_409_CONFLICT)


def _voucher(request, voucher_id):
    return get_object_or_404(
        ElectronicVoucher.objects.select_related('point_of_sale'), pk=voucher_id, business=request.business,
    )


class VoucherDetailView(APIView):
    """Detalle e historial saneados (sin credenciales ni cuerpos crudos)."""
    permission_classes = BASE_PERMISSIONS
    required_entitlement = ENTITLEMENT
    required_permission = 'view_invoices'

    def get(self, request, voucher_id):
        return Response(ops.voucher_history(_voucher(request, voucher_id)))


class VoucherReviewView(APIView):
    """Paquete de revisión: pedido definitivo sin credenciales y su hash."""
    permission_classes = BASE_PERMISSIONS
    required_entitlement = ENTITLEMENT
    required_permission = 'issue_invoices'

    def get(self, request, voucher_id):
        return Response(ops.review_package(_voucher(request, voucher_id)))


class VoucherDevAuthorizationView(DevOnlyMixin, APIView):
    permission_classes = BASE_PERMISSIONS + [HasAllPermissions]
    required_entitlement = ENTITLEMENT
    required_permission = None
    required_permissions_all = DEV_EMIT

    def post(self, request, voucher_id):
        voucher = _voucher(request, voucher_id)
        serializer = DevAuthorizationInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            auth = ops.authorize(voucher.pk, business=request.business, user=request.user,
                                 request_sha256=data['request_sha256'], confirmations=data,
                                 note=data.get('note', ''))
        except EmissionError as exc:
            return _operation_error(exc)
        return Response(ops.authorization_summary(auth), status=status.HTTP_201_CREATED)


class VoucherDevEmissionRequestView(DevOnlyMixin, APIView):
    """Registra la solicitud (202). La ejecuta un proceso aparte."""
    permission_classes = BASE_PERMISSIONS + [HasAllPermissions]
    required_entitlement = ENTITLEMENT
    required_permission = None
    required_permissions_all = DEV_EMIT

    def post(self, request, voucher_id):
        from apps.accounts.permissions import get_request_membership

        voucher = _voucher(request, voucher_id)
        serializer = DevEmissionRequestInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            outcome = ops.request_dev_emission(
                voucher.pk, business=request.business, user=request.user,
                membership=get_request_membership(request),
                authorization_id=serializer.validated_data['authorization_id'],
                idempotency_key=request.headers.get('Idempotency-Key', ''),
            )
        except EmissionError as exc:
            return _operation_error(exc)
        return Response(ops.emission_request_summary(outcome.request),
                        status=status.HTTP_202_ACCEPTED if outcome.created else status.HTTP_200_OK)


class DevEmissionRequestDetailView(DevOnlyMixin, APIView):
    permission_classes = BASE_PERMISSIONS
    required_entitlement = ENTITLEMENT
    required_permission = 'view_invoices'

    def get(self, request, request_id):
        req = get_object_or_404(DevEmissionRequest.objects.select_related('requested_by'),
                                pk=request_id, business=request.business)
        return Response(ops.emission_request_summary(req))


class VoucherReconcileView(DevOnlyMixin, APIView):
    """Pide una conciliación (202). No reenvía nunca."""
    permission_classes = BASE_PERMISSIONS
    required_entitlement = ENTITLEMENT
    required_permission = 'issue_invoices'

    def post(self, request, voucher_id):
        voucher = _voucher(request, voucher_id)
        try:
            voucher = ops.request_manual_reconcile(voucher.pk, business=request.business, user=request.user)
        except EmissionError as exc:
            return _operation_error(exc)
        return Response(ops.reconciliation_summary(voucher), status=status.HTTP_202_ACCEPTED)
