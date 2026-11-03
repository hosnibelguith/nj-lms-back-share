from decimal import Decimal

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0020_lender_payment_application_order'),
    ]

    operations = [
        migrations.AddField(
            model_name='lender',
            name='renewals_enabled',
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name='lender',
            name='renewal_max_remaining_payments',
            field=models.PositiveSmallIntegerField(default=1),
        ),
        migrations.AddField(
            model_name='lender',
            name='renewal_min_repayment_percent',
            field=models.DecimalField(
                decimal_places=2,
                default=Decimal('1.00'),
                max_digits=6,
            ),
        ),
        migrations.AddField(
            model_name='lender',
            name='renewal_percentage_basis',
            field=models.CharField(
                choices=[('cash_principal', 'Original cash principal only')],
                default='cash_principal',
                max_length=32,
            ),
        ),
        migrations.AddField(
            model_name='lender',
            name='renewal_stop_payment_policy',
            field=models.CharField(
                choices=[('block', 'Block'), ('allow', 'Allow')],
                default='block',
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name='lender',
            name='renewal_history_scope',
            field=models.CharField(
                choices=[
                    ('current_loan', 'Current loan'),
                    ('all_loans', 'All previous loans'),
                ],
                default='current_loan',
                max_length=32,
            ),
        ),
        migrations.AddField(
            model_name='lender',
            name='renewal_processing_policy',
            field=models.CharField(
                choices=[('block', 'Block'), ('allow', 'Allow')],
                default='block',
                max_length=16,
            ),
        ),
    ]
