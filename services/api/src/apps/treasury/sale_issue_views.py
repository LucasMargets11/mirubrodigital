"""T2.1: ventas con Tesorería incompleta y su recuperación.

- `GET  /api/v1/treasury/sale-issues/?status=open|resolved|all` (view_finance):
  ventas marcadas al crearse sin registro financiero, con el motivo actual.
- `POST /api/v1/treasury/sale-issues/<sale_id>/recover/` (manage_finance):
  vuelve a registrar la distribución con las líneas de pago originales.
  200 si quedó registrada (o ya lo estaba); 409 si todavía falta una cuenta
  (el intento queda registrado, sin movimientos).
"""
from __future__ import annotations

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import HasBusinessMembership, HasEntitlement, HasPermission
from apps.cash.models import Payment

from .models import SaleTreasuryIssue, Transaction
from .sale_postings import IssueNotFound, recover_sale_posting, sale_treasury_status

MAX_ROWS = 200


def _issue_payload(issue: SaleTreasuryIssue) -> dict:
  sale = issue.sale
  current = sale_treasury_status(sale)
  payments = [
    {'method': p.method, 'method_label': p.get_method_display(), 'amount': f'{p.amount:.2f}'}
    for p in Payment.objects.filter(sale=sale).order_by('created_at', 'pk')
  ]
  postings = [
    {'account': t.account.name, 'amount': f'{t.amount:.2f}', 'method': t.sale_payment.method if t.sale_payment_id else None}
    for t in Transaction.objects.filter(business=sale.business, reference_type='sale', reference_id=str(sale.pk))
    .select_related('account', 'sale_payment').order_by('id')
  ]
  return {
    'sale_id': str(sale.pk),
    'sale_number': sale.number,
    'sale_status': sale.status,
    'sale_created_at': sale.created_at.isoformat(),
    'total': f'{sale.total:.2f}',
    'payments': payments,
    'treasury_status': current['status'],
    # T2b: en una venta cobrada en partes, qué parte ya está en Tesorería y
    # cuánto falta registrar (solo los pagos no registrados se recuperan).
    'pending_to_register': current['pending_to_register'],
    'pending_collection': current['pending_collection'],
    'detail': current['detail'] or issue.detail,
    'detected_detail': issue.detail,
    'detected_at': issue.detected_at.isoformat(),
    'resolved_at': issue.resolved_at.isoformat() if issue.resolved_at else None,
    'resolved_by': getattr(issue.resolved_by, 'email', None) if issue.resolved_by_id else None,
    'attempts': issue.attempts,
    'postings': postings,
  }


class _Base(APIView):
  permission_classes = [IsAuthenticated, HasBusinessMembership, HasEntitlement, HasPermission]
  required_entitlement = 'gestion.treasury'
  permission_map = {'GET': 'view_finance', 'POST': 'manage_finance'}


class SaleTreasuryIssueListView(_Base):

  def get(self, request):
    business = request.business
    wanted = request.query_params.get('status', 'open')
    queryset = SaleTreasuryIssue.objects.filter(business=business).select_related('sale', 'sale__business', 'resolved_by')
    if wanted == 'open':
      queryset = queryset.filter(resolved_at__isnull=True)
    elif wanted == 'resolved':
      queryset = queryset.filter(resolved_at__isnull=False)
    elif wanted != 'all':
      return Response({'status': 'Usá open, resolved o all.'}, status=status.HTTP_400_BAD_REQUEST)
    open_count = SaleTreasuryIssue.objects.filter(business=business, resolved_at__isnull=True).count()
    rows = [_issue_payload(issue) for issue in queryset.order_by('-detected_at')[:MAX_ROWS]]
    return Response({'open_count': open_count, 'results': rows})


class SaleTreasuryIssueRecoverView(_Base):

  def post(self, request, sale_id):
    try:
      issue, written, current = recover_sale_posting(business=request.business, sale_id=sale_id, user=request.user)
    except IssueNotFound:
      return Response({'detail': 'La venta no tiene un registro de Tesorería pendiente en este negocio.'}, status=status.HTTP_404_NOT_FOUND)
    payload = {**_issue_payload(issue), 'written': written}
    if issue.resolved_at is None:
      payload['error'] = 'Todavía falta una cuenta válida: no se registró ningún movimiento.'
      return Response(payload, status=status.HTTP_409_CONFLICT)
    return Response(payload, status=status.HTTP_200_OK)
