from __future__ import annotations

from datetime import datetime

from django.db.models import Exists, OuterRef
from django.shortcuts import get_object_or_404
from rest_framework import generics, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import HasBusinessMembership, HasPermission, HasEntitlement
from .models import CashMovement, CashRegister, CashSession, Payment
from .serializers import (
	CashMovementCreateSerializer,
	CashMovementSerializer,
	CashPaymentCreateSerializer,
	CashPaymentSerializer,
	CashRegisterAdminSerializer,
	CashRegisterNameSerializer,
	CashSessionCloseSerializer,
	CashSessionOpenSerializer,
	CashSessionSerializer,
)
from .registers import (
	CashRegisterError,
	create_cash_register,
	deactivate_cash_register,
	reactivate_cash_register,
	rename_cash_register,
)
from .services import collect_pending_session_sales, get_active_session


def _register_error_response(exc: CashRegisterError):
	body = {'error': {'code': exc.error_code, 'message': exc.messages[0]}}
	body['error'].update(exc.detail)
	return Response(body, status=status.HTTP_400_BAD_REQUEST)


def _registers_with_usage(business):
	open_session = CashSession.objects.filter(register_id=OuterRef('pk'), status=CashSession.Status.OPEN)
	return CashRegister.objects.filter(business=business).annotate(in_use=Exists(open_session))


def _register_payload(business, register_id):
	return CashRegisterAdminSerializer(_registers_with_usage(business).get(pk=register_id)).data


class CashRegisterListView(APIView):
	"""Cajas físicas del negocio (bloque A13).

	GET (`view_cash`): todas, activas e inactivas, con `in_use` (sesión abierta).
	No crea nada: un negocio sin cajas recibe una lista vacía.
	POST (`manage_settings`): alta {name}. Abrir o cerrar caja (`manage_cash`)
	no alcanza para administrar cajas.
	"""

	permission_classes = [IsAuthenticated, HasBusinessMembership, HasEntitlement, HasPermission]
	required_entitlement = 'gestion.cash'
	permission_map = {
		'GET': 'view_cash',
		'POST': 'manage_settings',
	}

	def get(self, request):
		business = getattr(request, 'business')
		queryset = _registers_with_usage(business).order_by('-is_active', 'name')
		return Response(CashRegisterAdminSerializer(queryset, many=True).data)

	def post(self, request):
		business = getattr(request, 'business')
		serializer = CashRegisterNameSerializer(data=request.data)
		serializer.is_valid(raise_exception=True)
		try:
			register = create_cash_register(business=business, name=serializer.validated_data['name'])
		except CashRegisterError as exc:
			return _register_error_response(exc)
		return Response(_register_payload(business, register.pk), status=status.HTTP_201_CREATED)


class _RegisterAdminView(APIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasEntitlement, HasPermission]
	required_entitlement = 'gestion.cash'
	required_permission = 'manage_settings'

	@staticmethod
	def _not_found():
		return Response({'detail': 'Caja no encontrada.'}, status=status.HTTP_404_NOT_FOUND)

	def _run(self, request, pk, action, **kwargs):
		business = getattr(request, 'business')
		if not CashRegister.objects.filter(pk=pk, business=business).exists():
			return self._not_found()
		try:
			register = action(business=business, register_id=pk, **kwargs)
		except CashRegisterError as exc:
			return _register_error_response(exc)
		return Response(_register_payload(business, register.pk))


class CashRegisterDetailView(_RegisterAdminView):
	"""PATCH {name}: renombra. Sesiones, pagos y reportes siguen en el mismo id."""

	def patch(self, request, pk):
		serializer = CashRegisterNameSerializer(data=request.data)
		serializer.is_valid(raise_exception=True)
		return self._run(request, pk, rename_cash_register, name=serializer.validated_data['name'])


class CashRegisterDeactivateView(_RegisterAdminView):
	"""POST: deja de ofrecerla para abrir. 400 REGISTER_IN_USE con sesión abierta."""

	def post(self, request, pk):
		return self._run(request, pk, deactivate_cash_register)


class CashRegisterReactivateView(_RegisterAdminView):
	"""POST: vuelve a ofrecerla para abrir."""

	def post(self, request, pk):
		return self._run(request, pk, reactivate_cash_register)


class CashSessionOpenView(generics.CreateAPIView):
	serializer_class = CashSessionOpenSerializer
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasEntitlement, HasPermission]
	required_entitlement = 'gestion.cash'
	required_permission = 'manage_cash'

	def get_serializer_context(self):
		context = super().get_serializer_context()
		context['business'] = getattr(self.request, 'business')
		context['user'] = self.request.user
		return context


class ActiveCashSessionView(APIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasEntitlement, HasPermission]
	required_entitlement = 'gestion.cash'
	required_permission = 'view_cash'

	def get(self, request):
		business = getattr(request, 'business')
		register_id = request.query_params.get('register_id')
		session = get_active_session(business, register_id)
		if session is None:
			return Response({'session': None})
		serializer = CashSessionSerializer(session, context={'request': request})
		return Response({'session': serializer.data})


class CashSummaryView(APIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasEntitlement, HasPermission]
	required_entitlement = 'gestion.cash'
	required_permission = 'view_cash'

	def get(self, request):
		business = getattr(request, 'business')
		session_id = request.query_params.get('session_id')
		if session_id:
			session = get_object_or_404(
				CashSession.objects.select_related('register', 'opened_by', 'closed_by'), pk=session_id, business=business
			)
		else:
			session = get_active_session(business)
		if session is None:
			return Response({'session': None})
		serializer = CashSessionSerializer(session, context={'request': request})
		return Response({'session': serializer.data})


class CashSessionSummaryView(generics.RetrieveAPIView):
	serializer_class = CashSessionSerializer
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasEntitlement, HasPermission]
	required_entitlement = 'gestion.cash'
	required_permission = 'view_cash'

	def get_queryset(self):
		business = getattr(self.request, 'business')
		return CashSession.objects.filter(business=business).select_related('register', 'opened_by', 'closed_by')


class CashSessionCloseView(APIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasEntitlement, HasPermission]
	required_entitlement = 'gestion.cash'
	required_permission = 'manage_cash'

	def post(self, request, pk: str):
		business = getattr(request, 'business')
		session = get_object_or_404(CashSession.objects.select_related('register', 'opened_by', 'closed_by'), pk=pk, business=business)
		serializer = CashSessionCloseSerializer(data=request.data, context={'session': session, 'user': request.user})
		serializer.is_valid(raise_exception=True)
		serializer.save()
		return Response(serializer.data)


class CashSessionCollectPendingView(APIView):
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasEntitlement, HasPermission]
	required_entitlement = 'gestion.cash'
	required_permission = 'manage_cash'

	def post(self, request, pk: str):
		business = getattr(request, 'business')
		session = get_object_or_404(
			CashSession.objects.select_related('register', 'opened_by', 'closed_by'),
			pk=pk,
			business=business,
		)
		if session.status != CashSession.Status.OPEN:
			return Response({'detail': 'Esta sesión ya está cerrada.'}, status=status.HTTP_400_BAD_REQUEST)
		result = collect_pending_session_sales(session, user=request.user)
		serializer = CashSessionSerializer(session, context={'request': request})
		return Response(
			{
				'session': serializer.data,
				'result': {
					'collected_count': result['collected_count'],
					'skipped_count': result['skipped_count'],
					'total_collected': str(result['total_collected']),
					'sale_ids': result['sale_ids'],
					'errors': result.get('errors', []),
				},
			}
		)


class CashPaymentView(generics.ListCreateAPIView):
	serializer_class = CashPaymentSerializer
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasEntitlement, HasPermission]
	required_entitlement = 'gestion.cash'
	permission_map = {
		'GET': 'view_cash',
		'POST': 'manage_cash',
	}

	def get_queryset(self):
		business = getattr(self.request, 'business')
		queryset = Payment.objects.filter(business=business).select_related('sale', 'session')

		session_id = self.request.query_params.get('session_id')
		if session_id:
			queryset = queryset.filter(session_id=session_id)

		sale_id = self.request.query_params.get('sale_id')
		if sale_id:
			queryset = queryset.filter(sale_id=sale_id)

		date_from = self._parse_date(self.request.query_params.get('date_from'))
		if date_from:
			queryset = queryset.filter(created_at__date__gte=date_from)

		date_to = self._parse_date(self.request.query_params.get('date_to'))
		if date_to:
			queryset = queryset.filter(created_at__date__lte=date_to)

		return queryset.order_by('-created_at')

	def get_serializer_class(self):
		if self.request.method == 'POST':
			return CashPaymentCreateSerializer
		return CashPaymentSerializer

	def create(self, request, *args, **kwargs):
		# T2b: un reintento con la misma client_payment_id devuelve el cobro
		# existente con 200 (no se crea otro pago ni otro ingreso).
		serializer = self.get_serializer(data=request.data)
		serializer.is_valid(raise_exception=True)
		serializer.save()
		data = dict(serializer.data)
		data['duplicate'] = bool(getattr(serializer, 'duplicate', False))
		return Response(data, status=status.HTTP_200_OK if data['duplicate'] else status.HTTP_201_CREATED)

	def get_serializer_context(self):
		context = super().get_serializer_context()
		context['business'] = getattr(self.request, 'business')
		context['user'] = self.request.user
		return context

	@staticmethod
	def _parse_date(value: str | None):
		if not value:
			return None
		try:
			return datetime.fromisoformat(value).date()
		except ValueError:
			return None


class CashMovementView(generics.ListCreateAPIView):
	serializer_class = CashMovementSerializer
	permission_classes = [IsAuthenticated, HasBusinessMembership, HasEntitlement, HasPermission]
	required_entitlement = 'gestion.cash'
	permission_map = {
		'GET': 'view_cash',
		'POST': 'manage_cash',
	}

	def get_queryset(self):
		business = getattr(self.request, 'business')
		queryset = CashMovement.objects.filter(business=business).select_related('session', 'created_by')

		session_id = self.request.query_params.get('session_id')
		if session_id:
			queryset = queryset.filter(session_id=session_id)

		movement_type = self.request.query_params.get('movement_type')
		if movement_type in dict(CashMovement.MovementType.choices):
			queryset = queryset.filter(movement_type=movement_type)

		return queryset.order_by('-created_at')

	def get_serializer_class(self):
		if self.request.method == 'POST':
			return CashMovementCreateSerializer
		return CashMovementSerializer

	def get_serializer_context(self):
		context = super().get_serializer_context()
		context['business'] = getattr(self.request, 'business')
		context['user'] = self.request.user
		return context
