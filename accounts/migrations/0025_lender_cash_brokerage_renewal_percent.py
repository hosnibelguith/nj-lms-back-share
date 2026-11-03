from decimal import Decimal

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0024_renewal_rule_operators'),
    ]

    operations = [
        migrations.AddField(
            model_name='lender',
            name='renewal_min_cash_brokerage_repayment_percent',
            field=models.DecimalField(
                decimal_places=2,
                default=Decimal('0.00'),
                max_digits=6,
            ),
        ),
    ]
