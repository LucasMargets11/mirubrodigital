from django.apps import AppConfig


class FiscalConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.fiscal'
    verbose_name = 'Facturación electrónica'

    def ready(self):
        from . import checks  # noqa: F401  (registra el chequeo de la clave)
