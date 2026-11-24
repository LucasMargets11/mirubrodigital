from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    AccountViewSet, TransactionCategoryViewSet, TransactionViewSet,
    ExpenseTemplateViewSet, ExpenseViewSet, EmployeeViewSet, PayrollPaymentViewSet,
    FixedExpenseViewSet, FixedExpensePeriodViewSet, TreasurySettingsViewSet, BudgetViewSet,
    DashboardFinanceSummaryView, ExpenseDocumentViewSet
)

from .sale_issue_views import SaleTreasuryIssueListView, SaleTreasuryIssueRecoverView

router = DefaultRouter()
router.register(r'accounts', AccountViewSet)
router.register(r'categories', TransactionCategoryViewSet)
router.register(r'transactions', TransactionViewSet)
router.register(r'expense-templates', ExpenseTemplateViewSet)
router.register(r'expenses', ExpenseViewSet)
router.register(r'employees', EmployeeViewSet)
router.register(r'payroll-payments', PayrollPaymentViewSet)
router.register(r'fixed-expenses', FixedExpenseViewSet)
router.register(r'fixed-expense-periods', FixedExpensePeriodViewSet)
router.register(r'settings', TreasurySettingsViewSet, basename='treasury-settings')
router.register(r'budgets', BudgetViewSet)
router.register(r'dashboard', DashboardFinanceSummaryView, basename='treasury-dashboard')
router.register(r'expense-documents', ExpenseDocumentViewSet)

urlpatterns = [
    # T2.1: ventas con Tesorería incompleta y su recuperación.
    path('sale-issues/', SaleTreasuryIssueListView.as_view(), name='treasury-sale-issues'),
    path('sale-issues/<uuid:sale_id>/recover/', SaleTreasuryIssueRecoverView.as_view(), name='treasury-sale-issue-recover'),
    path('', include(router.urls)),
]
