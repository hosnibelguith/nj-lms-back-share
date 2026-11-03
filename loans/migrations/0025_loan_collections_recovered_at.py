from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('loans', '0024_loan_pricing_snapshot')]
    operations = [migrations.AddField(
        model_name='loan', name='collections_recovered_at',
        field=models.DateTimeField(null=True, blank=True),
    )]
