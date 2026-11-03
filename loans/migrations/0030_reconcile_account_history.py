"""Preserve evidenced historical charges and receipt allocations without moving money."""
from decimal import Decimal
import re

from django.db import migrations
from django.utils import timezone


def reconcile(apps, schema_editor):
    from loans.daily_interest import Event, calculate

    alias = schema_editor.connection.alias
    Loan = apps.get_model('loans', 'Loan')
    Payment = apps.get_model('loans', 'Payment')
    Collection = apps.get_model('loans', 'CollectionPayment')
    Charge = apps.get_model('loans', 'LoanCharge')
    Entry = apps.get_model('loans', 'LoanAccountEntry')

    def day(value):
        return timezone.localtime(value).date()

    for loan in Loan.objects.using(alias).filter(funded_at__isnull=False).select_related('formula').iterator():
        payments = list(Payment.objects.using(alias).filter(loan_id=loan.pk))
        collections = list(Collection.objects.using(alias).filter(loan_id=loan.pk))
        by_id = {str(item.pk): item for item in collections}
        for payment in payments:
            if payment.status == 'cancelled':
                continue
            current = None
            for line in (payment.notes or '').splitlines():
                match = re.fullmatch(r'Collection failure id: ([\w-]+)', line.strip())
                if match:
                    current = by_id.get(match.group(1))
                elif current and current.returned_at and line.startswith('NSF fee: $'):
                    try:
                        amount = Decimal(line[len('NSF fee: $'):])
                    except ArithmeticError:
                        continue
                    if amount.is_finite() and amount >= 0:
                        Charge.objects.using(alias).get_or_create(
                            loan_id=loan.pk, source_key=f'fee:{current.pk}',
                            defaults={'kind': 'nsf', 'amount': amount,
                                      'effective_date': day(current.returned_at),
                                      'collection_id': current.pk, 'description': 'Historical NSF fee'},
                        )
            if payment.status != 'cancelled' and (payment.notes or '').startswith('Deferral fee'):
                Charge.objects.using(alias).get_or_create(
                    loan_id=loan.pk, source_key=f'deferral:{payment.pk}',
                    defaults={'kind': 'administrative', 'amount': payment.amount,
                              'effective_date': day(payment.created_at), 'payment_id': payment.pk,
                              'description': 'Historical deferral fee'},
                )
        events, represented, processors = [], set(), {}
        incomplete = False
        for item in collections:
            if not item.settled_at:
                continue
            key = f'collection:{item.pk}'
            events.append(Event(day(item.settled_at), key, 'receipt', item.amount,
                                application_order=item.payment_application_order or 'fees_interest_first',
                                sequence=item.settled_at.isoformat()))
            represented.add(item.payment_id)
            processors[key] = item.processor
            if item.status in ('failed', 'returned', 'rejected'):
                if not item.returned_at:
                    incomplete = True
                    continue
                reverse_key = f'return:{item.pk}'
                events.append(Event(max(day(item.settled_at), day(item.returned_at)), reverse_key,
                                    'reversal', item.amount, key, sequence=item.returned_at.isoformat()))
                processors[reverse_key] = item.processor
        for payment in payments:
            if payment.status != 'completed' or payment.pk in represented:
                continue
            key = f'payment:{payment.pk}'
            effective = payment.original_date or payment.scheduled_date
            if payment.type not in ('manual', 'etransfer', 'rebate'):
                if not payment.processed_at:
                    incomplete = True
                    continue
                effective = day(payment.processed_at)
            events.append(Event(effective, key, 'receipt', payment.amount,
                                application_order=payment.payment_application_order or 'fees_interest_first',
                                sequence=(payment.processed_at or payment.created_at).isoformat()))
            processors[key] = 'manual'
        for charge in Charge.objects.using(alias).filter(loan_id=loan.pk):
            charged_at = by_id[str(charge.collection_id)].returned_at if charge.collection_id else charge.created_at
            events.append(Event(charge.effective_date, charge.source_key, 'fee', charge.amount,
                                sequence=charged_at.isoformat() if charged_at else ''))
        if incomplete or any(event.date < day(loan.funded_at) for event in events):
            continue  # Preserve source records; the UI explains missing evidence.
        rate = loan.pricing_interest_percent
        brokerage = loan.pricing_brokerage_percent
        if rate is None:
            if not loan.formula_id:
                continue
            rate = loan.formula.repayment_percent
        if brokerage is None:
            brokerage = loan.formula.brokerage_percent if loan.formula_id else Decimal('0')
        result = calculate(
            principal=loan.principal, brokerage=(loan.principal * brokerage / 100).quantize(Decimal('.01')),
            annual_rate=rate, funded_date=day(loan.funded_at), as_of=timezone.localdate(), events=events,
        )
        for event in result['account_history']:
            Entry.objects.using(alias).get_or_create(
                loan_id=loan.pk, event_key=event['event_id'],
                defaults={'effective_date': event['date'], 'kind': event['kind'], 'amount': event['amount'],
                          'allocations': event['allocations'], 'balance_after': event['balance_after'],
                          'application_order': event['application_order'], 'reverses': event['reverses'],
                          'processor': processors.get(event['event_id'], '')},
            )


class Migration(migrations.Migration):
    dependencies = [('loans', '0029_account_history_and_processors')]
    operations = [migrations.RunPython(reconcile, migrations.RunPython.noop)]
