from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, Optional
from uuid import UUID

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import APIException

from apps.sales.models import Sale
from .models import CashMovement, CashRegister, CashSession, Payment
from .payment_rules import is_unavailable_for_new_payment, reject_unavailable_method
from .registers import lock_register_for_open, resolve_register_for_open
from .services import lock_open_session_for_close
from .services import PendingSalesChanged, collect_pending_session_sales, compute_session_totals, get_active_session


class UserSummarySerializer(serializers.Serializer):
  id = serializers.CharField(source='pk', read_only=True)
  name = serializers.SerializerMethodField()
  email = serializers.EmailField(read_only=True)

  def get_name(self, obj):  # pragma: no cover - formatting helper
    full_name = getattr(obj, 'get_full_name', None)
    if callable(full_name):
      value = full_name()
      if value:
        return value
    first_name = getattr(obj, 'first_name', '')
    last_name = getattr(obj, 'last_name', '')
    if first_name or last_name:
      return f"{first_name} {last_name}".strip()
    return getattr(obj, 'email', None) or getattr(obj, 'username', '') or 'Usuario'


class CashRegisterSerializer(serializers.ModelSerializer):
  class Meta:
    model = CashRegister
    fields = ['id', 'name', 'is_active', 'created_at', 'updated_at']
    read_only_fields = fields


class CashRegisterAdminSerializer(CashRegisterSerializer):
  """Fila de la administración de cajas (A13). `in_use` sale de una anotación."""
  in_use = serializers.BooleanField(read_only=True, default=False)

  class Meta(CashRegisterSerializer.Meta):
    fields = ['id', 'name', 'is_active', 'in_use', 'created_at', 'updated_at']
    read_only_fields = fields


class CashRegisterNameSerializer(serializers.Serializer):
  # Sin validaciones propias: normalize_register_name da el mensaje y el código.
  name = serializers.CharField(allow_blank=True, trim_whitespace=False, max_length=512)


class CashSessionSerializer(serializers.ModelSerializer):
  register = CashRegisterSerializer(read_only=True)
  opened_by = UserSummarySerializer(read_only=True)
  closed_by = UserSummarySerializer(read_only=True)
  totals = serializers.SerializerMethodField()

  class Meta:
    model = CashSession
    fields = [
      'id',
      'status',
      'register',
      'opening_cash_amount',
      'closing_cash_counted',
      'expected_cash_total',
      'difference_amount',
      'closing_note',
      'opened_by',
      'opened_by_name',
      'closed_by',
      'opened_at',
      'closed_at',
      'totals',
    ]
    read_only_fields = fields

  def get_totals(self, obj: CashSession) -> Dict[str, Any]:
    return compute_session_totals(obj)


class CashSessionOpenSerializer(serializers.Serializer):
  register_id = serializers.UUIDField(required=False, allow_null=True)
  opening_cash_amount = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, default=Decimal('0'))
  opened_by_name = serializers.CharField(required=False, allow_blank=True, max_length=120)

  def validate(self, attrs: dict) -> dict:
    business = self.context['business']
    # Misma regla que el POS (A13.1): 0 activas → sin caja; 1 → esa; varias →
    # elegir. Ocupada, inactiva o ajena → 400, sin caer en una sesión sin caja.
    register = resolve_register_for_open(business, attrs.get('register_id'))
    self.context['register'] = register
    if register is None and CashSession.objects.filter(
      business=business, status=CashSession.Status.OPEN, register__isnull=True,
    ).exists():
      raise serializers.ValidationError('Ya tenés una sesión abierta sin caja asignada.')
    return attrs

  def create(self, validated_data):
    business = self.context['business']
    user = self.context.get('user')
    register = self.context.get('register')
    opening_amount = validated_data.get('opening_cash_amount') or Decimal('0')
    opened_by_name = (validated_data.get('opened_by_name') or '').strip()
    with transaction.atomic():
      if register is not None:
        # Bloque A13: caja FOR UPDATE antes de insertar la sesión (mismo orden
        # que la desactivación). Rechaza caja desactivada u ocupada.
        register = lock_register_for_open(register)
        self.context['register'] = register
      session = CashSession.objects.create(
        business=business,
        register=register,
        opened_by=user if getattr(user, 'is_authenticated', False) else None,
        opening_cash_amount=opening_amount,
        opened_by_name=opened_by_name,
      )
    return session

  def to_representation(self, instance):
    return CashSessionSerializer(instance, context=self.context).data


class CashPaymentSerializer(serializers.ModelSerializer):
  sale_number = serializers.IntegerField(source='sale.number', read_only=True)
  sale_total = serializers.DecimalField(source='sale.total', max_digits=12, decimal_places=2, read_only=True)

  class Meta:
    model = Payment
    fields = [
      'id',
      'sale_id',
      'sale_number',
      'sale_total',
      'session_id',
      'method',
      'amount',
      'reference',
      'created_at',
    ]
    read_only_fields = ['id', 'sale_number', 'sale_total', 'created_at']


class PendingCollectionNotConfirmed(APIException):
  """CAJA-1: se pidió cobrar pendientes al cerrar sin confirmar cantidad e importe."""

  status_code = 400
  default_code = 'pending_collection_not_confirmed'
  default_detail = 'Para cobrar las ventas pendientes al cerrar, confirmá cuántas ventas e importe se registran.'


class PendingCollectionChanged(APIException):
  """CAJA-1: lo pendiente cambió entre la confirmación y el cierre."""

  status_code = 409
  default_code = 'pending_sales_changed'
  default_detail = 'Las ventas pendientes cambiaron desde que confirmaste el cobro. Revisalas y volvé a confirmar.'


class PaymentKeyConflict(APIException):
  """T2b: la clave de idempotencia ya pertenece a otro cobro (venta, medio o importe distintos)."""

  status_code = 409
  default_code = 'payment_key_conflict'
  default_detail = 'Esta clave ya se usó para otro cobro (venta, medio o importe distintos).'


class CashPaymentCreateSerializer(serializers.Serializer):
  sale_id = serializers.UUIDField()
  session_id = serializers.UUIDField(required=False, allow_null=True)
  method = serializers.ChoiceField(choices=Payment.Method.choices, default=Payment.Method.CASH)
  amount = serializers.DecimalField(max_digits=12, decimal_places=2)
  reference = serializers.CharField(required=False, allow_blank=True)
  # T2b: clave de idempotencia opcional. El modal de cobro manda una por fila:
  # un reintento (doble clic, red) devuelve el mismo cobro en lugar de crear otro.
  client_payment_id = serializers.UUIDField(required=False, allow_null=True)

  duplicate = False

  def validate_amount(self, value: Decimal) -> Decimal:
    if value <= 0:
      raise serializers.ValidationError('El monto debe ser mayor a cero.')
    return value

  def _existing_by_key(self, business, attrs: dict):
    key = attrs.get('client_payment_id')
    if not key:
      return None
    existing = Payment.objects.filter(business=business, client_payment_id=key).first()
    if existing is None:
      return None
    same = (
      str(existing.sale_id) == str(attrs['sale_id'])
      and existing.method == attrs.get('method', Payment.Method.CASH)
      and existing.amount == attrs['amount']
    )
    if not same:
      # 409 y sin escrituras: el intento nuevo no se registra ni se presenta
      # como exitoso. La búsqueda es solo dentro del negocio del pedido: un
      # pago de otro negocio nunca se consulta ni se reutiliza.
      raise PaymentKeyConflict({
        'detail': PaymentKeyConflict.default_detail,
        'code': 'PAYMENT_KEY_CONFLICT',
        'client_payment_id': str(key),
      })
    return existing

  def _resolve_session(self, session_id: Optional[UUID]) -> CashSession:
    business = self.context['business']
    if session_id:
      try:
        session = CashSession.objects.get(pk=session_id, business=business)
      except CashSession.DoesNotExist as exc:
        raise serializers.ValidationError({'session_id': 'Sesión no encontrada.'}) from exc
    else:
      session = get_active_session(business)
      if session is None:
        raise serializers.ValidationError('No tenés una sesión abierta. Abrí la caja para registrar pagos.')
    if session.status != CashSession.Status.OPEN:
      raise serializers.ValidationError('Esta sesión ya está cerrada.')
    return session

  def validate(self, attrs: dict) -> dict:
    business = self.context['business']
    try:
      sale = Sale.objects.get(pk=attrs['sale_id'], business=business)
    except Sale.DoesNotExist as exc:
      raise serializers.ValidationError({'sale_id': 'La venta no existe en este negocio.'}) from exc
    # Reintento de un cobro ya registrado: se reconoce antes de validar el
    # saldo (que ese mismo cobro pudo haber dejado en 0).
    existing = self._existing_by_key(business, attrs)
    if existing is not None:
      attrs['existing'] = existing
      attrs['sale'] = sale
      return attrs
    # CAJA-1: un cobro nuevo no puede saldar la venta con «Cuenta corriente»
    # (no hay deuda del cliente que lo registre). Va después del reintento:
    # un cobro histórico con esa clave se sigue devolviendo igual.
    method = attrs.get('method', Payment.Method.CASH)
    if is_unavailable_for_new_payment(method):
      reject_unavailable_method(method)
    if sale.status == Sale.Status.CANCELLED:
      raise serializers.ValidationError('No podés registrar pagos en una venta cancelada.')

    session = self._resolve_session(attrs.get('session_id'))
    if sale.business_id != session.business_id:
      raise serializers.ValidationError('La venta y la sesión pertenecen a negocios distintos.')

    paid_total = sale.payments.aggregate(total=Sum('amount')).get('total') or Decimal('0')
    pending_amount = (sale.total or Decimal('0')) - paid_total
    amount = attrs['amount']
    if pending_amount <= 0:
      raise serializers.ValidationError('Esta venta ya está saldada.')
    if amount > pending_amount:
      raise serializers.ValidationError({'amount': f'El pago supera el saldo pendiente (${pending_amount}).'})

    attrs['sale'] = sale
    attrs['session'] = session
    attrs['pending_amount'] = pending_amount
    return attrs

  @transaction.atomic
  def create(self, validated_data):
    if validated_data.get('existing') is not None:
      self.duplicate = True
      return validated_data['existing']
    session: CashSession = validated_data['session']
    user = self.context.get('user')
    # T2b: la venta se bloquea y el saldo se recalcula bajo el lock. Dos
    # cobros simultáneos se serializan: el segundo ve el saldo ya reducido y
    # no puede cobrar de más. La misma clave de idempotencia, ya bajo el
    # lock, devuelve el cobro existente.
    sale = Sale.objects.select_for_update().get(pk=validated_data['sale'].pk)
    attrs = {**validated_data, 'sale_id': sale.pk}
    existing = self._existing_by_key(sale.business, attrs)
    if existing is not None:
      self.duplicate = True
      return existing
    method = validated_data.get('method', Payment.Method.CASH)
    if is_unavailable_for_new_payment(method):
      reject_unavailable_method(method)
    if sale.status == Sale.Status.CANCELLED:
      raise serializers.ValidationError('No podés registrar pagos en una venta cancelada.')
    paid_total = Payment.objects.filter(sale=sale).aggregate(total=Sum('amount')).get('total') or Decimal('0')
    pending_amount = (sale.total or Decimal('0')) - paid_total
    amount = validated_data['amount']
    if pending_amount <= 0:
      raise serializers.ValidationError('Esta venta ya está saldada.')
    if amount > pending_amount:
      raise serializers.ValidationError({'amount': f'El pago supera el saldo pendiente (${pending_amount}).'})
    payment = Payment.objects.create(
      business=sale.business,
      sale=sale,
      session=session,
      method=validated_data.get('method', Payment.Method.CASH),
      amount=amount,
      reference=validated_data.get('reference', ''),
      client_payment_id=validated_data.get('client_payment_id'),
      created_by=user if getattr(user, 'is_authenticated', False) else None,
    )
    # Ingreso en Tesorería de este cobro (solo ventas del circuito nuevo; las
    # del anterior ya registraron el total al venderse). Misma transacción:
    # si falla, no queda el cobro sin su registro ni al revés.
    from apps.treasury.sale_postings import post_sale_payments
    post_sale_payments(sale, lines=[payment], created_by=payment.created_by)
    return payment

  def to_representation(self, instance):
    return CashPaymentSerializer(instance, context=self.context).data


class CashMovementSerializer(serializers.ModelSerializer):
  session = CashSessionSerializer(read_only=True)
  created_by = UserSummarySerializer(read_only=True)

  class Meta:
    model = CashMovement
    fields = [
      'id',
      'session',
      'movement_type',
      'category',
      'method',
      'amount',
      'note',
      'created_by',
      'created_at',
    ]
    read_only_fields = ['id', 'session', 'created_by', 'created_at']


class CashMovementCreateSerializer(serializers.Serializer):
  session_id = serializers.UUIDField(required=False, allow_null=True)
  movement_type = serializers.ChoiceField(choices=CashMovement.MovementType.choices)
  category = serializers.ChoiceField(choices=CashMovement.Category.choices, default=CashMovement.Category.OTHER)
  method = serializers.ChoiceField(choices=Payment.Method.choices, default=Payment.Method.CASH)
  amount = serializers.DecimalField(max_digits=12, decimal_places=2)
  note = serializers.CharField(required=False, allow_blank=True)

  def validate_amount(self, value: Decimal) -> Decimal:
    if value <= 0:
      raise serializers.ValidationError('El monto debe ser mayor a cero.')
    return value

  def validate(self, attrs: dict) -> dict:
    session = self._resolve_session(attrs.get('session_id'))
    attrs['session'] = session
    return attrs

  def _resolve_session(self, session_id: Optional[UUID]) -> CashSession:
    business = self.context['business']
    if session_id:
      try:
        session = CashSession.objects.get(pk=session_id, business=business)
      except CashSession.DoesNotExist as exc:
        raise serializers.ValidationError({'session_id': 'Sesión no encontrada.'}) from exc
    else:
      session = get_active_session(business)
      if session is None:
        raise serializers.ValidationError('Abrí una sesión de caja para registrar movimientos.')
    if session.status != CashSession.Status.OPEN:
      raise serializers.ValidationError('Esta sesión ya está cerrada.')
    return session

  def create(self, validated_data):
    session: CashSession = validated_data['session']
    user = self.context.get('user')
    movement = CashMovement.objects.create(
      business=session.business,
      session=session,
      movement_type=validated_data['movement_type'],
      category=validated_data.get('category', CashMovement.Category.OTHER),
      method=validated_data.get('method', Payment.Method.CASH),
      amount=validated_data['amount'],
      note=validated_data.get('note', ''),
      created_by=user if getattr(user, 'is_authenticated', False) else None,
    )
    return movement

  def to_representation(self, instance):
    return CashMovementSerializer(instance, context=self.context).data


class CashSessionCloseSerializer(serializers.Serializer):
  closing_cash_counted = serializers.DecimalField(max_digits=12, decimal_places=2)
  note = serializers.CharField(required=False, allow_blank=True)
  # CAJA-1: cerrar nunca cobra deudas por omisión. Solo con `true` explícito y
  # con la cantidad y el importe que el usuario confirmó haber recibido.
  collect_pending_sales = serializers.BooleanField(required=False, default=False)
  confirmed_pending_count = serializers.IntegerField(required=False, min_value=1)
  confirmed_pending_total = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, min_value=Decimal('0.01'))

  def __init__(self, *args, **kwargs):
    super().__init__(*args, **kwargs)
    self.collection_summary: dict[str, Any] | None = None

  def validate_closing_cash_counted(self, value: Decimal) -> Decimal:
    if value < 0:
      raise serializers.ValidationError('El monto contado no puede ser negativo.')
    return value

  def validate(self, attrs: dict) -> dict:
    attrs = super().validate(attrs)
    if attrs.get('collect_pending_sales') and (
      attrs.get('confirmed_pending_count') is None or attrs.get('confirmed_pending_total') is None
    ):
      raise PendingCollectionNotConfirmed({
        'detail': PendingCollectionNotConfirmed.default_detail,
        'code': 'PENDING_COLLECTION_NOT_CONFIRMED',
      })
    return attrs

  def save(self, **kwargs):
    user = self.context.get('user')
    closing_amount = self.validated_data['closing_cash_counted']
    collect_pending = self.validated_data.get('collect_pending_sales', False)
    self.collection_summary = None

    with transaction.atomic():
      # Lock de la sesión y relectura: un reintento o un cierre concurrente
      # (POS o Gestión) no reemplaza al autor ni los importes del primero.
      session = lock_open_session_for_close(self.context['session'])
      if collect_pending:
        expected = (
          self.validated_data['confirmed_pending_count'],
          self.validated_data['confirmed_pending_total'],
        )
        try:
          self.collection_summary = collect_pending_session_sales(session, user=user, expected=expected)
        except PendingSalesChanged as exc:
          # Sin escrituras: ni cobros ni cierre. El usuario vuelve a revisar.
          raise PendingCollectionChanged({
            'detail': PendingCollectionChanged.default_detail,
            'code': 'PENDING_SALES_CHANGED',
            'pending_sales_count': exc.count,
            'pending_sales_total': f'{exc.total:.2f}',
          }) from exc
      totals = compute_session_totals(session)
      expected_cash = totals['cash_expected_total']
      difference = closing_amount - expected_cash
      session.closing_cash_counted = closing_amount
      session.expected_cash_total = expected_cash
      session.difference_amount = difference
      session.closing_note = (self.validated_data.get('note') or '').strip()
      session.status = CashSession.Status.CLOSED
      session.closed_at = timezone.now()
      update_fields = [
        'closing_cash_counted',
        'expected_cash_total',
        'difference_amount',
        'closing_note',
        'status',
        'closed_at',
        'updated_at',
      ]
      if getattr(user, 'is_authenticated', False):
        session.closed_by = user
        update_fields.append('closed_by')
      session.save(update_fields=update_fields)

    self.instance = session
    return session

  def to_representation(self, instance):
    session_data = CashSessionSerializer(instance, context=self.context).data
    summary = None
    if self.collection_summary:
      summary = {
        'collected_count': self.collection_summary['collected_count'],
        'skipped_count': self.collection_summary['skipped_count'],
        'total_collected': str(self.collection_summary['total_collected']),
        'sale_ids': self.collection_summary['sale_ids'],
        'errors': self.collection_summary.get('errors', []),
      }
    return {
      'session': session_data,
      'collection_summary': summary,
    }
