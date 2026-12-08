"""
Efectivo esperado: una sola fórmula para POS, Gestión, cierre y reportes.

    esperado = saldo inicial
             + pagos `cash` de la sesión
             + movimientos manuales IN con medio `cash`
             − movimientos manuales OUT con medio `cash`

Los movimientos de otros medios quedan registrados (y en total_in/total_out),
pero no cambian el efectivo físico esperado.

Caja ficticia del escenario:
  inicial 1.000 · venta efectivo 1.200 · venta «Otro» 1.800
  ingreso manual efectivo 300 · egreso manual efectivo 100
  ingreso manual no efectivo 500 · egreso manual no efectivo 200
  → efectivo esperado 2.400
"""
from __future__ import annotations

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import EmployeeProfile, Membership
from apps.business.models import Business, Subscription
from apps.cash.models import CashMovement, CashSession, Payment
from apps.cash.services import compute_session_totals
from apps.cash.tests.test_pos_cash import _employee_client, _make_employee
from apps.sales.models import Sale, SaleItem

POS_OPEN = '/api/v1/pos/cash/open/'
POS_CURRENT = '/api/v1/pos/cash/current/'
POS_CLOSE = '/api/v1/pos/cash/current/close/'
POS_MOVEMENTS = '/api/v1/pos/cash/current/movements/'
GESTION_MOVEMENTS = '/api/v1/cash/movements/'

D = Decimal


def _summary_url(session_id) -> str:
  return f'/api/v1/cash/sessions/{session_id}/summary/'


def _close_url(session_id) -> str:
  return f'/api/v1/cash/sessions/{session_id}/close/'


def _closure_url(session_id) -> str:
  return f'/api/v1/reports/cash/closures/{session_id}/'


class ExpectedCashScenarioTests(TestCase):
  def setUp(self):
    self.business = self._business('Caja Esperada')
    self.user = get_user_model().objects.create_user(
      username='caja-owner', email='caja-owner@example.com', password='pass1234',
    )
    self.gestion = self._gestion_client(self.user, self.business)
    self.cashier = _make_employee(self.business, 'EMP-EXP1', EmployeeProfile.RoleType.CASHIER)
    self.pos = _employee_client(self.cashier, self.business)

    resp = self.pos.post(POS_OPEN, {'opening_cash_amount': '1000.00'}, format='json')
    self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
    self.session = CashSession.objects.get(business=self.business, status=CashSession.Status.OPEN)

  # ── helpers ─────────────────────────────────────────────────────────────

  @staticmethod
  def _business(name: str) -> Business:
    business = Business.objects.create(name=name, default_service='gestion', status='active')
    Subscription.objects.create(business=business, plan='pro', status='active')
    return business

  @staticmethod
  def _gestion_client(user, business: Business, role: str = 'owner') -> APIClient:
    Membership.objects.get_or_create(user=user, business=business, defaults={'role': role})
    client = APIClient()
    client.force_authenticate(user=user)
    client.cookies['bid'] = str(business.id)
    return client

  def _sale(self, payments: list[tuple[str, str]], *, session=None, business=None) -> Sale:
    """Venta con sus líneas de pago (cash.Payment), como la crea el POS."""
    business = business or self.business
    session = session or self.session
    total = sum((D(amount) for _, amount in payments), D('0'))
    primary = max(payments, key=lambda p: D(p[1]))[0]
    sale = Sale.objects.create(
      business=business,
      number=Sale.objects.filter(business=business).count() + 1,
      status=Sale.Status.COMPLETED,
      payment_method=Sale.PaymentMethod.CASH if primary == 'cash' else Sale.PaymentMethod.OTHER,
      subtotal=total,
      discount=D('0'),
      total=total,
      cash_session=session,
    )
    SaleItem.objects.create(
      sale=sale, product=None, product_name_snapshot='Membrana',
      quantity=D('1'), unit_price=total, line_total=total,
    )
    for method, amount in payments:
      Payment.objects.create(business=business, sale=sale, session=session, method=method, amount=D(amount))
    return sale

  def _post_movement(self, client, url, **data):
    if url == GESTION_MOVEMENTS:
      data.setdefault('session_id', str(self.session.id))
    resp = client.post(url, data, format='json')
    self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
    return resp

  def _load_scenario(self):
    self._sale([('cash', '1200.00')])
    self._sale([('other', '1800.00')])
    # Manuales en efectivo: uno por Gestión, otro por POS.
    self._post_movement(self.gestion, GESTION_MOVEMENTS, movement_type='in', category='deposit', method='cash', amount='300.00')
    self._post_movement(self.pos, POS_MOVEMENTS, movement_type='out', category='expense', method='cash', amount='100.00')
    # Manuales no efectivo: siguen registrados pero no tocan el cajón.
    self._post_movement(self.pos, POS_MOVEMENTS, movement_type='in', category='deposit', method='transfer', amount='500.00')
    self._post_movement(self.gestion, GESTION_MOVEMENTS, movement_type='out', category='expense', method='other', amount='200.00')

  # ── escenario ───────────────────────────────────────────────────────────

  def test_service_formula(self):
    self._load_scenario()
    totals = compute_session_totals(self.session)
    self.assertEqual(totals['cash_expected_total'], D('2400.00'))
    self.assertEqual(totals['cash_payments_total'], D('1200.00'))
    self.assertEqual(totals['payments_total'], D('3000.00'))
    self.assertEqual(totals['payments_by_method'], {'cash': D('1200.00'), 'other': D('1800.00')})
    # Registro completo vs. parte en efectivo.
    self.assertEqual(totals['movements_in_total'], D('800.00'))
    self.assertEqual(totals['movements_out_total'], D('300.00'))
    self.assertEqual(totals['movements_cash_in_total'], D('300.00'))
    self.assertEqual(totals['movements_cash_out_total'], D('100.00'))
    # Los cuatro movimientos siguen guardados con su medio.
    self.assertEqual(
      sorted(self.session.movements.values_list('movement_type', 'method', 'amount')),
      sorted([
        ('in', 'cash', D('300.00')), ('out', 'cash', D('100.00')),
        ('in', 'transfer', D('500.00')), ('out', 'other', D('200.00')),
      ]),
    )

  def test_same_expected_in_pos_gestion_and_report(self):
    self._load_scenario()

    pos = self.pos.get(POS_CURRENT)
    self.assertEqual(pos.status_code, status.HTTP_200_OK, pos.data)
    pos_totals = pos.data['session']['totals'] if 'session' in pos.data else pos.data['totals']
    self.assertEqual(D(str(pos_totals['cash_expected_total'])), D('2400.00'))
    self.assertEqual(D(str(pos_totals['total_in'])), D('800.00'))
    self.assertEqual(D(str(pos_totals['total_out'])), D('300.00'))
    self.assertEqual(D(str(pos_totals['cash_in'])), D('300.00'))
    self.assertEqual(D(str(pos_totals['cash_out'])), D('100.00'))

    gestion = self.gestion.get(_summary_url(self.session.id))
    self.assertEqual(gestion.status_code, status.HTTP_200_OK, gestion.data)
    self.assertEqual(D(str(gestion.data['totals']['cash_expected_total'])), D('2400.00'))

    report = self.gestion.get(_closure_url(self.session.id))
    self.assertEqual(report.status_code, status.HTTP_200_OK, report.data)
    breakdown = report.data['expected_breakdown']
    self.assertEqual(breakdown, {
      'saldo_inicial': '1000.00',
      'cash_sales_total': '1200.00',
      'cash_movements_in_total': '300.00',
      'cash_movements_out_total': '100.00',
      'expected_cash': '2400.00',
    })
    # El detalle sigue listando los movimientos no efectivo con su medio.
    self.assertEqual(
      sorted((m['movement_type'], m['method']) for m in report.data['movements']),
      sorted([('in', 'cash'), ('out', 'cash'), ('in', 'transfer'), ('out', 'other')]),
    )

  def test_pos_close_with_2400_counted_has_zero_difference(self):
    self._load_scenario()
    resp = self.pos.post(POS_CLOSE, {'closing_cash_counted': '2400.00'}, format='json')
    self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
    self.session.refresh_from_db()
    self.assertEqual(self.session.expected_cash_total, D('2400.00'))
    self.assertEqual(self.session.difference_amount, D('0.00'))
    # El cierre guardado y el reporte coinciden.
    report = self.gestion.get(_closure_url(self.session.id))
    self.assertEqual(report.data['expected_cash'], '2400.00')
    self.assertEqual(report.data['expected_breakdown']['expected_cash'], '2400.00')

  def test_gestion_close_with_2400_counted_has_zero_difference(self):
    self._load_scenario()
    resp = self.gestion.post(_close_url(self.session.id), {'closing_cash_counted': '2400.00'}, format='json')
    self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
    self.session.refresh_from_db()
    self.assertEqual(self.session.expected_cash_total, D('2400.00'))
    self.assertEqual(self.session.difference_amount, D('0.00'))

  # ── ventas divididas, anulaciones, históricos ─────────────────────────────

  def test_split_sale_counts_only_its_cash_line_once(self):
    self._sale([('cash', '300.00'), ('other', '500.00')])
    totals = compute_session_totals(self.session)
    self.assertEqual(totals['cash_expected_total'], D('1300.00'))
    self.assertEqual(totals['payments_total'], D('800.00'))
    self.assertEqual(totals['sales_count'], 1)
    self.assertEqual(totals['pending_sales_count'], 0)

  def test_cancelled_sale_keeps_existing_rule(self):
    """Regla vigente (no cambia en este bloque): anular una venta no borra sus
    pagos y compute_session_totals no filtra por estado de venta, así que el
    pago en efectivo sigue en el esperado. El arqueo refleja el efectivo que
    entró; la devolución, si la hay, es un egreso manual."""
    sale = self._sale([('cash', '1200.00')])
    Sale.objects.filter(pk=sale.pk).update(status=Sale.Status.CANCELLED)
    totals = compute_session_totals(self.session)
    self.assertEqual(totals['cash_expected_total'], D('2200.00'))

  def test_blank_or_unknown_movement_method_is_not_cash(self):
    """Medio vacío/desconocido (solo posible por escritura directa): queda en
    el registro, pero no se convierte en efectivo."""
    for method in ('', 'legacy_unknown'):
      CashMovement.objects.create(
        business=self.business, session=self.session,
        movement_type=CashMovement.MovementType.IN, method=method, amount=D('50.00'),
      )
    totals = compute_session_totals(self.session)
    self.assertEqual(totals['movements_in_total'], D('100.00'))
    self.assertEqual(totals['movements_cash_in_total'], D('0'))
    self.assertEqual(totals['cash_expected_total'], D('1000.00'))

  def test_closed_session_keeps_stored_expected(self):
    """Un cierre guardado no se reescribe: expected_cash_total y difference
    quedan como se calcularon al cerrar aunque la fórmula cambie."""
    self.session.status = CashSession.Status.CLOSED
    self.session.expected_cash_total = D('1500.00')  # p. ej. calculado con la fórmula anterior
    self.session.closing_cash_counted = D('1500.00')
    self.session.difference_amount = D('0.00')
    self.session.save()
    CashMovement.objects.create(
      business=self.business, session=self.session,
      movement_type=CashMovement.MovementType.IN, method='transfer', amount=D('500.00'),
    )
    report = self.gestion.get(_closure_url(self.session.id))
    self.assertEqual(report.status_code, status.HTTP_200_OK, report.data)
    self.assertEqual(report.data['expected_cash'], '1500.00')
    self.assertEqual(report.data['difference'], '0.00')
    # El desglose sí se recalcula con la fórmula vigente.
    self.assertEqual(report.data['expected_breakdown']['expected_cash'], '1000.00')
    self.session.refresh_from_db()
    self.assertEqual(self.session.expected_cash_total, D('1500.00'))

  # ── aislamiento y permisos ──────────────────────────────────────────────

  def test_other_business_is_isolated(self):
    self._load_scenario()
    other = self._business('Otra Caja')
    other_user = get_user_model().objects.create_user(
      username='otra-owner', email='otra-owner@example.com', password='pass1234',
    )
    other_gestion = self._gestion_client(other_user, other)
    other_cashier = _make_employee(other, 'EMP-EXP2', EmployeeProfile.RoleType.CASHIER)
    other_pos = _employee_client(other_cashier, other)
    other_pos.post(POS_OPEN, {'opening_cash_amount': '10.00'}, format='json')
    other_pos.post(POS_MOVEMENTS, {'movement_type': 'in', 'method': 'cash', 'amount': '7.00'}, format='json')

    # Nuestro esperado no cambia con los movimientos del otro negocio.
    self.assertEqual(compute_session_totals(self.session)['cash_expected_total'], D('2400.00'))
    other_session = CashSession.objects.get(business=other, status=CashSession.Status.OPEN)
    self.assertEqual(compute_session_totals(other_session)['cash_expected_total'], D('17.00'))

    # Ni Gestión ni reportes del otro negocio ven nuestra sesión.
    self.assertEqual(other_gestion.get(_summary_url(self.session.id)).status_code, status.HTTP_404_NOT_FOUND)
    self.assertEqual(other_gestion.get(_closure_url(self.session.id)).status_code, status.HTTP_404_NOT_FOUND)
    # Un movimiento por Gestión no puede apuntar a la sesión de otro negocio.
    resp = other_gestion.post(
      GESTION_MOVEMENTS,
      {'session_id': str(self.session.id), 'movement_type': 'in', 'method': 'cash', 'amount': '1.00'},
      format='json',
    )
    self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

  def test_role_without_movement_capability_cannot_change_expected(self):
    server = _make_employee(self.business, 'EMP-EXP3', EmployeeProfile.RoleType.SERVER)
    resp = _employee_client(server, self.business).post(
      POS_MOVEMENTS, {'movement_type': 'in', 'method': 'cash', 'amount': '99.00'}, format='json',
    )
    self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
    self.assertEqual(compute_session_totals(self.session)['cash_expected_total'], D('1000.00'))
