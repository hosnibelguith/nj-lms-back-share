"""Remove legacy deferral fees from loan totals while retaining fee records.

Old deferrals added $35 to fee/total/balance, and paid fees reduced balance.
Keep the receipt/charge evidence; only remove the fee's net contribution.
"""
from decimal import Decimal

from django.db import migrations


def separate_deferral_fees(apps, schema_editor):
    Payment = apps.get_model('loans', 'Payment')
    Loan = apps.get_model('loans', 'Loan')
    ActivityHistory = apps.get_model('activity', 'ActivityHistory')
    alias = schema_editor.connection.alias
    action = 'separate_legacy_deferral_fees_v1'
    fees = Payment.objects.using(alias).filter(amount=Decimal('35.00'), notes__startswith='Deferral fee')
    for loan_id in fees.order_by().values_list('loan_id', flat=True).distinct():
        if ActivityHistory.objects.using(alias).filter(loan_id=loan_id, metadata__action=action).exists():
            continue
        loan = Loan.objects.using(alias).get(pk=loan_id)
        rows = list(fees.filter(loan_id=loan_id))
        total = sum((row.amount for row in rows), Decimal('0.00'))
        unpaid = sum((row.amount for row in rows if row.status != 'completed'), Decimal('0.00'))
        before = {name: str(getattr(loan, name)) for name in ('fee', 'total_amount', 'balance')}
        # Do not silently manufacture a balance for already-inconsistent history.
        if loan.fee < total or loan.total_amount < total or loan.balance < unpaid:
            raise RuntimeError(f'Loan {loan_id} needs deferral fee reconciliation before migration 0030.')
        Loan.objects.using(alias).filter(pk=loan_id).update(
            fee=loan.fee - total, total_amount=loan.total_amount - total, balance=loan.balance - unpaid,
        )
        ActivityHistory.objects.using(alias).create(
            customer_id=loan.customer_id, loan_id=loan_id, type='system', created_by='system',
            title='Deferral fees separated from loan balance',
            description='Legacy $35 deferral fees are tracked separately and no longer count as loan repayments.',
            metadata={'action': action, 'before': before,
                      'fee_total_removed': str(total), 'unpaid_fee_balance_removed': str(unpaid),
                      'payment_ids': [str(row.pk) for row in rows]},
        )


class Migration(migrations.Migration):
    dependencies = [('loans', '0031_seed_canadian_bank_holidays'), ('activity', '0001_initial')]
    operations = [migrations.RunPython(separate_deferral_fees)]
