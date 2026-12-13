from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    """La confirmación «PDV configurado para productos» pasa a ser «la
    configuración del PDV es la declarada», y se guarda cuál fue."""

    dependencies = [('fiscal', '0004_pos_billing_scope')]

    operations = [
        migrations.RemoveConstraint(model_name='devemissionauthorization', name='fiscal_dev_authorization_attested'),
        migrations.RenameField(model_name='devemissionauthorization', old_name='products_configured_confirmed',
                               new_name='billing_scope_confirmed'),
        migrations.AddField(model_name='devemissionauthorization', name='billing_scope',
                            field=models.CharField(blank=True, default='', max_length=24)),
        migrations.AddConstraint(
            model_name='devemissionauthorization',
            constraint=models.CheckConstraint(
                check=Q(plan_api_dev_confirmed=True, arca_not_linked_confirmed=True,
                        responsable_inscripto_confirmed=True, billing_scope_confirmed=True),
                name='fiscal_dev_authorization_attested'),
        ),
    ]
