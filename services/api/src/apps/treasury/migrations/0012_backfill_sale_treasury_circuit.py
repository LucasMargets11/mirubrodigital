"""T2b: marca el circuito de Tesorería de las ventas existentes.

`sales.0010` agrega `Sale.treasury_circuit` con default `legacy_total`: toda
venta existente queda, explícitamente, en el circuito anterior (ingreso al
vender). Esta migración solo pasa a `per_payment` las ventas que ya se
registraron por línea de pago (T2): las que tienen alguna transacción con
`sale_payment`. Una venta sin movimientos NO se mueve de circuito: la
ausencia de movimientos no prueba nada (puede ser configuración incompleta).

Reversible: la vuelta atrás deja todo en `legacy_total`.
"""
from django.db import migrations


def forwards(apps, schema_editor):
    Sale = apps.get_model('sales', 'Sale')
    Transaction = apps.get_model('treasury', 'Transaction')
    SaleTreasuryIssue = apps.get_model('treasury', 'SaleTreasuryIssue')
    per_line = Transaction.objects.filter(sale_payment__isnull=False).values_list('sale_payment__sale_id', flat=True)
    # Una venta marcada como incompleta (T2.1) también es del circuito nuevo.
    flagged = SaleTreasuryIssue.objects.values_list('sale_id', flat=True)
    Sale.objects.filter(pk__in=per_line).update(treasury_circuit='per_payment')
    Sale.objects.filter(pk__in=flagged).update(treasury_circuit='per_payment')


def backwards(apps, schema_editor):
    Sale = apps.get_model('sales', 'Sale')
    Sale.objects.update(treasury_circuit='legacy_total')


class Migration(migrations.Migration):

    dependencies = [
        ('treasury', '0011_sale_treasury_issue'),
        ('sales', '0010_treasury_circuit'),
        ('cash', '0010_payment_client_payment_id'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
