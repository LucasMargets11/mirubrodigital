"""PROD-14 PR 3: callbacks públicos de Meta (ver meta_callback_views)."""
from django.urls import path

from .meta_callback_views import MetaDataDeletionStatusView, MetaDataDeletionView, MetaDeauthorizeView

urlpatterns = [
    path('deauthorize/', MetaDeauthorizeView.as_view(), name='meta-deauthorize'),
    path('data-deletion/', MetaDataDeletionView.as_view(), name='meta-data-deletion'),
    path('data-deletion/<str:code>/', MetaDataDeletionStatusView.as_view(), name='meta-data-deletion-status'),
]
