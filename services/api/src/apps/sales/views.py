import logging
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from uuid import UUID

from django.db.models import Count, Q, Sum, DecimalField, OuterRef, Subquery, Value
from django.db.models.functions import Coalesce
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import generics
from rest_framework.exceptions import APIException
from rest_framework.permissions import IsAuthenticated
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import HasBusinessMembership, HasDashboardAccess, HasEntitlement, HasPermission
from apps.cash.payment_rules import is_unavailable_for_new_payment
from apps.cash.models import Payment, CashSession, CashMovement
from apps.inventory.services import (
    INSUFFICIENT_STOCK_MESSAGE,
    available_stock_quantity,
    ensure_stock_record,
    lock_stock_records,
    register_stock_movement,
    release_stock,
    reserve_stock,
    sellable_stock_quantity,
    stock_shortage_message,
    stock_shortage_payload,
)
from apps.inventory.models import StockMovement
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import connection, transaction
from rest_framework import viewsets, status
from rest_framework.decorators import action
from apps.catalog.sellability import (
    ORDER_PRICE_NEEDS_REVIEW,
    PRODUCT_NOT_SELLABLE,
    parse_accepted_item_ids,
    product_not_sellable_reason,
    zero_price_line_needs_review,
)

from .models import Sale, SaleItem, Order, OrderItem, OrderHistory, OrderPayment
from .serializers import (
	SaleCancelSerializer,
	SaleCreateSerializer,
	SaleDetailSerializer,
	SaleListSerializer,
	SaleTimelineSerializer,
    OrderSerializer,
    OrderCreateSerializer,
    OrderListSerializer,
)


def _annotate_payments_totals(queryset):
	payment_totals = (
		Payment.objects.filter(sale_id=OuterRef('pk'))
		.values('sale_id')
		.annotate(total=Sum('amount'))
		.values('total')[:1]
	)
	zero_value = Value(Decimal('0'), output_field=DecimalField(max_digits=12, decimal_places=2))
	return queryset.annotate(
		payments_total=Coalesce(
			Subquery(payment_totals, output_field=DecimalField(max_digits=12, decimal_places=2)),
			zero_value,
		)
	)


class SalesPagination(LimitOffsetPagination):

	default_limit = 25
	max_limit = 100
	limit_query_param = 'limit'
	offset_query_param = 'offset'


class SaleListCreateView(generics.ListCreateAPIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	permission_map = {
		'GET': 'view_sales',
		'POST': 'create_sales',
	}
	serializer_class = SaleListSerializer
	pagination_class = SalesPagination

	def get_queryset(self):
		business = getattr(self.request, 'business')
		queryset = (
			Sale.objects.filter(business=business)
			.select_related('customer', 'invoice')
			.annotate(items_count=Count('items'))
		)

		status_param = self.request.query_params.get('status') or ''
		statuses = [value.strip() for value in status_param.split(',') if value.strip() in Sale.Status.values]
		if statuses:
			queryset = queryset.filter(status__in=statuses)

		payment_param = self.request.query_params.get('payment_method') or ''
		payment_methods = [value.strip() for value in payment_param.split(',') if value.strip() in Sale.PaymentMethod.values]
		if payment_methods:
			queryset = queryset.filter(payment_method__in=payment_methods)

		date_from = self._parse_date(self.request.query_params.get('date_from'))
		if date_from:
			queryset = queryset.filter(created_at__date__gte=date_from)

		date_to = self._parse_date(self.request.query_params.get('date_to'))
		if date_to:
			queryset = queryset.filter(created_at__date__lte=date_to)

		search = (self.request.query_params.get('search') or '').strip()
		if search:
			uuid_filter = self._parse_uuid(search)
			filters = Q(customer__name__icontains=search) | Q(notes__icontains=search)
			filters |= Q(customer__doc_number__icontains=search)
			filters |= Q(customer__email__icontains=search)
			filters |= Q(customer__phone__icontains=search)
			if search.isdigit():
				filters |= Q(number=int(search))
			if uuid_filter:
				filters |= Q(pk=uuid_filter)
			queryset = queryset.filter(filters)

		queryset = _annotate_payments_totals(queryset)
		return queryset.order_by('-created_at', '-number')

	def get_serializer_class(self):
		if self.request.method == 'POST':
			return SaleCreateSerializer
		return SaleListSerializer

	def get_serializer_context(self):
		context = super().get_serializer_context()
		context['business'] = getattr(self.request, 'business')
		return context

	@staticmethod
	def _parse_date(value: str | None):
		if not value:
			return None
		try:
			return datetime.fromisoformat(value).date()
		except ValueError:
			return None

	@staticmethod
	def _parse_uuid(value: str | None):
		if not value:
			return None
		try:
			return UUID(value)
		except (ValueError, AttributeError):
			return None


class SaleDetailView(generics.RetrieveAPIView):
	serializer_class = SaleDetailSerializer
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'view_sales'

	def get_queryset(self):
		business = getattr(self.request, 'business')
		return _annotate_payments_totals(
			Sale.objects.filter(business=business)
			.select_related('customer', 'invoice')
			.prefetch_related('items__product', 'payments')
		)


class SaleCancelView(APIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'cancel_sales'

	def post(self, request, pk: str):
		business = getattr(request, 'business')
		sale = get_object_or_404(Sale, pk=pk, business=business)
		serializer = SaleCancelSerializer(data=request.data, context={'sale': sale, 'user': request.user})
		serializer.is_valid(raise_exception=True)
		sale = serializer.save()
		return Response(SaleDetailSerializer(sale, context={'request': request}).data)


class SalesTodaySummaryView(APIView):
	# Agregado del tablero: además del módulo exige view_dashboard.
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission, HasDashboardAccess]
	required_permission = 'view_sales'

	def get(self, request):
		business = getattr(request, 'business')
		today = timezone.localdate()
		queryset = Sale.objects.filter(business=business, status=Sale.Status.COMPLETED, created_at__date=today)
		aggregates = queryset.aggregate(
			total_amount=Coalesce(Sum('total'), Decimal('0')),
			orders=Count('id'),
		)
		total_amount = aggregates['total_amount'] or Decimal('0')
		orders = aggregates['orders'] or 0
		average_ticket = (total_amount / orders) if orders else Decimal('0')
		return Response(
			{
				'total_amount': f"{total_amount:.2f}",
				'orders_count': orders,
				'average_ticket': f"{average_ticket:.2f}",
			}
		)


class SalesRecentView(APIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission]
	required_permission = 'view_sales'

	def get(self, request):
		business = getattr(request, 'business')
		limit = self._resolve_limit(request.query_params.get('limit'), default=5, maximum=20)
		queryset = (
			Sale.objects.filter(business=business)
			.select_related('customer')
			.order_by('-created_at', '-number')[:limit]
		)
		serializer = SaleTimelineSerializer(queryset, many=True)
		return Response(serializer.data)

	@staticmethod
	def _resolve_limit(raw_value: str | None, default: int, maximum: int) -> int:
		try:
			value = int(raw_value) if raw_value is not None else default
		except (TypeError, ValueError):
			value = default
		return max(1, min(value, maximum))


class SalesTopProductsView(APIView):
	# Agregado del tablero: además del módulo exige view_dashboard.
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasPermission, HasDashboardAccess]
	required_permission = 'view_sales'

	def get(self, request):
		business = getattr(request, 'business')
		limit = SalesRecentView._resolve_limit(request.query_params.get('limit'), default=5, maximum=25)
		window_days = self._resolve_range_days(request.query_params.get('range'))
		since = timezone.now() - timedelta(days=window_days)
		items = (
			SaleItem.objects.filter(
				sale__business=business,
				sale__status=Sale.Status.COMPLETED,
				sale__created_at__gte=since,
			)
			.values('product_id', 'product_name_snapshot')
			.annotate(
				total_qty=Coalesce(Sum('quantity'), Decimal('0')),
				total_sales=Coalesce(Sum('line_total'), Decimal('0')),
			)
			.order_by('-total_qty', '-total_sales')[:limit]
		)
		response = [
			{
				'product_id': str(item['product_id']) if item['product_id'] else None,
				'name': item['product_name_snapshot'],
				'total_qty': f"{Decimal(item['total_qty']):.2f}",
				'total_sales': f"{Decimal(item['total_sales']):.2f}",
			}
			for item in items
		]
		return Response({'range_days': window_days, 'items': response})

	@staticmethod
	def _resolve_range_days(raw_value: str | None) -> int:
		if not raw_value:
			return 7
		value = raw_value.lower().strip()
		if value.endswith('d'):
			number = value[:-1]
		else:
			number = value
		try:
			days = int(number)
		except ValueError:
			days = 7
		return max(1, min(days, 90))

logger = logging.getLogger(__name__)


class _OrderTransitionRejected(Exception):
    """Transición de pedido incompatible con el estado bloqueado; no modifica stock."""


class _OrderDeliveryStockShortage(Exception):
    """Un renglón de la entrega no pudo descontar stock; la entrega se revierte completa."""

    def __init__(self, item, *, detail=None):
        super().__init__(item.name_snapshot)
        self.item_id = item.pk
        self.item_name = item.name_snapshot
        # Datos del saldo bloqueado (stock_shortage_payload) cuando el rechazo
        # sale de la verificación de disponibilidad.
        self.detail = detail or {}


class _OrderReservationShortage(Exception):
    """Una reserva nueva supera lo disponible; la confirmación se revierte completa."""

    def __init__(self, *, message, detail):
        super().__init__(message)
        self.message = message
        self.detail = detail


class _OrderPriceNeedsReview(Exception):
    """Renglones en 0 heredados de un precio pendiente: el borrador necesita revisión."""

    def __init__(self, item_ids):
        super().__init__(','.join(item_ids))
        self.item_ids = item_ids


class _OrderProductNotSellable(Exception):
    """IMP-1: un borrador se confirma solo con productos vendibles hoy."""

    def __init__(self, *, product, reason):
        super().__init__(reason)
        self.product_id = str(product.pk)
        self.reason = reason


def _quantities_by_product(items, quantity_of):
    """{product_id: (product, primer renglón, suma)} para renglones con producto.

    Varias líneas del mismo producto comparten un único saldo: se evalúan
    juntas contra el disponible bloqueado.
    """
    grouped = {}
    for item in items:
        if item.product is None:
            continue
        key = str(item.product_id)
        product, first_item, total = grouped.get(key, (item.product, item, Decimal('0')))
        grouped[key] = (product, first_item, total + Decimal(quantity_of(item)))
    return grouped


# Transiciones de sales.Order por acción (PR3.3). CANCELLED y DELIVERED son
# terminales: no figuran como origen de ninguna acción que avance el circuito.
MARK_IN_PREPARATION_FROM = frozenset({Order.Status.CONFIRMED})
MARK_READY_FROM = frozenset({Order.Status.CONFIRMED, Order.Status.IN_PREPARATION})
DELIVER_FROM = frozenset({
    Order.Status.CONFIRMED,
    Order.Status.IN_PREPARATION,
    Order.Status.READY_FOR_DELIVERY,
})


class OrderViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated, HasBusinessMembership, HasEntitlement, HasPermission]

    @property
    def required_entitlement(self):
        # Cobrar crea un movimiento en la caja abierta: exige el módulo de caja
        # del plan, igual que las vistas de caja. El resto de las acciones no.
        return 'gestion.cash' if getattr(self, 'action', None) == 'add_payment' else None
    permission_map = {
        'GET': 'view_orders',
        'POST': 'create_orders',
        'PUT': 'edit_orders',
        'PATCH': 'edit_orders',
        'DELETE': 'delete_orders',
    }
    
    pagination_class = SalesPagination
    serializer_class = OrderSerializer

    def get_queryset(self):
        business = getattr(self.request, 'business')
        return Order.objects.filter(business=business).order_by('-created_at')

    def get_serializer_class(self):
        if self.action == 'create':
            return OrderCreateSerializer
        if self.action == 'list':
            return OrderListSerializer
        return OrderSerializer

    def create(self, request, *args, **kwargs):
        # OrderCreateSerializer solo valida la entrada (items write_only, sin id
        # ni importes). La respuesta es el pedido creado con el mismo contrato
        # que GET /sales/orders/{id}/: la web navega al detalle con su id.
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        order = serializer.save()
        # Releer: order_date (DateField con default=timezone.now) queda en memoria
        # como datetime; la fila guardada tiene la fecha local, igual que el GET.
        order.refresh_from_db()
        data = OrderSerializer(order, context=self.get_serializer_context()).data
        return Response(data, status=status.HTTP_201_CREATED, headers=self.get_success_headers(data))

    def _lock_order(self):
        """Pedido persistido bloqueado. Debe llamarse dentro de transaction.atomic.

        get_object() conserva el alcance por negocio y el 404; el estado que
        decide la transición se lee recién de la fila bloqueada, nunca de una
        instancia obtenida antes del lock.
        """
        order = self.get_object()
        return Order.objects.select_for_update().get(pk=order.pk)

    @action(detail=True, methods=['post'], permission_map={'POST': 'confirm_orders'})
    def confirm(self, request, pk=None):
        # Lock: Order → (Business si falta la ubicación principal) → saldos
        # en orden global. Cualquier fallo revierte todas las reservas de
        # esta confirmación; la respuesta de negocio se arma fuera del
        # bloque atómico.
        try:
            with transaction.atomic():
                order = self._lock_order()
                if order.status not in (Order.Status.DRAFT, Order.Status.PENDING_CONFIRMATION):
                    raise _OrderTransitionRejected('Solo pedidos en borrador o pendientes se pueden confirmar')

                items = list(order.items.select_related('product'))
                # IMP-1: confirmar es el momento en que el borrador se vuelve
                # compromiso (reserva stock). Se revalida que cada producto
                # siga siendo vendible: un borrador anterior con un producto
                # que hoy está inactivo o con precio pendiente no se confirma.
                # Lo ya confirmado (entregar, cobrar, cancelar) no se revalida.
                for item in items:
                    if item.product is not None:
                        reason = product_not_sellable_reason(item.product)
                        if reason:
                            raise _OrderProductNotSellable(product=item.product, reason=reason)
                # Un renglón en 0 que heredó el 0 de un precio pendiente no es
                # un precio acordado: se informa para revisión, sin reemplazarlo.
                # Solo pasa si el usuario lo acepta explícitamente.
                accepted = parse_accepted_item_ids(getattr(request, 'data', {}).get('accept_zero_price_item_ids'))
                needs_review = [
                    str(item.pk) for item in items
                    if zero_price_line_needs_review(item.product, item.unit_price, item.created_at)
                ]
                not_accepted = [item_id for item_id in needs_review if item_id not in accepted]
                if not_accepted:
                    raise _OrderPriceNeedsReview(not_accepted)
                accepted_zero = [item_id for item_id in needs_review if item_id in accepted]
                lock_stock_records(order.business, [(item.product, None) for item in items if item.product is not None])

                # Toda reserva nueva exige disponible (físico − reservado) en
                # el saldo bloqueado, aun con allow_sell_without_stock: una
                # reserva sin respaldo no protege nada. Un renglón que ya
                # tuviera reserva (datos previos) solo pide la diferencia.
                needed = _quantities_by_product(
                    items, lambda item: max(item.quantity - item.reserved_quantity, Decimal('0')),
                )
                for product, _first_item, requested in needed.values():
                    if requested <= 0:
                        continue
                    stock = ensure_stock_record(order.business, product)
                    if requested > available_stock_quantity(stock):
                        message = stock_shortage_message(
                            sellable=sellable_stock_quantity(stock),
                            location_name=stock.location.name,
                            product_name=product.name,
                        )
                        raise _OrderReservationShortage(
                            message=f'No hay stock disponible para reservar. {message} No se aplicó ningún cambio.',
                            detail=stock_shortage_payload(product=product, stock=stock, requested=requested),
                        )

                for item in items:
                    if item.product is not None:
                        delta = item.quantity - item.reserved_quantity
                        if delta > 0:
                            reserve_stock(order.business, item.product, delta)
                        elif delta < 0:
                            release_stock(order.business, item.product, -delta)
                    else:
                        # Renglón cuyo producto se eliminó (SET_NULL): mismo
                        # camino que antes del bloque A (falla y revierte la
                        # confirmación). Fuera de alcance de este bloque.
                        reserve_stock(order.business, item.product, item.quantity)
                    item.reserved_quantity = item.quantity
                    item.save(update_fields=['reserved_quantity'])

                from_status = order.status
                order.status = Order.Status.CONFIRMED
                order.save(update_fields=['status'])
                OrderHistory.objects.create(
                    order=order, action='confirmed', user=request.user,
                    from_status=from_status, to_status=Order.Status.CONFIRMED,
                    payload={'accepted_zero_price_item_ids': accepted_zero} if accepted_zero else {},
                )
        except _OrderTransitionRejected as e:
            return Response({'error': str(e)}, status=400)
        except _OrderReservationShortage as e:
            return Response({'error': e.message, 'code': 'OUT_OF_STOCK', **e.detail}, status=400)
        except _OrderPriceNeedsReview as e:
            return Response(
                {
                    'error': (
                        'Hay renglones en $0 cargados cuando el precio del producto estaba pendiente. '
                        'Revisalos: el pedido no se confirmó y el precio no se reemplazó.'
                    ),
                    'code': ORDER_PRICE_NEEDS_REVIEW,
                    'item_ids': e.item_ids,
                },
                status=400,
            )
        except _OrderProductNotSellable as e:
            return Response(
                {'error': f'{e.reason} No se confirmó el pedido.', 'code': PRODUCT_NOT_SELLABLE, 'product_id': e.product_id},
                status=400,
            )
        except DjangoValidationError as e:
            return Response({'error': ' '.join(e.messages)}, status=400)
        except (Http404, APIException):
            raise
        except Exception:
            logger.exception('No se pudo confirmar el pedido %s', pk)
            return Response({'error': 'No pudimos reservar el stock del pedido. No se aplicó ningún cambio.'}, status=400)
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=['post'], permission_map={'POST': 'cancel_orders'})
    def cancel(self, request, pk=None):
        try:
            with transaction.atomic():
                order = self._lock_order()
                if order.status == Order.Status.CANCELLED:
                    return Response(OrderSerializer(order).data)
                if order.status == Order.Status.DELIVERED:
                    # El stock ya salió: cancelar no lo devuelve ni hay
                    # reservas que liberar.
                    raise _OrderTransitionRejected('No se puede cancelar un pedido entregado')

                items = list(order.items.select_related('product'))
                lock_stock_records(
                    order.business,
                    [(item.product, None) for item in items if item.product is not None and item.reserved_quantity > 0],
                )

                for item in items:
                    if item.reserved_quantity > 0:
                        release_stock(order.business, item.product, item.reserved_quantity)
                        item.reserved_quantity = 0
                        item.save(update_fields=['reserved_quantity'])

                from_status = order.status
                order.status = Order.Status.CANCELLED
                order.deleted_at = timezone.now()
                order.save(update_fields=['status', 'deleted_at'])
                OrderHistory.objects.create(
                    order=order, action='cancelled', user=request.user,
                    from_status=from_status, to_status=Order.Status.CANCELLED,
                )
        except _OrderTransitionRejected as e:
            return Response({'error': str(e)}, status=400)
        return Response(OrderSerializer(order).data)

    def _advance_status(self, request, *, allowed_from, to_status, history_action, rejection):
        """Avance de etapa sin efectos de stock (preparación / listo).

        La decisión se toma sobre la fila bloqueada. Un reintento idéntico
        (el pedido ya está en `to_status`) responde 200 con el pedido actual
        y no registra historial: no hubo cambio. Los estados terminales
        nunca están en `allowed_from`.
        """
        try:
            with transaction.atomic():
                order = self._lock_order()
                if order.status == to_status:
                    return Response(OrderSerializer(order).data)
                if order.status not in allowed_from:
                    raise _OrderTransitionRejected(rejection)
                from_status = order.status
                order.status = to_status
                order.save(update_fields=['status'])
                OrderHistory.objects.create(
                    order=order, action=history_action, user=request.user,
                    from_status=from_status, to_status=to_status,
                )
        except _OrderTransitionRejected as e:
            return Response({'error': str(e)}, status=400)
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=['post'], permission_map={'POST': 'change_order_status'})
    def mark_in_preparation(self, request, pk=None):
        return self._advance_status(
            request,
            allowed_from=MARK_IN_PREPARATION_FROM,
            to_status=Order.Status.IN_PREPARATION,
            history_action='in_preparation',
            rejection='Debe estar confirmado',
        )

    @action(detail=True, methods=['post'], permission_map={'POST': 'change_order_status'})
    def mark_ready(self, request, pk=None):
        return self._advance_status(
            request,
            allowed_from=MARK_READY_FROM,
            to_status=Order.Status.READY_FOR_DELIVERY,
            history_action='ready',
            rejection='Debe estar confirmado o en preparación',
        )

    @action(detail=True, methods=['post'], permission_map={'POST': 'deliver_orders'})
    def deliver(self, request, pk=None):
        # La respuesta de error se arma fuera del bloque atómico: para
        # entonces la transacción ya revirtió liberaciones y salidas de los
        # renglones anteriores.
        try:
            with transaction.atomic():
                order = self._lock_order()
                if order.status == Order.Status.DELIVERED:
                    return Response(OrderSerializer(order).data)
                if order.status == Order.Status.CANCELLED:
                    raise _OrderTransitionRejected('No se puede entregar un pedido cancelado')
                if order.status not in DELIVER_FROM:
                    raise _OrderTransitionRejected('Debe estar confirmado')
                self._deliver_locked(order, request)
        except _OrderTransitionRejected as e:
            return Response({'error': str(e)}, status=400)
        except _OrderDeliveryStockShortage as e:
            return Response({
                'error': f'No hay stock suficiente para entregar "{e.item_name}". No se aplicó ningún cambio.',
                'code': 'insufficient_stock',
                'item_id': str(e.item_id),
                **e.detail,
            }, status=400)
        except DjangoValidationError as e:
            return Response({'error': ' '.join(e.messages)}, status=400)
        except (Http404, APIException):
            raise
        except Exception:
            logger.exception('No se pudo entregar el pedido %s', pk)
            return Response({'error': 'No pudimos registrar la entrega del pedido. No se aplicó ningún cambio.'}, status=400)
        return Response(OrderSerializer(order).data)

    def _deliver_locked(self, order, request):
        # Lock: Order (ya tomado) → saldos en orden global.
        items = list(order.items.select_related('product'))
        # Liberación de reserva y salida comparten saldo por renglón: se
        # bloquean todos en el orden global antes de tocar el primero.
        lock_stock_records(order.business, [(item.product, None) for item in items if item.product is not None])

        # 1) El pedido libera SOLO su propia reserva (renglón por renglón).
        for item in items:
            if item.reserved_quantity > 0:
                release_stock(order.business, item.product, item.reserved_quantity)
                item.reserved_quantity = 0

        # 2) Con su reserva liberada, lo que queda reservado en el saldo es de
        #    otros pedidos: la entrega solo puede usar físico − esas reservas.
        #    Así consume su propia reserva y, si tenía reserva parcial o nula
        #    (datos previos), completa con unidades libres, nunca con las
        #    reservadas por otro pedido. Renglones del mismo producto se
        #    suman contra un único saldo.
        for product, first_item, requested in _quantities_by_product(items, lambda item: item.quantity).values():
            stock = ensure_stock_record(order.business, product)
            if requested > available_stock_quantity(stock):
                raise _OrderDeliveryStockShortage(
                    first_item,
                    detail=stock_shortage_payload(product=product, stock=stock, requested=requested),
                )

        # 3) Salidas. Cualquier fallo revierte liberaciones, salidas y estado.
        for item in items:
            # Stock movement OUT
            try:
                register_stock_movement(
                    business=order.business,
                    product=item.product,
                    movement_type=StockMovement.MovementType.OUT,
                    quantity=item.quantity,
                    note=f"Entrega Pedido {order.number}",
                    created_by=request.user,
                    reason='order_delivery'
                )
            except DjangoValidationError as exc:
                if INSUFFICIENT_STOCK_MESSAGE not in exc.messages:
                    raise
                # Error de negocio esperado: se propaga para que atomic
                # revierta los renglones anteriores y la vista responda 400.
                raise _OrderDeliveryStockShortage(item) from exc
            item.delivered_quantity = item.quantity
            item.save(update_fields=['delivered_quantity', 'reserved_quantity'])

        from_status = order.status
        order.status = Order.Status.DELIVERED
        order.save(update_fields=['status'])
        OrderHistory.objects.create(
            order=order, action='delivered', user=request.user,
            from_status=from_status, to_status=Order.Status.DELIVERED,
        )

    @staticmethod
    def _same_payment_attempt(history, order, data):
        """¿El reenvío es el mismo cobro ya registrado? Compara contra el pago real."""
        if history.order_id != order.pk:
            return False
        payment = OrderPayment.objects.filter(pk=(history.payload or {}).get('payment_id'), order=order).first()
        if payment is None:
            return False
        try:
            amount = Decimal(str(data.get('amount', '')))
        except (InvalidOperation, ValueError, TypeError):
            return False
        if not amount.is_finite() or amount != payment.amount:
            return False
        return data.get('method', 'cash') == payment.payment_method

    @action(detail=True, methods=['post'], permission_map={'POST': 'manage_cash'})
    @transaction.atomic
    def add_payment(self, request, pk=None):
        """Cobro de un pedido: registra el pago y su ingreso en la caja abierta.

        Autorización: `manage_cash` (el mismo permiso que abrir caja, cobrar
        ventas y registrar movimientos) y el módulo de caja del plan. Un
        vendedor sin caja recibe 403.

        Idempotencia: cada intento lleva un header Idempotency-Key.
        - Dónde se guarda: en la base, en OrderHistory.payload del pedido
          (acción 'payment': idempotency_key, payment_id, amount, method), en la
          misma transacción que el pago. No hay estado en memoria ni en caché:
          un reenvío tras reiniciar la API encuentra la clave igual.
        - Alcance: la clave es única por negocio. Reusada con el mismo pedido,
          importe y método devuelve el pedido actual sin registrar otro pago
          (doble clic, reintento o reenvío). Con otro pedido, importe o método
          responde 409 idempotency_key_reused sin escribir nada.
        - Concurrencia: el pedido se bloquea (select_for_update) y, en
          PostgreSQL, la clave también (advisory lock de la transacción), así
          dos pedidos distintos con la misma clave no pasan a la vez.
        - Autorización: la respuesta repetida pasa por los mismos controles
          (membresía activa, manage_cash, módulo de caja, pedido del negocio).

        Saldo: un importe mayor al saldo pendiente se rechaza (400
        amount_exceeds_balance) sin registrar pago, movimiento ni historial.
        El saldo se calcula como total - total_paid de la fila bloqueada, así
        dos cobros simultáneos no pueden sumar más que el total. Un reenvío de
        una clave ya registrada se responde antes de esta validación y devuelve
        el resultado anterior aunque el pedido ya esté pagado.
        """
        key = (request.headers.get('Idempotency-Key') or '').strip()
        if not key or len(key) > 100:
            return Response(
                {'error': 'Falta el identificador del cobro (Idempotency-Key).', 'code': 'idempotency_key_required'},
                status=400,
            )

        order = self._lock_order()
        context = self.get_serializer_context()
        if connection.vendor == 'postgresql':
            with connection.cursor() as cursor:
                cursor.execute(
                    'SELECT pg_advisory_xact_lock(hashtext(%s))',
                    [f'order-payment:{order.business_id}:{key}'],
                )
        previous = (
            OrderHistory.objects
            .filter(order__business=order.business, action='payment', payload__idempotency_key=key)
            .order_by('created_at')
            .first()
        )
        if previous is not None:
            if not self._same_payment_attempt(previous, order, request.data):
                return Response(
                    {
                        'error': 'Esta clave de cobro ya se usó con otro pedido, importe o método.',
                        'code': 'idempotency_key_reused',
                    },
                    status=409,
                )
            response = Response(OrderSerializer(order, context=context).data)
            response['Idempotent-Replayed'] = 'true'
            return response

        try:
            amount = Decimal(str(request.data.get('amount', 0)))
        except (InvalidOperation, ValueError, TypeError):
            return Response({'error': 'Monto inválido'}, status=400)
        method = request.data.get('method', 'cash')
        notes = request.data.get('notes', '')

        if not amount.is_finite() or amount <= 0:
             return Response({'error': 'Monto inválido'}, status=400)
        if method not in Payment.Method.values or is_unavailable_for_new_payment(method):
            return Response({'error': 'Método de pago inválido', 'code': 'invalid_payment_method'}, status=400)
        if order.status == Order.Status.CANCELLED:
            return Response({'error': 'No se puede cobrar un pedido cancelado', 'code': 'order_cancelled'}, status=400)
        if order.payment_status == Order.PaymentStatus.PAID or order.pending_balance <= 0:
            return Response({'error': 'El pedido ya está pago', 'code': 'order_already_paid'}, status=400)
        remaining = order.total - order.total_paid
        if amount > remaining:
            return Response(
                {
                    'error': f'El importe ${amount:.2f} supera el saldo pendiente ${remaining:.2f}.',
                    'code': 'amount_exceeds_balance',
                    'pending_balance': str(remaining),
                },
                status=400,
            )

        # Find open session
        session = CashSession.objects.filter(
            business=order.business,
            status='open'
        ).order_by('-opened_at').first()

        if not session:
             return Response({'error': 'No hay sesión de caja abierta'}, status=400)

        # Create movement linked to session
        movement = CashMovement.objects.create(
            business=order.business,
            session=session,
            movement_type='in',
            category='deposit',
            method=method,
            amount=amount,
            note=f"Cobro Pedido {order.number} - {notes}",
            created_by=request.user
        )

        op = OrderPayment.objects.create(
            order=order,
            amount=amount,
            payment_method=method,
            notes=notes,
            created_by=request.user,
            cash_movement=movement
        )

        # Update totals (cálculo sin cambios)
        order.total_paid += amount
        order.pending_balance = order.total - order.total_paid
        if order.pending_balance <= 0:
            order.payment_status = Order.PaymentStatus.PAID
            order.pending_balance = 0
        elif order.total_paid > 0:
             order.payment_status = Order.PaymentStatus.PARTIAL

        order.save(update_fields=['total_paid', 'pending_balance', 'payment_status'])
        OrderHistory.objects.create(
            order=order, action='payment', user=request.user, to_status=order.status,
            payload={'amount': str(amount), 'method': method, 'idempotency_key': key, 'payment_id': str(op.pk)},
        )
        return Response(OrderSerializer(order, context=context).data)
