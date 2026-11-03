from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0019_lender_require_government_id'),
    ]

    operations = [
        migrations.AddField(
            model_name='lender',
            name='payment_application_order',
            field=models.CharField(
                choices=[
                    ('fees_interest_first', 'Fees and interest, then principal'),
                    ('principal_first', 'Principal, then fees and interest'),
                ],
                default='fees_interest_first',
                max_length=32,
            ),
        ),
    ]
