"""ADMIN-AUTH-01G — chequeos de despliegue de la autenticación de Platform Admin."""
from django.conf import settings
from django.core.checks import Warning, register


@register('security', deploy=True)
def check_admin_mfa_bootstrap(app_configs=None, **kwargs):
    """`manage.py check --deploy`: el bootstrap de MFA (login sin segundo
    factor para el primer enrolamiento) no debe quedar encendido en
    producción. Igual se cierra solo apenas un staff tiene MFA activo
    (`is_mfa_bootstrap_open`), pero se reabre si todos lo pierden."""
    if getattr(settings, 'MFA_BOOTSTRAP_ENABLED', False) and not settings.DEBUG:
        return [Warning(
            'MFA_BOOTSTRAP_ENABLED=true con DEBUG=false.',
            hint=(
                'Habilitarlo solo durante el enrolamiento del primer superadmin y '
                'volver a MFA_BOOTSTRAP_ENABLED=false (o quitar la variable).'
            ),
            id='accounts.W001',
        )]
    return []
