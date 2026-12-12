from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any, List, Optional
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework import serializers

from apps.business.models import CommercialSettings
from apps.cash.models import CashSession, Payment
from apps.cash.payment_rules import UNAVAILABLE_CODE, UNAVAILABLE_MESSAGE, is_unavailable_for_new_payment
from apps.catalog.models import Product
from apps.catalog.sellability import PRODUCT_NOT_SELLABLE, product_not_sellable_reason
from apps.customers.models import Customer
from apps.customers.serializers import CustomerSummarySerializer
from apps.inventory.models import ProductStock, StockMovement
from apps.inventory.services import (
  available_stock_quantity,
  ensure_stock_record,
  lock_stock_records,
  register_stock_movement,
  sellable_stock_quantity,
  stock_shortage_message,
  stock_shortage_payload,
)
from apps.invoices.models import Invoice
from .models import Sale, SaleItem, Order, OrderItem, OrderPayment, OrderHistory, Quote
from .numbering import next_sale_number

# Misma representación que los DecimalField de dinero de estos serializers
# (`total`, `subtotal`, `discount`): texto con dos decimales.
_MONEY_REPRESENTATION = serializers.DecimalField(max_digits=12, decimal_places=2)


def _money_text(value: Decimal) -> str:
  return _MONEY_REPRESENTATION.to_representation(value)


class SaleItemSerializer(serializers.ModelSerializer):
  product_id = serializers.SerializerMethodField()
  product_name = serializers.CharField(source='product_name_snapshot', read_only=True)

  class Meta:
    model = SaleItem
    fields = ['id', 'product_id', 'product_name', 'quantity', 'unit_price', 'line_total']
    read_only_fields = fields

  def get_product_id(self, obj: SaleItem):
    return getattr(obj.product, 'id', None)


class SalePaymentSerializer(serializers.ModelSerializer):
  method_label = serializers.CharField(source='get_method_display', read_only=True)

  class Meta:
    model = Payment
    fields = ['id', 'method', 'method_label', 'amount', 'reference', 'created_at']
    read_only_fields = fields


class SaleTimelineSerializer(serializers.ModelSerializer):
	customer_name = serializers.SerializerMethodField()

	class Meta:
		model = Sale
		fields = ['id', 'number', 'status', 'payment_method', 'total', 'created_at', 'customer_name']
		read_only_fields = fields

	def get_customer_name(self, obj: Sale):  # noqa: D401
		"""Return customer name for timeline cards."""
		return getattr(obj.customer, 'name', None)


class SaleListSerializer(serializers.ModelSerializer):
  status_label = serializers.CharField(source='get_status_display', read_only=True)
  payment_method_label = serializers.CharField(source='get_payment_method_display', read_only=True)
  customer_name = serializers.SerializerMethodField()
  items_count = serializers.SerializerMethodField()
  invoice = serializers.SerializerMethodField()
  customer = CustomerSummarySerializer(read_only=True)
  paid_total = serializers.SerializerMethodField()
  balance = serializers.SerializerMethodField()

  class Meta:
    model = Sale
    fields = [
      'id',
      'number',
      'status',
      'status_label',
      'payment_method',
      'payment_method_label',
      'customer_id',
      'customer_name',
      'customer',
      'cash_session_id',
      'subtotal',
      'discount',
      'total',
      'notes',
      'created_at',
      'items_count',
      'invoice',
      'paid_total',
      'balance',
    ]
    read_only_fields = fields

  def get_customer_name(self, obj: Sale) -> Optional[str]:
    return getattr(obj.customer, 'name', None)

  def get_items_count(self, obj: Sale) -> int:
    annotated = getattr(obj, 'items_count', None)
    if annotated is not None:
      return int(annotated)
    return obj.items.count()

  def get_invoice(self, obj: Sale):
    try:
      invoice = obj.invoice
    except Invoice.DoesNotExist:
      return None
    if invoice is None:
      return None
    return {
      'id': str(invoice.id),
      'full_number': invoice.full_number,
      'status': invoice.status,
    }

  def _paid_total_amount(self, obj: Sale) -> Decimal:
    total = getattr(obj, 'payments_total', None)
    if total is not None:
      return Decimal(total)
    aggregate = obj.payments.aggregate(total=Sum('amount'))
    return aggregate.get('total') or Decimal('0')

  # Mismo contrato que `total`: texto con dos decimales, también "0.00". Un
  # Decimal devuelto por un SerializerMethodField sale como número JSON (1200.0).
  def get_paid_total(self, obj: Sale) -> str:
    return _money_text(self._paid_total_amount(obj))

  def get_balance(self, obj: Sale) -> str:
    total = obj.total or Decimal('0')
    balance = total - self._paid_total_amount(obj)
    return _money_text(balance if balance > 0 else Decimal('0'))


class SaleDetailSerializer(SaleListSerializer):
  items = SaleItemSerializer(many=True, read_only=True)
  payments = SalePaymentSerializer(many=True, read_only=True)
  # T2: si el cobro quedó registrado en Tesorería por línea, o por qué no.
  treasury_status = serializers.SerializerMethodField()
  treasury_detail = serializers.SerializerMethodField()

  class Meta(SaleListSerializer.Meta):
    fields = SaleListSerializer.Meta.fields + ['items', 'payments', 'treasury_status', 'treasury_detail']

  def _treasury(self, obj: Sale) -> dict:
    cache = getattr(self, '_treasury_cache', None)
    if cache is None or cache[0] != obj.pk:
      from apps.treasury.sale_postings import sale_treasury_status
      cache = (obj.pk, sale_treasury_status(obj))
      self._treasury_cache = cache
    return cache[1]

  def get_treasury_status(self, obj: Sale) -> str:
    return self._treasury(obj)['status']

  def get_treasury_detail(self, obj: Sale) -> str:
    return self._treasury(obj)['detail']


class SalePaymentLineInputSerializer(serializers.Serializer):
  """Validates a single payment line in a split-payment sale."""
  method = serializers.ChoiceField(choices=Payment.Method.choices)
  amount = serializers.DecimalField(max_digits=12, decimal_places=2)
  reference = serializers.CharField(required=False, allow_blank=True, max_length=128, default='')

  def validate_amount(self, value: Decimal) -> Decimal:
    if value <= 0:
      raise serializers.ValidationError('El monto del pago debe ser mayor a cero.')
    return value


class SaleCreateItemSerializer(serializers.Serializer):
  product_id = serializers.UUIDField()
  quantity = serializers.DecimalField(max_digits=12, decimal_places=2)
  unit_price = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)

  def validate_quantity(self, value: Decimal) -> Decimal:
    if value <= 0:
      raise serializers.ValidationError('La cantidad debe ser mayor a cero.')
    return value

  def validate_unit_price(self, value: Decimal) -> Decimal:
    settings = self.context.get('commercial_settings')
    allow_negative = getattr(settings, 'allow_negative_price_or_discount', False) if settings is not None else False
    if not allow_negative and value < 0:
      raise serializers.ValidationError('El precio debe ser mayor o igual a cero.')
    return value


class SaleCreateSerializer(serializers.Serializer):
  def __init__(self, *args, **kwargs):
    super().__init__(*args, **kwargs)
    self._commercial_settings = None
    business = self.context.get('business')
    if business is not None:
      self._commercial_settings = CommercialSettings.objects.for_business(business)
      self.context['commercial_settings'] = self._commercial_settings

  customer_id = serializers.UUIDField(required=False, allow_null=True)
  payment_method = serializers.ChoiceField(choices=Sale.PaymentMethod.choices, default=Sale.PaymentMethod.CASH, required=False)
  discount = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, default=Decimal('0'))
  notes = serializers.CharField(required=False, allow_blank=True)
  items = SaleCreateItemSerializer(many=True)
  cash_session_id = serializers.UUIDField(required=False, allow_null=True)
  payments = SalePaymentLineInputSerializer(many=True, required=False)

  def _get_settings(self) -> CommercialSettings:
    if self._commercial_settings is not None:
      return self._commercial_settings
    business = self.context.get('business')
    if business is None:
      raise serializers.ValidationError('No encontramos el negocio actual.')
    self._commercial_settings = CommercialSettings.objects.for_business(business)
    self.context['commercial_settings'] = self._commercial_settings
    return self._commercial_settings

  def _build_error(self, code: str, message: str, **extra):
    payload = {'code': code, 'message': message}
    payload.update({key: value for key, value in extra.items()})
    return serializers.ValidationError({'error': payload})

  def _out_of_stock_error(self, *, product: Product, stock: ProductStock, requested: Decimal):
    return self._build_error(
      'OUT_OF_STOCK',
      stock_shortage_message(
        sellable=sellable_stock_quantity(stock),
        location_name=stock.location.name,
        product_name=product.name,
      ),
      **stock_shortage_payload(product=product, stock=stock, requested=requested),
    )

  def validate_customer_id(self, value: Optional[UUID]):
    if value is None:
      return value
    business = self.context['business']
    try:
      customer = Customer.objects.get(pk=value, business=business)
    except Customer.DoesNotExist as exc:
      raise serializers.ValidationError('Cliente no encontrado en este negocio.') from exc
    self.context['customer'] = customer
    return value

  def validate_discount(self, value: Decimal) -> Decimal:
    settings = self._get_settings()
    if value < 0 and not settings.allow_negative_price_or_discount:
      raise serializers.ValidationError('El descuento no puede ser negativo.')
    return value

  def validate_items(self, value: List[dict]) -> List[dict]:
    if not value:
      raise serializers.ValidationError('Agregá al menos un producto a la venta.')
    return value

  def validate_payments(self, value: Optional[List[dict]]) -> Optional[List[dict]]:
    if value is None:
      return value
    if len(value) == 0:
      raise serializers.ValidationError('Debés enviar al menos una línea de pago.')
    return value

  def validate_cash_session_id(self, value: Optional[UUID]):
    if value is None:
      return value
    business = self.context['business']
    try:
      session = CashSession.objects.get(pk=value, business=business)
    except CashSession.DoesNotExist as exc:
      raise serializers.ValidationError('La sesión de caja no existe en este negocio.') from exc
    if session.status != CashSession.Status.OPEN:
      raise serializers.ValidationError('Esta sesión de caja ya está cerrada.')
    self.context['cash_session'] = session
    return value

  def validate(self, attrs):
    attrs = super().validate(attrs)
    # CAJA-1: una venta nueva no se salda con «Cuenta corriente» mientras no
    # exista su circuito (deuda del cliente). Cubre POS, Gestión y la
    # sincronización offline; los reintentos del POS se reconocen antes
    # (`pos_views`, `client_order_id`) y siguen devolviendo la venta existente.
    for line in attrs.get('payments') or []:
      if is_unavailable_for_new_payment(line.get('method')):
        raise self._build_error(UNAVAILABLE_CODE, UNAVAILABLE_MESSAGE, field='payments', method=line['method'])
    settings = self._get_settings()
    if settings.require_customer_for_sales and self.context.get('customer') is None:
      raise self._build_error('CUSTOMER_REQUIRED', 'Debes seleccionar un cliente para registrar la venta.')
    if settings.block_sales_if_no_open_cash_session and self.context.get('cash_session') is None:
      raise self._build_error('CASH_SESSION_REQUIRED', 'Necesitás abrir una sesión de caja para registrar la venta.')
    return attrs

  def _resolve_product(self, business, product_id: UUID) -> Product:
    try:
      product = Product.objects.get(pk=product_id, business=business)
    except Product.DoesNotExist as exc:
      raise serializers.ValidationError(f'Producto {product_id} no encontrado en este negocio.') from exc
    # IMP-1: solo productos activos con precio aprobado. Un reintento POS de
    # una venta ya registrada se reconoce antes de llegar acá.
    reason = product_not_sellable_reason(product)
    if reason:
      raise self._build_error(PRODUCT_NOT_SELLABLE, reason, product_id=str(product.id))
    return product

  @transaction.atomic
  def create(self, validated_data):
    business = self.context['business']
    request = self.context.get('request')
    user = getattr(request, 'user', None)
    customer = self.context.get('customer')
    cash_session = self.context.get('cash_session')
    settings = self._get_settings()
    allow_without_stock = settings.allow_sell_without_stock

    # Numeración serializada por negocio (primer lock de la venta; los saldos
    # se bloquean después en el orden global). Ver sales/numbering.py.
    sale = Sale.objects.create(
      business=business,
      customer=customer,
      number=next_sale_number(business),
      status=Sale.Status.COMPLETED,
      payment_method=validated_data.get('payment_method', Sale.PaymentMethod.CASH),
      notes=validated_data.get('notes', ''),
      created_by=user if getattr(user, 'is_authenticated', False) else None,
      cash_session=cash_session,
      client_order_id=validated_data.get('client_order_id'),
      # T2b: ingreso al cobrar, por línea de pago (en la venta o después en
      # Caja). Una venta sin cobrar no registra ingreso.
      treasury_circuit=Sale.TreasuryCircuit.PER_PAYMENT,
    )

    subtotal = Decimal('0')
    bulk_items: List[SaleItem] = []
    items_payload: List[dict[str, Any]] = validated_data['items']

    # Bloquear todos los saldos de la venta en el orden global de inventario
    # (stock_lock_key) antes de procesar los renglones en su orden comercial.
    # Sin esto, una venta B, A y un traslado A, B sobre Local principal se
    # bloquean en orden inverso y PostgreSQL aborta una por deadlock.
    products_by_id: dict[str, Product] = {}
    for payload in items_payload:
      key = str(payload['product_id'])
      if key not in products_by_id:
        products_by_id[key] = self._resolve_product(business, payload['product_id'])
    lock_stock_records(business, [(product, None) for product in products_by_id.values()])

    # Renglones repetidos del mismo producto se evalúan juntos contra el
    # disponible bloqueado: el rechazo informa el disponible real y el total
    # pedido, no el remanente después del primer renglón.
    if not allow_without_stock:
      requested_by_product: dict[str, Decimal] = {}
      for payload in items_payload:
        key = str(payload['product_id'])
        requested_by_product[key] = requested_by_product.get(key, Decimal('0')) + Decimal(payload['quantity'])
      for key, requested in requested_by_product.items():
        product = products_by_id[key]
        stock_record = ensure_stock_record(business, product)
        if requested > available_stock_quantity(stock_record):
          raise self._out_of_stock_error(product=product, stock=stock_record, requested=requested)

    for payload in items_payload:
      product = products_by_id[str(payload['product_id'])]
      quantity = Decimal(payload['quantity'])
      raw_unit_price = payload.get('unit_price')
      unit_price = Decimal(raw_unit_price) if raw_unit_price is not None else Decimal(product.price)
      line_total = (unit_price * quantity).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
      subtotal += line_total

      # Saldo ya bloqueado arriba; ensure_stock_record lo relee bajo el lock,
      # así un segundo renglón del mismo producto ve lo que descontó el
      # primero. La venta solo usa lo disponible (físico − reservado): no
      # toma unidades reservadas por pedidos, salvo allow_sell_without_stock.
      stock_record = ensure_stock_record(business, product)
      available_quantity = available_stock_quantity(stock_record)
      exceeds_available = quantity > available_quantity
      if exceeds_available and not allow_without_stock:
        raise self._out_of_stock_error(
          product=product,
          stock=stock_record,
          requested=quantity,
        )

      bulk_items.append(
        SaleItem(
          sale=sale,
          product=product,
          product_name_snapshot=product.name,
          quantity=quantity,
          unit_price=unit_price,
          line_total=line_total,
        )
      )

      movement_kwargs: dict[str, Any] = {}
      if exceeds_available and allow_without_stock:
        movement_kwargs = {
          'reason': 'SALE_ALLOW_NO_STOCK',
          'metadata': {
            'allowed_without_stock': True,
            'product_id': str(product.id),
            'available_stock': f"{available_quantity}",
            'physical_stock': f"{stock_record.quantity}",
            'reserved_stock': f"{stock_record.reserved_quantity}",
            'requested_qty': f"{quantity}",
          },
          'allow_negative_stock': True,
        }

      try:
        register_stock_movement(
          business=business,
          product=product,
          movement_type=StockMovement.MovementType.OUT,
          quantity=quantity,
          note=f'Venta #{sale.number}',
          created_by=user,
          **movement_kwargs,
        )
      except ValidationError as exc:
        message = exc.messages[0] if exc.messages else 'No pudimos actualizar el stock.'
        raise serializers.ValidationError({'items': [f'{product.name}: {message}']}) from exc

    discount_value = validated_data.get('discount')
    discount = Decimal(discount_value) if discount_value is not None else Decimal('0')
    if not settings.allow_negative_price_or_discount and discount > subtotal:
      raise serializers.ValidationError({'discount': 'El descuento no puede ser mayor al subtotal.'})
    total = subtotal - discount

    SaleItem.objects.bulk_create(bulk_items)
    sale.subtotal = subtotal
    sale.discount = discount
    sale.total = total
    sale.save(update_fields=['subtotal', 'discount', 'total', 'updated_at'])

    # ── Create Payment records (split payment) ──────────────────────────────
    payments_data = validated_data.get('payments')
    if payments_data:
      payments_sum = sum(Decimal(p['amount']) for p in payments_data)
      if payments_sum != total:
        raise serializers.ValidationError({
          'payments': f'La suma de pagos ({payments_sum}) no coincide con el total de la venta ({total}).'
        })
      # Determine primary payment method (largest amount) for backward-compat field
      primary_method = max(payments_data, key=lambda p: Decimal(p['amount']))['method']
      # Map Payment.Method choices to Sale.PaymentMethod choices
      METHOD_MAP = {
        'cash': Sale.PaymentMethod.CASH,
        'debit': Sale.PaymentMethod.CARD,
        'credit': Sale.PaymentMethod.CARD,
        'transfer': Sale.PaymentMethod.TRANSFER,
        'wallet': Sale.PaymentMethod.TRANSFER,
        'account': Sale.PaymentMethod.OTHER,
        'other': Sale.PaymentMethod.OTHER,
      }
      sale.payment_method = METHOD_MAP.get(primary_method, Sale.PaymentMethod.OTHER)
      sale.save(update_fields=['payment_method', 'updated_at'])

      bulk_payments = []
      for p in payments_data:
        bulk_payments.append(Payment(
          business=business,
          sale=sale,
          session=cash_session,
          method=p['method'],
          amount=Decimal(p['amount']),
          reference=p.get('reference', ''),
          created_by=user if getattr(user, 'is_authenticated', False) else None,
        ))
      Payment.objects.bulk_create(bulk_payments)
      # Misma transacción que la venta: si falla, no queda ni la venta ni una
      # distribución parcial.
      from apps.treasury.sale_postings import post_sale_payments
      post_sale_payments(sale)

    return sale

  def to_representation(self, instance):
    return SaleDetailSerializer(instance, context=self.context).data


class SaleCancelSerializer(serializers.Serializer):
  reason = serializers.CharField(required=False, allow_blank=True)

  @transaction.atomic
  def save(self, **kwargs):
    # Lock: Sale → saldos en orden global. El estado se decide sobre la fila
    # bloqueada: una segunda anulación espera a la primera, ve CANCELLED y
    # devuelve la venta sin repetir la reversa.
    sale: Sale = Sale.objects.select_for_update().get(pk=self.context['sale'].pk)
    self.context['sale'] = sale
    if sale.status == Sale.Status.CANCELLED:
      return sale

    # §13.1.3: con comprobante fiscal enviado, emitido o sin resolver no se
    # anula; un borrador se descarta en esta misma transacción.
    from apps.fiscal.sale_guard import SaleFiscallyLocked, guard_sale_change
    try:
      guard_sale_change(sale, action='cancel')
    except SaleFiscallyLocked as exc:
      raise serializers.ValidationError({'detail': exc.messages[0]}, code='sale_fiscally_locked') from exc

    user = self.context.get('user')
    reason = (self.validated_data.get('reason') or '').strip()

    items = [item for item in sale.items.select_related('product') if item.product is not None]
    # Saldos de la reversa en el orden global (stock_lock_key) antes de la
    # primera escritura; los renglones se procesan después en su orden.
    lock_stock_records(sale.business, [(item.product, None) for item in items])

    for item in items:
      register_stock_movement(
        business=sale.business,
        product=item.product,
        movement_type=StockMovement.MovementType.IN,
        quantity=item.quantity,
        note=f'Reversa venta #{sale.number}',
        created_by=user,
      )

    sale.status = Sale.Status.CANCELLED
    sale.cancelled_at = timezone.now()
    if getattr(user, 'is_authenticated', False):
      sale.cancelled_by = user

    note_updated = False
    if reason:
      sale.notes = (sale.notes + '\n' if sale.notes else '') + f'Cancelación: {reason}'
      note_updated = True

    update_fields = ['status', 'cancelled_at', 'updated_at']
    if sale.cancelled_by_id:
      update_fields.append('cancelled_by')
    if note_updated:
      update_fields.append('notes')
    sale.save(update_fields=update_fields)
    return sale


class OrderItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='name_snapshot', read_only=True)
    product_sku = serializers.CharField(source='sku_snapshot', read_only=True)

    class Meta:
        model = OrderItem
        fields = ['id', 'product', 'product_sku', 'product_name', 'quantity', 'unit_price', 'discount', 'subtotal', 'reserved_quantity', 'delivered_quantity']
        read_only_fields = ['subtotal', 'product_sku', 'product_name', 'reserved_quantity', 'delivered_quantity']

class OrderPaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrderPayment
        fields = ['id', 'amount', 'payment_date', 'payment_method', 'notes']

class OrderHistorySerializer(serializers.ModelSerializer):
    user_name = serializers.SerializerMethodField()

    class Meta:
        model = OrderHistory
        fields = ['id', 'action', 'from_status', 'to_status', 'payload', 'user_name', 'created_at']

    def get_user_name(self, obj):
        return obj.user.get_full_name() if obj.user else 'Sistema'

class BusinessScopedOrderRelationsMixin:
    """Cliente y presupuesto de un pedido solo del negocio de la solicitud; la
    venta asociada no se escribe por esta vía.

    Aplica a toda escritura (POST, PUT y PATCH parcial): el queryset de cada
    relación escribible se limita a request.business. Un id de otro negocio
    recibe el mismo error que un id inexistente ('Invalid pk ... does not
    exist'), que solo repite el valor enviado: no revela si el objeto existe
    ni ningún dato suyo. Sin negocio en la solicitud no se acepta ninguno.

    `sale` es de solo lectura: asociar a mano una venta aparentaría una
    conversión pedido → venta que no cobró, no movió stock ni emitió nada.
    Enviarla se rechaza con el mismo error para cualquier valor (propia,
    ajena, inexistente o null), sin escribir nada.
    """

    business_scoped_relations = (('customer', Customer), ('quote', Quote))
    SALE_NOT_WRITABLE = 'La venta de un pedido no se asigna a mano.'

    def to_internal_value(self, data):
        if hasattr(data, 'keys') and 'sale' in data:
            raise serializers.ValidationError({'sale': [self.SALE_NOT_WRITABLE]})
        return super().to_internal_value(data)

    def get_fields(self):
        fields = super().get_fields()
        if 'sale' in fields:
            fields['sale'] = serializers.PrimaryKeyRelatedField(read_only=True)
        request = self.context.get('request')
        business = getattr(request, 'business', None)
        for name, model in self.business_scoped_relations:
            field = fields.get(name)
            if field is None or field.read_only:
                continue
            field.queryset = model.objects.filter(business=business) if business is not None else model.objects.none()
        return fields


class OrderSerializer(BusinessScopedOrderRelationsMixin, serializers.ModelSerializer):
    items = OrderItemSerializer(many=True, read_only=True)
    payments = OrderPaymentSerializer(many=True, read_only=True)
    history = OrderHistorySerializer(many=True, read_only=True)
    customer_name = serializers.CharField(source='customer.name', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    payment_status_display = serializers.CharField(source='get_payment_status_display', read_only=True)

    class Meta:
        model = Order
        fields = '__all__'
        # status solo cambia por las acciones de transición (PR3.3): un PATCH
        # no puede sacar un pedido de CANCELLED/DELIVERED ni saltear stock.
        # payment_status solo lo cambia add_payment (manage_cash): con
        # edit_orders no se puede marcar un pedido como pagado sin cobrarlo.
        read_only_fields = ['number', 'created_by', 'business', 'status', 'payment_status', 'total', 'subtotal', 'discount_total', 'surcharge_total', 'total_paid', 'pending_balance', 'created_at', 'updated_at']

class OrderListSerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source='customer.name', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    payment_status_display = serializers.CharField(source='get_payment_status_display', read_only=True)
    items_count = serializers.IntegerField(source='items.count', read_only=True)

    class Meta:
        model = Order
        fields = ['id', 'number', 'customer', 'customer_name', 'status', 'status_display', 'payment_status', 'payment_status_display', 'total', 'total_paid', 'pending_balance', 'order_date', 'estimated_delivery_date', 'items_count', 'created_at']

class OrderCreateSerializer(BusinessScopedOrderRelationsMixin, serializers.ModelSerializer):
    items = serializers.ListField(child=serializers.DictField(), write_only=True)
    customer = serializers.PrimaryKeyRelatedField(queryset=Customer.objects.all())

    class Meta:
        model = Order
        fields = ['customer', 'items', 'notes', 'estimated_delivery_date', 'quote']

    # Atómico: un renglón rechazado (producto inexistente o no vendible) no
    # deja un pedido huérfano ni consume numeración (IMP-1).
    @transaction.atomic
    def create(self, validated_data):
        items_data = validated_data.pop('items')
        business = self.context['request'].business
        user = self.context['request'].user

        # Numeracion
        from .models import OrderSequence
        try:
            sequence, _ = OrderSequence.objects.get_or_create(business=business)
            sequence.last_number += 1
            sequence.save()
            order_number = f"O-{sequence.last_number:06d}"
        except Exception:
             # Fallback simple
            last = Order.objects.filter(business=business).order_by('created_at').last()
            num = 1
            if last:
                 try: num = int(last.number.split('-')[1]) + 1
                 except: pass
            order_number = f"O-{num:06d}"

        order = Order.objects.create(
            business=business,
            created_by=user,
            number=order_number,
            status=Order.Status.DRAFT,
            **validated_data
        )

        subtotal = Decimal('0')
        bulk_items = []
        
        for item_data in items_data:
            product_id = item_data['product_id']
            try:
                product = Product.objects.get(pk=product_id, business=business)
            except Product.DoesNotExist:
                 raise serializers.ValidationError(f"Producto {product_id} no encontrado")
            reason = product_not_sellable_reason(product)
            if reason:
                raise serializers.ValidationError(
                    {'error': {'code': PRODUCT_NOT_SELLABLE, 'message': reason, 'product_id': str(product.id)}}
                )
            
            quantity = Decimal(str(item_data['quantity']))
            price = Decimal(str(item_data.get('unit_price', product.price)))
            discount = Decimal(str(item_data.get('discount', '0')))
            
            line_subtotal = (price * quantity) - discount
            subtotal += line_subtotal
            
            bulk_items.append(OrderItem(
                order=order,
                product=product,
                name_snapshot=product.name,
                sku_snapshot=product.sku,
                unit_price=price,
                quantity=quantity,
                discount=discount,
                subtotal=line_subtotal
            ))
            
        OrderItem.objects.bulk_create(bulk_items)
        
        order.subtotal = subtotal
        order.total = subtotal
        order.pending_balance = order.total
        order.save()
        
        OrderHistory.objects.create(order=order, action='created', user=user, to_status=Order.Status.DRAFT)
        
        return order

