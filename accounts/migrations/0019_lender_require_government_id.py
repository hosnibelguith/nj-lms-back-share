from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0018_customer_list_source")]
    operations = [migrations.AddField(
        model_name="lender", name="require_government_id",
        field=models.BooleanField(default=True),
    )]
