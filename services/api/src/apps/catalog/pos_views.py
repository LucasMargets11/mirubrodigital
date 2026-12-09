"""
catalog/pos_views.py — POS operative endpoints for product catalog.

Routes:
  GET /api/v1/pos/catalog/products/   — search / browse active products
  GET /api/v1/pos/catalog/categories/ — list active categories with product counts

Auth: EmployeeTokenAuthentication + PinChangeNotRequired
Capability: none (any authenticated, pin-cleared employee can browse products)

This endpoint exists because admin product routes use cookie-based auth
(IsAuthenticated + HasBusinessMembership).  The POS terminal needs product
data via X-Employee-Token for the sale creation form.
"""
from __future__ import annotations

import uuid as uuid_module

from django.db.models import Count, Prefetch, Q
from rest_framework import serializers as drf_serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.authentication import EmployeeTokenAuthentication
from apps.accounts.permissions import EmployeeIsAuthenticated, PinChangeNotRequired
from apps.business.models import CommercialSettings
from apps.inventory.services import (
    available_stock_quantity,
    pos_location_stock_builder,
    primary_stock_queryset,
    stock_availability_fields,
)

from .models import Product, ProductCategory


class PosProductSerializer(drf_serializers.Serializer):
    """Minimal product representation for POS sale creation."""

    id = drf_serializers.UUIDField()
    name = drf_serializers.CharField()
    sku = drf_serializers.CharField()
    price = drf_serializers.DecimalField(max_digits=12, decimal_places=2)
    # Físico en la ubicación principal (sin cambios de significado ni formato).
    stock_quantity = drf_serializers.SerializerMethodField()
    # Aditivos (bloque A): reservado por pedidos, disponible = físico −
    # reservado (puede ser negativo) y vendible = max(disponible, 0), que es
    # lo que muestra Caja.
    reserved_quantity = drf_serializers.SerializerMethodField()
    available_quantity = drf_serializers.SerializerMethodField()
    sellable_quantity = drf_serializers.SerializerMethodField()
    stock_min = drf_serializers.DecimalField(max_digits=12, decimal_places=2)
    category_id = drf_serializers.SerializerMethodField()
    is_active = drf_serializers.BooleanField()
    # Bloque F: null = una sola ubicación activa (vista compacta). Con varias:
    # {sale_location_name, others: [{location_id, location_name,
    # physical_quantity}]}; las otras ubicaciones van con su físico, como
    # información (no se venden desde Caja).
    location_stock = drf_serializers.SerializerMethodField()

    def get_location_stock(self, obj: Product):
        builder = self.context.get('location_stock_builder')
        return builder(obj.pk) if builder else None

    @staticmethod
    def _primary_stock(obj: Product):
        stock_records = getattr(obj, '_primary_stock_records', [])
        return stock_records[0] if stock_records else None

    def get_stock_quantity(self, obj: Product) -> str:
        stock = self._primary_stock(obj)
        return str(stock.quantity if stock else 0)

    def get_reserved_quantity(self, obj: Product) -> str:
        return stock_availability_fields(self._primary_stock(obj))['reserved_quantity']

    def get_available_quantity(self, obj: Product) -> str:
        return stock_availability_fields(self._primary_stock(obj))['available_quantity']

    def get_sellable_quantity(self, obj: Product) -> str:
        return stock_availability_fields(self._primary_stock(obj))['sellable_quantity']

    def get_category_id(self, obj: Product) -> str | None:
        return str(obj.category_id) if obj.category_id else None


class PosCategorySerializer(drf_serializers.Serializer):
    """Minimal category record for the POS category browser."""

    id = drf_serializers.UUIDField()
    name = drf_serializers.CharField()
    products_count = drf_serializers.IntegerField()


class PosCatalogProductsView(APIView):
    """
    GET /api/v1/pos/catalog/products/

    Returns active products for the employee's business.

    Optional query params:
        search=<str>        — filter by name or SKU (min 2 chars)
        category_id=<uuid>  — filter by category (exact match)
        in_stock_only=true  — exclude products with nothing sellable in the
                              primary location (quantity − reserved <= 0)
        limit=<int>         — max results (default 100, hard-cap 200)

    Response 200
    ------------
    { "results": [<PosProductSerializer>, ...], "count": <int> }
    """

    authentication_classes = [EmployeeTokenAuthentication]
    permission_classes = [EmployeeIsAuthenticated, PinChangeNotRequired]

    def get(self, request) -> Response:
        business = request.business
        search = (request.query_params.get('search') or '').strip()
        category_id_raw = (request.query_params.get('category_id') or '').strip()
        in_stock_only = request.query_params.get('in_stock_only', '').lower() in ('true', '1', 'yes')

        try:
            limit = min(int(request.query_params.get('limit', 100)), 200)
        except (ValueError, TypeError):
            limit = 100

        qs = (
            Product.objects
            .filter(business=business, is_active=True)
            .select_related('category')
            .prefetch_related(
                Prefetch(
                    'stock_levels',
                    queryset=primary_stock_queryset(business),
                    to_attr='_primary_stock_records',
                )
            )
            .order_by('name')
        )

        if len(search) >= 2:
            qs = qs.filter(
                Q(name__icontains=search) | Q(sku__icontains=search)
            )

        if category_id_raw:
            try:
                category_uuid = uuid_module.UUID(category_id_raw)
                qs = qs.filter(category_id=category_uuid)
            except ValueError:
                pass  # invalid UUID — ignore filter silently

        products = list(qs[:limit])

        # in_stock_only es un filtro de vista que activa Caja (por defecto
        # apagado): deja solo lo vendible en la ubicación principal
        # (físico − reservado > 0). No consulta allow_sell_without_stock: un
        # negocio que vende sin stock deja el filtro apagado y ve todo el
        # catálogo; la venta igual se decide en el servidor bajo lock.
        if in_stock_only:
            products = [
                p for p in products
                if getattr(p, '_primary_stock_records', [])
                and available_stock_quantity(getattr(p, '_primary_stock_records')[0]) > 0
            ]

        location_stock_builder = pos_location_stock_builder(business, [p.pk for p in products])
        data = PosProductSerializer(
            products, many=True,
            context={'business': business, 'location_stock_builder': location_stock_builder},
        ).data

        # Aditivo: Caja necesita saber si el negocio vende sin stock para
        # decidir si deja agregar productos sin unidades vendibles, aunque el
        # dispositivo no tenga snapshot offline descargado.
        allow_sell_without_stock = CommercialSettings.objects.for_business(business).allow_sell_without_stock

        return Response({
            'results': data,
            'count': len(data),
            'allow_sell_without_stock': allow_sell_without_stock,
        })


class PosCatalogCategoriesView(APIView):
    """
    GET /api/v1/pos/catalog/categories/

    Returns active categories for the employee's business, including the
    count of active products in each category.

    Response 200
    ------------
    { "results": [<PosCategorySerializer>, ...], "count": <int> }
    """

    authentication_classes = [EmployeeTokenAuthentication]
    permission_classes = [EmployeeIsAuthenticated, PinChangeNotRequired]

    def get(self, request) -> Response:
        business = request.business

        categories = (
            ProductCategory.objects
            .filter(business=business, is_active=True)
            .annotate(products_count=Count(
                'products', filter=Q(products__is_active=True)
            ))
            .order_by('name')
        )

        data = PosCategorySerializer(categories, many=True).data
        return Response({'results': data, 'count': len(data)})
