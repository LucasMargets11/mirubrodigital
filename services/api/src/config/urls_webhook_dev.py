"""Una sola ruta: el webhook DEV de TusFacturasAPP. Todo lo demás, 404."""
from django.urls import path

from apps.fiscal.dev_webhook import DevTusFacturasWebhookView

WEBHOOK_PATH = 'api/v1/fiscal/dev/webhooks/tusfacturas/'

urlpatterns = [
    path(WEBHOOK_PATH, DevTusFacturasWebhookView.as_view(), name='dev-webhook-tusfacturas'),
]
