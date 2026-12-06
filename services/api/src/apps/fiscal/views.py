"""API de facturación electrónica (F1: configuración, preparación y estado).

No hay rutas de emisión ni de conexión con el proveedor en este bloque.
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

from .crypto import FiscalCredentialsError
from .emission_gate import send_blockers
from .models import ElectronicVoucher, FiscalPointOfSale, FiscalSettings, ProductFiscalData
from .preparation import prepare_invoice
from .readiness import business_readiness
from .serializers import (
    CredentialsInputSerializer,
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
            'voucher_type': result.voucher_type,
            'calculation': result.calculation,
            'blocking': [issue.as_dict() for issue in result.blocking],
            'warnings': [issue.as_dict() for issue in result.warnings],
        }
        if not result.prepared:
            return Response(body, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
        body['voucher'] = ElectronicVoucherDetailSerializer(result.voucher).data
        body['send_blockers'] = [issue.as_dict() for issue in send_blockers(result.voucher)]
        return Response(body, status=status.HTTP_201_CREATED)


class SaleVoucherListView(APIView):
    permission_classes = BASE_PERMISSIONS
    required_entitlement = ENTITLEMENT
    required_permission = 'view_invoices'

    def get(self, request, sale_id):
        sale = get_object_or_404(Sale, pk=sale_id, business=request.business)
        vouchers = ElectronicVoucher.objects.filter(sale=sale, business=request.business).select_related('point_of_sale')
        return Response(ElectronicVoucherSerializer(vouchers, many=True).data)
