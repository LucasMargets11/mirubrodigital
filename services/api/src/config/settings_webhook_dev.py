"""Proceso dedicado al webhook de TusFacturasAPP API DEV (solo desarrollo local).

Lo único que se expone por el túnel: una ruta, DEBUG=False (sin páginas de
diagnóstico ni listados de rutas), sin admin, sin sesiones, sin el resto de la
API. Se niega a arrancar contra una base que no sea local.

    python manage.py runserver 127.0.0.1:8766 --noreload --settings=config.settings_webhook_dev
"""
import os

from django.core.exceptions import ImproperlyConfigured

from .settings import *  # noqa: F401,F403
from .settings import DATABASES

DEBUG = False
ROOT_URLCONF = 'config.urls_webhook_dev'
FISCAL_DEV_WEBHOOK_RECEIVER = True
# settings.py lo vacía con DEBUG=False; aquí se lee explícitamente.
FISCAL_DEV_CREDENTIALS_FILE = os.getenv('FISCAL_DEV_CREDENTIALS_FILE', '')
FISCAL_DEV_EMISSION_ENABLED = False
FISCAL_DEV_CASH_SAME_DAY_DUE_DATE = False
FISCAL_DEV_BILLING_PERIOD_ISSUE_DATE = False
# Este proceso no llama al proveedor: sin URL ni CA del proveedor falso.
FISCAL_DEV_PROVIDER_CA_FILE = ''
FISCAL_PROVIDER_BASE_URL = 'https://www.tusfacturas.app/app/api/v2'

# Solo lo necesario para recibir y guardar: ni CORS, ni sesiones, ni CSRF, ni auth.
MIDDLEWARE = ['django.middleware.security.SecurityMiddleware']
SECURE_SSL_REDIRECT = False  # TLS termina en el túnel; el proceso escucha en 127.0.0.1
ADMINS = []  # sin correos de error (incluirían cabeceras)
# El admin sigue instalado (modelos compartidos) pero no tiene ruta en este proceso.
SILENCED_SYSTEM_CHECKS = ['admin.E408', 'admin.E409', 'admin.E410']

_public_host = os.getenv('FISCAL_DEV_WEBHOOK_PUBLIC_HOST', '').strip().lower()
ALLOWED_HOSTS = ['127.0.0.1', 'localhost'] + ([_public_host] if _public_host else [])

if DATABASES['default'].get('HOST') not in ('127.0.0.1', 'localhost'):
    raise ImproperlyConfigured('El receptor de webhooks DEV solo corre contra una base local.')
if not FISCAL_DEV_CREDENTIALS_FILE:
    raise ImproperlyConfigured('Falta FISCAL_DEV_CREDENTIALS_FILE (token del webhook).')

# Registro mínimo: método, ruta y estado (runserver). Nunca cabeceras ni cuerpo.
LOGGING = {
    'version': 1,
    'disable_existing_loggers': True,
    'handlers': {'console': {'class': 'logging.StreamHandler'}},
    'loggers': {
        'django.server': {'handlers': ['console'], 'level': 'INFO', 'propagate': False},
        'django.request': {'handlers': ['console'], 'level': 'ERROR', 'propagate': False},
    },
}
