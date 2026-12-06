# Bloque OT: «Otro» del POS deja de guardarse como `account`
# («Cuenta corriente») y usa su propio valor `other`.
#
# Solo cambia los choices de los campos (sin SQL de datos ni de esquema en
# PostgreSQL: CharField(max_length=16) no cambia). No reclasifica pagos
# históricos: los `account` existentes siguen siendo `account`.

from django.db import migrations, models


METHOD_CHOICES = [
    ('cash', 'Efectivo'),
    ('debit', 'Débito'),
    ('credit', 'Crédito'),
    ('transfer', 'Transferencia'),
    ('wallet', 'Billetera'),
    ('account', 'Cuenta corriente'),
    ('other', 'Otro'),
]


class Migration(migrations.Migration):

    dependencies = [
        ('cash', '0008_payment_session_nullable'),
    ]

    operations = [
        migrations.AlterField(
            model_name='cashmovement',
            name='method',
            field=models.CharField(choices=METHOD_CHOICES, default='cash', max_length=16),
        ),
        migrations.AlterField(
            model_name='payment',
            name='method',
            field=models.CharField(choices=METHOD_CHOICES, max_length=16),
        ),
    ]
