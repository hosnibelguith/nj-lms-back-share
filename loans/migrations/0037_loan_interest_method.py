from django.db import migrations, models


class Migration(migrations.Migration):
    """Existing loans keep the interest method they were priced and signed with.

    New applications opt in to flat daily interest on the initial balance
    (principal + financed brokerage) when they are created.
    """

    dependencies = [('loans', '0036_backfill_renewal_source')]

    operations = [
        migrations.AddField(
            model_name='loan',
            name='interest_method',
            field=models.CharField(
                choices=[
                    ('initial_balance', 'Flat daily interest on the initial balance'),
                    ('remaining_balance', 'Daily interest on the remaining balance (legacy)'),
                ],
                default='remaining_balance',
                max_length=20,
            ),
        ),
    ]
