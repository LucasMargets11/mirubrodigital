import uuid
from decimal import Decimal

from django.db.models import (
	DecimalField,
	F,
	OuterRef,
	Q,
	Subquery,
	Value,
)
from django.db.models.functions import Coalesce
from django.core.exceptions import ValidationError as DjangoValidationError
from django.shortcuts import get_object_or_404
from rest_framework import generics, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.access import resolve_business_context, resolve_request_membership
from apps.accounts.permissions import HasBusinessMembership, HasPermission, request_has_permission
from apps.catalog.models import Product
from apps.catalog.serializers import ProductSummarySerializer
from .import_guard import blocked_payload, legacy_xlsx_import_block_reasons
from .importer import (
	InventoryImportError,
	LegacyImportBlocked,
	apply_inventory_import,
	parse_inventory_import,
	serialize_preview_rows,
)
from .models import InventoryImportJob, ProductStock, StockLocation, StockMovement, StockReplenishment, StockTransfer
from .services import (
	PRIMARY_LOCATION_DEFAULT_NAME,
	StockLocationError,
	StockTransferConflict,
	create_stock_location,
	deactivate_stock_location,
	reactivate_stock_location,
	primary_stock_queryset,
	rename_stock_location,
	stock_by_location_breakdown,
	primary_stock_status,
	inventory_valuation_rows,
)
from .serializers import (
    InventoryImportJobSerializer,
	ProductStockSerializer,
	StockMovementCreateSerializer,
	StockLocationNameSerializer,
	StockLocationSerializer,
	StockMovementSerializer,
	StockReplenishmentCreateSerializer,
	StockReplenishmentDetailSerializer,
	StockReplenishmentListSerializer,
	StockTransferConfirmSerializer,
	StockTransferDetailSerializer,
	StockTransferListSerializer,
)


def _resolve_limit(raw_value: str | None, default: int = 5, maximum: int = 50) -> int:
	try:
		value = int(raw_value) if raw_value is not None else default
	except (TypeError, ValueError):
		value = default
	return max(1, min(value, maximum))


def _ensure_inventory_feature(request):
	membership = resolve_request_membership(request)
	if membership is None:
		return None, Response({'detail': 'No encontramos un negocio asociado al usuario.'}, status=403)
	context = resolve_business_context(request, membership)
	features = context.get('features', {})
	if not (features.get('inventory') and features.get('products')):
		return None, Response({'detail': 'Tu plan no incluye importaciones masivas de inventario.'}, status=403)
	return membership, None


class ProductStockListView(generics.ListAPIView):
	serializer_class = ProductStockSerializer
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'view_stock'
	pagination_class = None

	def get_queryset(self):
		business = getattr(self.request, 'business')
		queryset = primary_stock_queryset(business).select_related(
			'product', 'product__category'
		).filter(product__is_active=True)

		# Filter by category
		category_id = self.request.query_params.get('category')
		if category_id is not None:
			if category_id.lower() == 'null' or category_id == '':
				queryset = queryset.filter(product__category__isnull=True)
			else:
				queryset = queryset.filter(product__category_id=category_id)

		search = self.request.query_params.get('search')
		if search:
			queryset = queryset.filter(
				Q(product__name__icontains=search)
				| Q(product__sku__icontains=search)
				| Q(product__barcode__icontains=search)
			)

		status_filter = self.request.query_params.get('status')
		if status_filter == 'low':
			queryset = queryset.filter(quantity__lt=F('product__stock_min'), quantity__gt=0)
		elif status_filter == 'out':
			queryset = queryset.filter(quantity__lte=0)
		elif status_filter == 'ok':
			queryset = queryset.filter(quantity__gte=F('product__stock_min'))

		# Ordering
		ordering = self.request.query_params.get('ordering', 'product__name')
		valid_orderings = ['product__name', '-product__name', 'product__category__name', '-product__category__name', 'quantity', '-quantity']
		if ordering in valid_orderings:
			queryset = queryset.order_by(ordering)
		else:
			queryset = queryset.order_by('product__name')

		return queryset


class StockByLocationPagination(LimitOffsetPagination):
	# Misma convención que ventas y clientes (limit/offset, 25 por defecto).
	default_limit = 25
	max_limit = 100
	limit_query_param = 'limit'
	offset_query_param = 'offset'


class StockByLocationView(APIView):
	"""GET: existencias por producto y ubicación (bloque C, Stock → Inventario).

	Ruta propia en vez de ampliar `stock/`: esa lista son filas de saldo de la
	principal (`quantity` = físico de la principal; sin fila, el producto no
	aparece) y no está paginada. Acá cada producto del catálogo aparece una vez,
	con una entrada por ubicación activa y el total físico del negocio.

	Nunca escribe: sin principal materializada se muestra una «Local
	principal» virtual (`location_id: null`) con todo en cero.
	"""

	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'view_stock'
	valid_orderings = {
		'name': ('name', 'id'),
		'-name': ('-name', '-id'),
		'category__name': (F('category__name').asc(nulls_last=True), 'name', 'id'),
		'-category__name': (F('category__name').desc(nulls_last=True), 'name', 'id'),
	}

	def get(self, request):
		business = getattr(request, 'business')

		# Ubicaciones del negocio en una consulta; las desactivadas no forman
		# parte de la vista operativa (su historial: locations/<id>/ y
		# transfers/?location_id=).
		all_locations = list(
			StockLocation.objects.filter(business=business).order_by('-is_primary', 'name', 'id')
		)
		active_locations = [location for location in all_locations if location.is_active]
		if not all_locations:
			active_locations = [
				StockLocation(name=PRIMARY_LOCATION_DEFAULT_NAME, is_primary=True, is_active=True)
			]
			active_locations[0].pk = None

		shown_locations = active_locations
		location_id = (request.query_params.get('location_id') or '').strip()
		if location_id:
			selected = next((loc for loc in all_locations if str(loc.pk) == location_id), None)
			if selected is None:
				return Response({'detail': 'Ubicación no encontrada.'}, status=status.HTTP_404_NOT_FOUND)
			if not selected.is_active:
				return Response(
					{'error': {
						'code': 'LOCATION_INACTIVE',
						'message': f'«{selected.name}» está desactivada. Su historial está en Traslados y Movimientos.',
					}},
					status=status.HTTP_400_BAD_REQUEST,
				)
			shown_locations = [selected]

		products = Product.objects.filter(business=business).select_related('category')
		include_inactive = (request.query_params.get('include_inactive') or '').lower() == 'true'
		if not include_inactive:
			products = products.filter(is_active=True)
		category_id = request.query_params.get('category')
		if category_id is not None:
			if category_id.lower() == 'null' or category_id == '':
				products = products.filter(category__isnull=True)
			else:
				try:
					products = products.filter(category_id=uuid.UUID(category_id))
				except ValueError:
					products = products.none()
		search = request.query_params.get('search')
		if search:
			products = products.filter(
				Q(name__icontains=search) | Q(sku__icontains=search) | Q(barcode__icontains=search)
			)
		# Bloque E: productos puntuales (renglones de un traslado), hasta 100 ids.
		raw_ids = (request.query_params.get('product_ids') or '').strip()
		if raw_ids:
			parsed_ids = []
			for raw in raw_ids.split(',')[:100]:
				try:
					parsed_ids.append(uuid.UUID(raw.strip()))
				except ValueError:
					continue
			products = products.filter(pk__in=parsed_ids)
		# Semáforo vigente (bloque E): misma regla que `stock/` y el panel, sobre
		# el físico de la principal activa; sin fila cuenta como 0. Los umbrales
		# por ubicación quedan para su etapa.
		primary = next((loc for loc in all_locations if loc.is_primary and loc.is_active), None)
		status_filter = (request.query_params.get('status') or '').strip()
		if status_filter in ('low', 'out', 'ok'):
			primary_quantity = Coalesce(
				Subquery(
					ProductStock.objects.filter(
						business=business, product=OuterRef('pk'), location_id=primary.pk if primary else None,
					).values('quantity')[:1],
					output_field=DecimalField(max_digits=12, decimal_places=2),
				),
				Value(Decimal('0')),
				output_field=DecimalField(max_digits=12, decimal_places=2),
			)
			products = products.annotate(primary_quantity=primary_quantity)
			if status_filter == 'low':
				products = products.filter(primary_quantity__lt=F('stock_min'), primary_quantity__gt=0)
			elif status_filter == 'out':
				products = products.filter(primary_quantity__lte=0)
			else:
				products = products.filter(primary_quantity__gte=F('stock_min'), primary_quantity__gt=0)
		ordering = self.valid_orderings.get(request.query_params.get('ordering') or 'name', self.valid_orderings['name'])
		products = products.order_by(*ordering)

		# Pagina por producto antes de armar el desglose.
		paginator = StockByLocationPagination()
		page = paginator.paginate_queryset(products, request, view=self)
		breakdown = stock_by_location_breakdown(
			business, page, shown_locations, primary_location_id=primary.pk if primary else None,
		)
		results = [
			{
				'product': ProductSummarySerializer(entry['product']).data,
				'business_physical_quantity': entry['business_physical_quantity'],
				'primary_status': entry['primary_status'],
				'locations': entry['locations'],
			}
			for entry in breakdown
		]
		return Response({
			'count': paginator.count,
			'next': paginator.get_next_link(),
			'previous': paginator.get_previous_link(),
			'location_id': location_id or None,
			'locations': [
				{
					'id': str(location.pk) if location.pk else None,
					'name': location.name,
					'is_primary': location.is_primary,
				}
				for location in shown_locations
			],
			'results': results,
		})


class StockMovementListCreateView(generics.ListCreateAPIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	# POST: entrada física (IN) con `receive_stock`; salida, ajuste y merma con
	# `manage_stock` (bloque B). HasPermission deja pasar a quien tenga alguno
	# de los dos y create() exige el que corresponde al tipo pedido.
	permission_map = {
		'GET': 'view_stock',
		'POST': ('receive_stock', 'manage_stock'),
	}
	pagination_class = None

	def create(self, request, *args, **kwargs):
		movement_type = str(request.data.get('movement_type') or '').upper()
		required = 'receive_stock' if movement_type == StockMovement.MovementType.IN else 'manage_stock'
		if not request_has_permission(request, required):
			return Response(
				{'detail': 'No tenes permisos para registrar este tipo de movimiento.', 'required_permission': required},
				status=status.HTTP_403_FORBIDDEN,
			)
		return super().create(request, *args, **kwargs)

	def get_queryset(self):
		business = getattr(self.request, 'business')
		queryset = StockMovement.objects.select_related('product', 'product__category', 'location', 'created_by').filter(business=business)
		product_id = self.request.query_params.get('product_id')
		if product_id:
			queryset = queryset.filter(product_id=product_id)
		# Bloque D: historial de una ubicación (también desactivada).
		location_id = self.request.query_params.get('location_id')
		if location_id:
			location = _get_business_location(business, location_id)
			if location is None:
				return StockMovement.objects.none()
			queryset = queryset.filter(location=location)
		limit = _resolve_limit(self.request.query_params.get('limit'), default=100, maximum=200)
		return queryset.order_by('-created_at')[:limit]

	def get_serializer_class(self):
		if self.request.method == 'POST':
			return StockMovementCreateSerializer
		return StockMovementSerializer


class StockMovementDetailView(generics.RetrieveAPIView):
	serializer_class = StockMovementSerializer
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'view_stock'

	def get_queryset(self):
		business = getattr(self.request, 'business')
		return StockMovement.objects.select_related('product', 'product__category', 'location', 'created_by').filter(business=business)


class InventorySummaryView(APIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'view_stock'

	def get(self, request):
		business = getattr(request, 'business')
		queryset = primary_stock_queryset(business).select_related(
			'product'
		).filter(product__is_active=True)
		total_products = queryset.count()
		low_stock = queryset.filter(quantity__lt=F('product__stock_min'), quantity__gt=0).count()
		out_of_stock = queryset.filter(quantity__lte=0).count()

		healthy_products = max(total_products - low_stock - out_of_stock, 0)
		healthy_ratio = (healthy_products / total_products) if total_products else None
		low_ratio = (low_stock / total_products) if total_products else None
		out_ratio = (out_of_stock / total_products) if total_products else None

		return Response(
			{
				'total_products': total_products,
				'low_stock': low_stock,
				'out_of_stock': out_of_stock,
				'healthy_products': healthy_products,
				'healthy_ratio': healthy_ratio,
				'low_ratio': low_ratio,
				'out_ratio': out_ratio,
			}
		)


class LowStockAlertView(generics.ListAPIView):
	serializer_class = ProductStockSerializer
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'view_stock'
	pagination_class = None
	status_filter = 'low'
	maximum_limit = 50

	def get_queryset(self):
		business = getattr(self.request, 'business')
		queryset = primary_stock_queryset(business).select_related('product').filter(
			product__is_active=True,
		)
		if self.status_filter == 'low':
			queryset = queryset.filter(quantity__lt=F('product__stock_min'), quantity__gt=0)
		elif self.status_filter == 'out':
			queryset = queryset.filter(quantity__lte=0)
		ordering = self.request.query_params.get('ordering')
		if ordering == 'qty':
			queryset = queryset.order_by('quantity', 'product__name')
		else:
			queryset = queryset.order_by('product__name')
		limit = _resolve_limit(self.request.query_params.get('limit'), default=5, maximum=self.maximum_limit)
		return queryset[:limit]


class OutOfStockAlertView(LowStockAlertView):
	status_filter = 'out'


class InventoryRecentMovementsView(generics.ListAPIView):
	serializer_class = StockMovementSerializer
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'view_stock'
	pagination_class = None

	def get_queryset(self):
		business = getattr(self.request, 'business')
		limit = _resolve_limit(self.request.query_params.get('limit'), default=5, maximum=100)
		return StockMovement.objects.select_related('product', 'product__category', 'location', 'created_by').filter(business=business).order_by('-created_at')[:limit]


class InventoryValuationPagination(LimitOffsetPagination):
	default_limit = 25
	max_limit = 100


def _money(value) -> str:
	return str(Decimal(value or 0).quantize(Decimal('0.01')))


class InventoryValuationView(APIView):
	"""GET: valorización FÍSICA del inventario (bloque VAL).

	Alcance: todo el negocio (Σ ubicaciones activas; una ubicación desactivada
	no puede tener saldo, ver `deactivate_stock_location`) o una ubicación
	activa con `location_id` (ajena o inexistente → 404, desactivada → 400
	LOCATION_INACTIVE, igual que `stock/by-location/`).

	Una fila por producto del catálogo (sin fila de saldo → 0), paginada con
	limit/offset (25/100). `totals`, `by_location` y `anomalies` cubren TODO el
	conjunto filtrado, no la página. Regla de importes y reparto de centavos:
	bloque VAL en `services.py`. Costos y diferencia precio − costo solo con
	`manage_products` (regla previa de la pantalla, sin ampliar).

	El reparto necesita los saldos de todas las ubicaciones de cada producto,
	así que filtra, ordena y pagina en memoria sobre dos consultas de
	conjunto (productos y saldos); nunca una consulta por producto.
	"""

	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'view_stock'

	def get(self, request):
		membership = resolve_request_membership(request)
		if membership is None:
			return Response({'detail': 'No encontramos un negocio asociado al usuario.'}, status=403)

		context = resolve_business_context(request, membership)
		features = context.get('features', {})
		if not (features.get('inventory') and features.get('products')):
			return Response({'detail': 'Tu plan no incluye inventario y productos habilitados.'}, status=403)

		can_view_costs = request_has_permission(request, 'manage_products')
		business = membership.business
		params = request.query_params

		all_locations = list(
			StockLocation.objects.filter(business=business).order_by('-is_primary', 'name', 'id')
		)
		active_locations = [location for location in all_locations if location.is_active]
		location_id = (params.get('location_id') or '').strip()
		selected = None
		if location_id:
			selected = next((loc for loc in all_locations if str(loc.pk) == location_id), None)
			if selected is None:
				return Response({'detail': 'Ubicación no encontrada.'}, status=status.HTTP_404_NOT_FOUND)
			if not selected.is_active:
				return Response(
					{'error': {
						'code': 'LOCATION_INACTIVE',
						'message': f'«{selected.name}» está desactivada. Su historial está en Traslados y Movimientos.',
					}},
					status=status.HTTP_400_BAD_REQUEST,
				)
		scope_locations = [selected] if selected else active_locations
		scope_ids = [location.pk for location in scope_locations]

		products = Product.objects.filter(business=business)
		active_param = params.get('active')
		if active_param == 'false':
			products = products.filter(is_active=False)
		elif active_param in (None, '', 'true'):
			products = products.filter(is_active=True)
		# 'all': activos e inactivos.
		search = params.get('q')
		if search:
			products = products.filter(
				Q(name__icontains=search) | Q(sku__icontains=search) | Q(barcode__icontains=search)
			)

		# El reparto usa TODAS las ubicaciones activas aunque se consulte una.
		rows = inventory_valuation_rows(business, products, active_locations)
		zero = Decimal('0')
		for row in rows:
			row['scope_quantity'] = sum((row['quantity'].get(key, zero) for key in scope_ids), zero)
			row['scope_sale'] = sum((row['sale'].get(key, zero) for key in scope_ids), zero)
			row['scope_cost'] = sum((row['cost'].get(key, zero) for key in scope_ids), zero)

		# Semáforo sobre el físico del alcance con el único mínimo del producto
		# (los mínimos por ubicación quedan para su etapa).
		status_filter = params.get('status')
		if status_filter in ('low', 'out', 'ok'):
			rows = [
				row for row in rows
				if primary_stock_status(row['scope_quantity'], Decimal(row['product'].stock_min)) == status_filter
			]
		# hide_zero conserva los negativos (anomalía visible); only_in_stock
		# (contrato previo) deja solo los positivos.
		if params.get('hide_zero') == 'true':
			rows = [row for row in rows if row['scope_quantity'] != 0]
		if params.get('only_in_stock') == 'true':
			rows = [row for row in rows if row['scope_quantity'] > 0]

		def name_key(row):
			return (row['product'].name, str(row['product'].pk))

		sort_param = params.get('sort') or 'sale_value_desc'
		if sort_param == 'name_asc':
			rows.sort(key=name_key)
		else:
			if sort_param == 'profit_desc' and can_view_costs:
				metric = lambda row: row['scope_sale'] - row['scope_cost']  # noqa: E731
			elif sort_param == 'qty_desc':
				metric = lambda row: row['scope_quantity']  # noqa: E731
			else:
				metric = lambda row: row['scope_sale']  # noqa: E731
			rows.sort(key=name_key)
			rows.sort(key=metric, reverse=True)  # estable: empates por nombre

		paginator = InventoryValuationPagination()
		page = paginator.paginate_queryset(rows, request, view=self)
		items = []
		for row in page:
			product = row['product']
			quantity = row['scope_quantity']
			price = Decimal(product.price)
			cost = Decimal(product.cost)
			item = {
				'product_id': str(product.pk),
				'name': product.name,
				'sku': product.sku,
				'is_active': product.is_active,
				'qty': _money(quantity),
				'price': _money(price),
				'sale_value': _money(row['scope_sale']),
				'stock_min': _money(product.stock_min),
				'status': primary_stock_status(quantity, Decimal(product.stock_min)),
				'negative_stock': quantity < 0,
				# IMP-1: un precio/costo pendiente es un dato faltante aunque el
				# producto no tenga existencias (mismas marcas que el 0).
				'missing_price': product.price_pending or (quantity != 0 and price <= 0),
			}
			if can_view_costs:
				margin_known = price > 0 and not product.price_pending and not product.cost_pending
				item.update({
					'cost': _money(cost),
					'cost_value': _money(row['scope_cost']),
					'potential_profit': _money(row['scope_sale'] - row['scope_cost']),
					'margin_pct': str(((price - cost) / price).quantize(Decimal('0.0001'))) if margin_known else None,
					'missing_cost': product.cost_pending or (quantity != 0 and cost <= 0),
				})
			items.append(item)

		# Desglose y totales: sumas de partes ya repartidas (cierran al centavo).
		by_location = []
		total_sale = zero
		total_cost = zero
		for location in scope_locations:
			sale = sum((row['sale'].get(location.pk, zero) for row in rows), zero)
			cost = sum((row['cost'].get(location.pk, zero) for row in rows), zero)
			total_sale += sale
			total_cost += cost
			by_location.append({
				'location_id': str(location.pk),
				'location_name': location.name,
				'is_primary': location.is_primary,
				'total_sale_value': _money(sale),
				'total_cost_value': _money(cost) if can_view_costs else None,
				'total_potential_profit': _money(sale - cost) if can_view_costs else None,
			})

		negatives = [row for row in rows if row['scope_quantity'] < 0]
		nonzero = [row for row in rows if row['scope_quantity'] != 0]
		count = len(rows)
		return Response(
			{
				'scope': {
					'type': 'location' if selected else 'business',
					'location_id': str(selected.pk) if selected else None,
					'location_name': selected.name if selected else None,
					'active_locations_count': len(active_locations),
				},
				'totals': {
					'total_cost_value': _money(total_cost) if can_view_costs else None,
					'total_sale_value': _money(total_sale),
					'total_potential_profit': _money(total_sale - total_cost) if can_view_costs else None,
					'items_count': count,
				},
				'by_location': by_location,
				'anomalies': {
					'negative_items_count': len(negatives),
					'negative_sale_value': _money(sum((row['scope_sale'] for row in negatives), zero)),
					'negative_cost_value': (
						_money(sum((row['scope_cost'] for row in negatives), zero)) if can_view_costs else None
					),
					'missing_cost_items_count': (
						sum(1 for row in nonzero if row['product'].cost_pending or Decimal(row['product'].cost) <= 0)
						if can_view_costs else None
					),
					'missing_price_items_count': sum(
						1 for row in nonzero if row['product'].price_pending or Decimal(row['product'].price) <= 0
					),
					'inactive_with_stock_count': sum(1 for row in nonzero if not row['product'].is_active),
				},
				'pagination': {
					'count': count,
					'limit': paginator.limit,
					'offset': paginator.offset,
				},
				'items': items,
			}
		)


def _legacy_import_blocked_response(business):
	"""P13: 409 si el importador XLSX anterior está bloqueado para el negocio."""
	reasons = legacy_xlsx_import_block_reasons(business)
	if reasons:
		return Response(blocked_payload(reasons), status=409)
	return None


class InventoryImportAvailabilityView(APIView):
	"""P13: si el negocio puede usar el importador XLSX anterior, y por qué no."""

	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'manage_stock'

	def get(self, request):
		membership, error_response = _ensure_inventory_feature(request)
		if error_response:
			return error_response
		reasons = legacy_xlsx_import_block_reasons(membership.business)
		if reasons:
			return Response({'available': False, **blocked_payload(reasons)})
		return Response({'available': True, 'detail': '', 'code': None, 'reasons': []})


class InventoryImportUploadView(APIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'manage_stock'
	parser_classes = [MultiPartParser]

	def post(self, request):
		membership, error_response = _ensure_inventory_feature(request)
		if error_response:
			return error_response

		blocked = _legacy_import_blocked_response(membership.business)
		if blocked:
			return blocked

		upload = request.FILES.get('file')
		if upload is None:
			return Response({'detail': 'Debes adjuntar un archivo .xlsx.'}, status=400)
		if not (upload.name or '').lower().endswith('.xlsx'):
			return Response({'detail': 'El archivo debe tener formato .xlsx.'}, status=400)

		try:
			rows, summary = parse_inventory_import(upload, business=membership.business)
		except InventoryImportError as exc:
			return Response({'detail': str(exc)}, status=400)

		job = InventoryImportJob.objects.create(
			business=membership.business,
			created_by=request.user if getattr(request.user, 'is_authenticated', False) else None,
			filename=upload.name or 'importar-stock.xlsx',
			rows=rows,
			summary=summary,
			error_count=summary.get('error_count', 0),
			warning_count=summary.get('warning_count', 0),
		)
		serializer = InventoryImportJobSerializer(job)
		return Response(serializer.data, status=201)


class InventoryImportDetailView(APIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'manage_stock'

	def get(self, request, import_id):
		membership, error_response = _ensure_inventory_feature(request)
		if error_response:
			return error_response
		job = get_object_or_404(InventoryImportJob, pk=import_id, business=membership.business)
		serializer = InventoryImportJobSerializer(job)
		return Response(serializer.data)


class InventoryImportPreviewView(APIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'manage_stock'

	def post(self, request, import_id):
		membership, error_response = _ensure_inventory_feature(request)
		if error_response:
			return error_response
		job = get_object_or_404(InventoryImportJob, pk=import_id, business=membership.business)
		blocked = _legacy_import_blocked_response(membership.business)
		if blocked:
			return blocked
		return Response({'summary': job.summary or {}, 'rows': serialize_preview_rows(job.rows)})


class InventoryImportApplyView(APIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'manage_stock'

	def post(self, request, import_id):
		membership, error_response = _ensure_inventory_feature(request)
		if error_response:
			return error_response
		job = get_object_or_404(InventoryImportJob, pk=import_id, business=membership.business)
		if job.status == InventoryImportJob.Status.PROCESSING:
			return Response({'detail': 'La importación ya se está procesando.'}, status=409)
		if job.status == InventoryImportJob.Status.DONE:
			serializer = InventoryImportJobSerializer(job)
			return Response(serializer.data)
		try:
			apply_inventory_import(job, business=membership.business, user=request.user)
		except LegacyImportBlocked as exc:
			return Response(blocked_payload(exc.reasons), status=409)
		except InventoryImportError as exc:
			return Response({'detail': str(exc)}, status=400)
		serializer = InventoryImportJobSerializer(job)
		return Response(serializer.data)


# ---------------------------------------------------------------------------
# Replenishment views
# ---------------------------------------------------------------------------

class ReplenishmentListCreateView(APIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	permission_map = {
		'GET': 'view_purchases',
		'POST': 'manage_purchases',
	}

	def get_required_permission(self):
		return self.permission_map.get(self.request.method.upper())

	def get(self, request):
		business = getattr(request, 'business')
		queryset = (
			StockReplenishment.objects
			.select_related('account', 'transaction')
			.filter(business=business)
			.order_by('-occurred_at')
		)

		# Filters
		date_from = request.query_params.get('date_from')
		date_to = request.query_params.get('date_to')
		search = request.query_params.get('search')
		account_id = request.query_params.get('account_id')

		if date_from:
			queryset = queryset.filter(occurred_at__gte=date_from)
		if date_to:
			queryset = queryset.filter(occurred_at__lte=date_to)
		if search:
			queryset = queryset.filter(
				Q(supplier_name__icontains=search) | Q(invoice_number__icontains=search)
			)
		if account_id:
			queryset = queryset.filter(account_id=account_id)

		serializer = StockReplenishmentListSerializer(queryset, many=True)
		return Response(serializer.data)

	def post(self, request):
		serializer = StockReplenishmentCreateSerializer(
			data=request.data, context={'request': request}
		)
		serializer.is_valid(raise_exception=True)
		replenishment = serializer.save()
		out = StockReplenishmentDetailSerializer(replenishment, context={'request': request})
		return Response(out.data, status=status.HTTP_201_CREATED)


class ReplenishmentDetailView(APIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'view_purchases'

	def get(self, request, pk):
		business = getattr(request, 'business')
		replenishment = get_object_or_404(
			StockReplenishment.objects.select_related(
				'account', 'transaction', 'transaction__account', 'purchase_category'
			),
			pk=pk,
			business=business,
		)
		serializer = StockReplenishmentDetailSerializer(replenishment, context={'request': request})
		return Response(serializer.data)


class ReplenishmentVoidView(APIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'manage_purchases'

	def post(self, request, pk):
		business = getattr(request, 'business')
		replenishment = get_object_or_404(
			StockReplenishment.objects.select_related('transaction'),
			pk=pk,
			business=business,
		)
		reason = (request.data.get('reason') or '').strip()
		if not reason:
			return Response({'detail': 'El motivo de anulación es requerido.'}, status=400)

		from .services import void_stock_replenishment
		try:
			replenishment = void_stock_replenishment(
				replenishment=replenishment,
				reason=reason,
				voided_by=request.user,
			)
		except DjangoValidationError as exc:
			# Toda la anulación es atómica: no queda nada escrito (bloque D).
			message = getattr(exc, 'message', None) or '; '.join(exc.messages)
			return Response({'detail': message}, status=status.HTTP_400_BAD_REQUEST)
		serializer = StockReplenishmentDetailSerializer(replenishment, context={'request': request})
		return Response(serializer.data)


# ---------------------------------------------------------------------------
# Stock transfer views
# ---------------------------------------------------------------------------

class StockTransferListCreateView(APIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	permission_map = {
		'GET': 'view_stock',
		'POST': 'transfer_stock',
	}

	def get_required_permission(self):
		return self.permission_map.get(self.request.method.upper())

	def get(self, request):
		business = getattr(request, 'business')
		limit = _resolve_limit(request.query_params.get('limit'), default=50, maximum=200)
		queryset = (
			StockTransfer.objects
			.filter(business=business)
			.select_related('origin_location', 'destination_location', 'created_by')
			.prefetch_related('lines__product')
		)
		# Historial de una ubicación (activa o desactivada): como origen o destino.
		location_id = request.query_params.get('location_id')
		if location_id:
			location = _get_business_location(business, location_id)
			if location is None:
				return Response({'detail': 'Ubicación no encontrada.'}, status=status.HTTP_404_NOT_FOUND)
			queryset = queryset.filter(Q(origin_location=location) | Q(destination_location=location))
		queryset = queryset.order_by('-created_at')[:limit]
		serializer = StockTransferListSerializer(queryset, many=True, context={'request': request})
		return Response(serializer.data)

	def post(self, request):
		serializer = StockTransferConfirmSerializer(data=request.data, context={'request': request})
		serializer.is_valid(raise_exception=True)
		try:
			transfer = serializer.save()
		except StockTransferConflict as exc:
			return Response(
				{'error': {'code': 'IDEMPOTENCY_KEY_CONFLICT', 'message': str(exc)}},
				status=status.HTTP_409_CONFLICT,
			)
		created = serializer.context.get('created', True)
		response_status = status.HTTP_201_CREATED if created else status.HTTP_200_OK
		return Response(serializer.data, status=response_status)


class StockTransferDetailView(generics.RetrieveAPIView):
	serializer_class = StockTransferDetailSerializer
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'view_stock'

	def get_queryset(self):
		business = getattr(self.request, 'business')
		return (
			StockTransfer.objects
			.filter(business=business)
			.select_related('origin_location', 'destination_location', 'created_by')
			.prefetch_related('lines__product')
		)


# ---------------------------------------------------------------------------
# Ubicaciones (bloque B)
# ---------------------------------------------------------------------------

def _get_business_location(business, location_id):
	try:
		return StockLocation.objects.get(pk=location_id, business=business)
	except (StockLocation.DoesNotExist, ValueError, DjangoValidationError):
		return None


def _location_error_response(exc: StockLocationError):
	body = {'error': {'code': exc.error_code, 'message': exc.messages[0]}}
	body['error'].update(exc.detail)
	return Response(body, status=status.HTTP_400_BAD_REQUEST)


class StockLocationListCreateView(APIView):
	"""GET: ubicaciones del negocio (incluye desactivadas; ?is_active=true|false).
	POST: alta de una ubicación secundaria {name}.

	GET no escribe: en un negocio que todavía no materializó su principal la
	lista puede estar vacía. El alta materializa la principal con el mecanismo
	existente antes de crear la secundaria.
	"""

	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	permission_map = {
		'GET': 'view_stock',
		'POST': 'manage_stock_locations',
	}

	def get(self, request):
		business = getattr(request, 'business')
		queryset = StockLocation.objects.filter(business=business)
		raw_active = (request.query_params.get('is_active') or '').strip().lower()
		if raw_active in ('true', '1'):
			queryset = queryset.filter(is_active=True)
		elif raw_active in ('false', '0'):
			queryset = queryset.filter(is_active=False)
		queryset = queryset.order_by('-is_primary', '-is_active', 'name')
		return Response(StockLocationSerializer(queryset, many=True).data)

	def post(self, request):
		business = getattr(request, 'business')
		serializer = StockLocationNameSerializer(data=request.data)
		serializer.is_valid(raise_exception=True)
		try:
			location = create_stock_location(business=business, name=serializer.validated_data['name'])
		except StockLocationError as exc:
			return _location_error_response(exc)
		return Response(StockLocationSerializer(location).data, status=status.HTTP_201_CREATED)


class StockLocationDetailView(APIView):
	"""GET: una ubicación (también desactivada). PATCH: renombrar {name}."""

	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	permission_map = {
		'GET': 'view_stock',
		'PATCH': 'manage_stock_locations',
	}

	def get(self, request, pk):
		location = _get_business_location(getattr(request, 'business'), pk)
		if location is None:
			return Response({'detail': 'Ubicación no encontrada.'}, status=status.HTTP_404_NOT_FOUND)
		return Response(StockLocationSerializer(location).data)

	def patch(self, request, pk):
		business = getattr(request, 'business')
		if _get_business_location(business, pk) is None:
			return Response({'detail': 'Ubicación no encontrada.'}, status=status.HTTP_404_NOT_FOUND)
		serializer = StockLocationNameSerializer(data=request.data)
		serializer.is_valid(raise_exception=True)
		try:
			location = rename_stock_location(business=business, location_id=pk, name=serializer.validated_data['name'])
		except StockLocationError as exc:
			return _location_error_response(exc)
		return Response(StockLocationSerializer(location).data)


class StockLocationDeactivateView(APIView):
	"""POST: desactiva una ubicación secundaria sin stock ni reservas (idempotente)."""

	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'manage_stock_locations'

	def post(self, request, pk):
		business = getattr(request, 'business')
		if _get_business_location(business, pk) is None:
			return Response({'detail': 'Ubicación no encontrada.'}, status=status.HTTP_404_NOT_FOUND)
		try:
			location = deactivate_stock_location(business=business, location_id=pk)
		except StockLocationError as exc:
			return _location_error_response(exc)
		return Response(StockLocationSerializer(location).data)


class StockLocationReactivateView(APIView):
	"""POST: reactiva una ubicación desactivada (idempotente, bloque RL).

	Conserva id, nombre, saldos e historial; no crea saldos ni movimientos ni
	cambia la principal.
	"""

	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'manage_stock_locations'

	def post(self, request, pk):
		business = getattr(request, 'business')
		if _get_business_location(business, pk) is None:
			return Response({'detail': 'Ubicación no encontrada.'}, status=status.HTTP_404_NOT_FOUND)
		location = reactivate_stock_location(business=business, location_id=pk)
		return Response(StockLocationSerializer(location).data)
