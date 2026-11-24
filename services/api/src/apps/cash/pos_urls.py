"""
URL patterns for POS cash operative endpoints.
All routes are prefixed with /api/v1/pos/cash/
"""
from django.urls import path

from .pos_views import (
    PosCashCurrentCloseView,
    PosCashCurrentSalesView,
    PosCashCurrentView,
    PosCashMovementView,
    PosCashOpenView,
    PosCashRegistersView,
)

urlpatterns = [
    path('open/',              PosCashOpenView.as_view(),         name='pos-cash-open'),
    path('current/',           PosCashCurrentView.as_view(),      name='pos-cash-current'),
    path('current/close/',     PosCashCurrentCloseView.as_view(), name='pos-cash-current-close'),
    path('current/movements/', PosCashMovementView.as_view(),     name='pos-cash-movement-create'),
    path('current/sales/',     PosCashCurrentSalesView.as_view(), name='pos-cash-current-sales'),
    path('registers/',         PosCashRegistersView.as_view(),    name='pos-cash-registers'),
]
