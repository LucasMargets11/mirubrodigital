# Instancia del agente dedicada a un negocio (nullable = compartida; sin backfill:
# las instancias existentes siguen compartidas).
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('business', '0029_reception_service_choices'),
        ('leads', '0017_agent_channel_meta_verification'),
    ]

    operations = [
        migrations.AddField(
            model_name='agentinstance',
            name='dedicated_business',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                related_name='dedicated_agent_instances', to='business.business',
            ),
        ),
    ]
