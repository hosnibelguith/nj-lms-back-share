from django.db import migrations


def seed_canadian_bank_holidays(apps, schema_editor):
    from loans.business_calendar import ensure_canadian_bank_holidays

    ensure_canadian_bank_holidays(apps.get_model("loans", "BankHoliday"))


def remove_seeded_canadian_bank_holidays(apps, schema_editor):
    from loans.business_calendar import MANAGED_HOLIDAY_YEARS, canadian_bank_holidays

    holiday = apps.get_model("loans", "BankHoliday")
    dates = [
        holiday_date
        for year in MANAGED_HOLIDAY_YEARS
        for holiday_date, _name in canadian_bank_holidays(year)
    ]
    holiday.objects.filter(date__in=dates).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("loans", "0030_reconcile_account_history"),
    ]

    operations = [
        migrations.RunPython(
            seed_canadian_bank_holidays,
            remove_seeded_canadian_bank_holidays,
        ),
    ]
