from django.conf import settings
from django.urls import path

from . import views

app_name = 'fiscal'

urlpatterns = [
    path('readiness/', views.FiscalReadinessView.as_view(), name='readiness'),
    path('settings/', views.FiscalSettingsView.as_view(), name='settings'),
    path('points-of-sale/', views.FiscalPointOfSaleListView.as_view(), name='points-of-sale'),
    path('points-of-sale/<int:pk>/credentials/', views.FiscalPointOfSaleCredentialsView.as_view(), name='pos-credentials'),
    path('products/<uuid:product_id>/', views.ProductFiscalDataView.as_view(), name='product-fiscal-data'),
    path('sales/<uuid:sale_id>/prepare-invoice/', views.SalePrepareInvoiceView.as_view(), name='sale-prepare-invoice'),
    path('sales/<uuid:sale_id>/vouchers/', views.SaleVoucherListView.as_view(), name='sale-vouchers'),
    path('vouchers/<uuid:voucher_id>/', views.VoucherDetailView.as_view(), name='voucher-detail'),
    path('vouchers/<uuid:voucher_id>/review/', views.VoucherReviewView.as_view(), name='voucher-review'),
    # Emisión simulada en API DEV (incremento 3). Sin DEBUG responden 404; además
    # exigen ambiente DEV e interruptor. Ninguna llama al proveedor.
    path('vouchers/<uuid:voucher_id>/dev-authorization/', views.VoucherDevAuthorizationView.as_view(),
         name='voucher-dev-authorization'),
    path('vouchers/<uuid:voucher_id>/dev-emission-requests/', views.VoucherDevEmissionRequestView.as_view(),
         name='voucher-dev-emission-requests'),
    path('dev-emission-requests/<uuid:request_id>/', views.DevEmissionRequestDetailView.as_view(),
         name='dev-emission-request-detail'),
    path('vouchers/<uuid:voucher_id>/reconcile/', views.VoucherReconcileView.as_view(), name='voucher-reconcile'),
]

# Solo desarrollo: receptor de webhooks de API DEV. Con DEBUG=False la ruta no
# existe; además la vista responde 404 sin token cargado en el archivo privado.
if settings.DEBUG:
    from .dev_webhook import DevTusFacturasWebhookView


    urlpatterns.append(
        path('dev/webhooks/tusfacturas/', DevTusFacturasWebhookView.as_view(), name='dev-webhook-tusfacturas'),
    )
