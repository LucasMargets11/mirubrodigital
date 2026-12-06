from django.apps import AppConfig


class AccountsConfig(AppConfig):
  default_auto_field = 'django.db.models.BigAutoField'
  name = 'apps.accounts'

  def ready(self):
    from apps.accounts import checks  # noqa: F401  (registra los checks de deploy)
