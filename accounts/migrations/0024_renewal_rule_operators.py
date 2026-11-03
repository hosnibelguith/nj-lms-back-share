from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0023_applications_ibv_policy"),
    ]

    operations = [
        migrations.AddField(
            model_name="lender",
            name="renewal_rule_operators",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
