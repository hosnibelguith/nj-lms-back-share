"""Recognize existing paid-off renewals from their recorded creation activity."""
from uuid import UUID
from django.db import migrations


def backfill(apps, schema_editor):
    Loan = apps.get_model('loans', 'Loan')
    Activity = apps.get_model('activity', 'ActivityHistory')
    database = schema_editor.connection.alias
    events = Activity.objects.using(database).filter(
        metadata__action='start_paid_off_renewal', loan__isnull=False,
        loan__renewal_source_loan__isnull=True,
    ).values_list('loan_id', 'customer_id', 'metadata')
    for loan_id, customer_id, metadata in events.iterator():
        try:
            source_id = UUID(str(metadata.get('paid_off_loan_id')))
        except (TypeError, ValueError, AttributeError):
            continue
        if source_id == loan_id:
            continue
        if Loan.objects.using(database).filter(pk=source_id, customer_id=customer_id, status='paid_off').exists():
            Loan.objects.using(database).filter(
                pk=loan_id, customer_id=customer_id, renewal_source_loan__isnull=True,
                previous_loan__isnull=True,
            ).update(renewal_source_loan_id=source_id)


class Migration(migrations.Migration):
    dependencies = [('loans', '0035_renewal_source_loan'), ('activity', '0001_initial')]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
