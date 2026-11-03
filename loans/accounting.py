"""Dated actual accounting, separate from the contractual collection schedule."""
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from .models import Loan, LoanAccountEntry, LoanCharge


def reconcile_charges(loan):
    """Backfill only evidenced charges; never infer a missing failure date."""
    from .services import LoanService

    collections = {str(item.pk): item for item in loan.collection_payments.all()}
    for charge in LoanService.recorded_collection_failure_charges(loan):
        collection = collections.get(charge['collection_id'])
        if collection is None or not collection.returned_at:
            continue
        LoanCharge.objects.get_or_create(
            loan=loan, source_key=f'fee:{collection.pk}',
            defaults={'amount': charge['nsf_fee'], 'kind': 'nsf',
                      'effective_date': timezone.localtime(collection.returned_at).date(),
                      'collection': collection, 'description': collection.failure_reason or 'NSF fee'},
        )
    for payment in loan.payments.exclude(status='cancelled'):
        if LoanService.is_deferral_fee_payment(payment):
            LoanCharge.objects.get_or_create(
                loan=loan, source_key=f'deferral:{payment.pk}',
                defaults={'amount': payment.amount, 'kind': 'administrative',
                          'effective_date': timezone.localtime(payment.created_at).date(),
                          'payment': payment, 'description': 'Payment deferral fee'},
            )


def event_details(loan):
    details = {}
    for payment in loan.payments.all():
        details[f'payment:{payment.pk}'] = {
            'destination': 'Staff credit' if payment.type == 'rebate' else 'Manual / Interac',
            'method': payment.type, 'status': 'completed',
            'description': 'Deferral fee — does not reduce loan balance' if (payment.notes or '').startswith('Deferral fee') else '',
            'payment_id': str(payment.pk),
        }
    for collection in loan.collection_payments.all():
        common = {'destination': collection.processor, 'method': 'EFT',
                  'description': collection.failure_reason or '', 'reference': collection.processor_transaction_id,
                  'payment_id': str(collection.payment_id) if collection.payment_id else None}
        details[f'collection:{collection.pk}'] = {**common, 'status': 'completed'}
        details[f'return:{collection.pk}'] = {**common, 'status': 'returned'}
        details[f'fee:{collection.pk}'] = {**common, 'status': 'charged'}
    for charge in loan.charges.all():
        details[charge.source_key] = {
            'destination': charge.collection.processor if charge.collection_id else 'Internal',
            'method': 'Charge', 'status': 'charged', 'description': charge.description,
        }
    return details


def sync_account_entries(loan_id, using=None):
    from config.tenant_context import get_current_tenant_database, use_tenant_database
    alias = using or get_current_tenant_database()
    with use_tenant_database(alias), transaction.atomic(using=alias):
        _sync_account_entries(loan_id)


def _sync_account_entries(loan_id):
    """Persist allocations on writes; setting changes alone never rewrite entries."""
    from .services import LoanService

    loan = Loan.objects.select_for_update().get(pk=loan_id)
    if not loan.funded_at:
        return
    # Receipts are saved before apply_payment updates the scheduled balance.
    result = LoanService.daily_payoff_breakdown(loan, check_stored_balance=False)
    if not result.get('daily_payoff_available'):
        return
    metadata = event_details(loan)
    keys = []
    for event in result['account_history']:
        key = event['event_id']
        keys.append(key)
        values = {
            'effective_date': event['date'], 'kind': event['kind'], 'amount': event['amount'],
            'allocations': event['allocations'], 'balance_after': event['balance_after'],
            'application_order': event['application_order'], 'reverses': event['reverses'],
            'processor': metadata.get(key, {}).get('destination', ''), 'voided': False,
        }
        entry, created = LoanAccountEntry.objects.get_or_create(loan=loan, event_key=key, defaults=values)
        if not created:
            before = {name: (str(getattr(entry, name)) if name in ('effective_date', 'amount', 'balance_after')
                             else getattr(entry, name)) for name in values}
            if before != values:
                entry.revisions.append({**before, 'recorded_at': timezone.now().isoformat()})
                for name, value in values.items():
                    setattr(entry, name, value)
                entry.save()
    # Corrections/reverts retain the old entry and its allocations for audit.
    loan.account_entries.exclude(event_key__in=keys).filter(voided=False).update(voided=True, updated_at=timezone.now())


def account_payload(loan):
    from .services import LoanService

    result = LoanService.daily_payoff_breakdown(loan)
    details = event_details(loan)
    fee_events = {
        event['event_id']: event
        for event in result.get('account_history', [])
        if event['kind'] == 'fee'
    }
    rows = []
    for index, event in enumerate(result.get('account_history', [])):
        allocations = event['allocations']
        principal = Decimal(allocations.get('principal', '0')) + Decimal(allocations.get('brokerage', '0'))
        paid = Decimal(event['amount']) if event['kind'] == 'receipt' else Decimal('0')
        if event['kind'] == 'reversal':
            paid = -Decimal(event['amount'])
        rows.append({
            **event, **details.get(event['event_id'], {}), 'id': event['event_id'],
            'interest': allocations.get('interest', '0.00'), 'principal': str(principal),
            'cash_principal': allocations.get('principal', '0.00'),
            'financed_brokerage': allocations.get('brokerage', '0.00'),
            'fees_paid': allocations.get('fees', '0.00'),
            'credit': allocations.get('credit', '0.00'), 'payment_total': str(paid),
            '_sequence': index,
        })
    represented = {row['id'] for row in rows}
    for entry in loan.account_entries.filter(voided=True, kind='receipt'):
        allocations = entry.allocations
        principal = Decimal(allocations.get('principal', '0')) + Decimal(allocations.get('brokerage', '0'))
        original = {
            'id': f'voided:{entry.event_key}', 'date': str(entry.effective_date), 'kind': 'receipt',
            'amount': str(entry.amount), 'payment_total': str(entry.amount),
            'interest': allocations.get('interest'), 'principal': str(principal),
            'cash_principal': allocations.get('principal'), 'financed_brokerage': allocations.get('brokerage'),
            'fees_paid': allocations.get('fees'), 'balance_after': str(entry.balance_after),
            'status': 'reverted', 'destination': entry.processor, 'method': 'Manual / Interac',
            'description': 'Original receipt subsequently reverted', '_sequence': len(rows),
        }
        rows.append(original)
        rows.append({
            **original, 'id': f'void:{entry.event_key}', 'date': timezone.localtime(entry.updated_at).date().isoformat(),
            'kind': 'reversal', 'payment_total': str(-entry.amount), 'principal': str(-principal),
            'interest': str(-Decimal(allocations.get('interest', '0'))),
            'fees_paid': str(-Decimal(allocations.get('fees', '0'))),
            'cash_principal': str(-Decimal(allocations.get('principal', '0'))),
            'financed_brokerage': str(-Decimal(allocations.get('brokerage', '0'))),
            'balance_after': None, 'status': 'reversed', 'description': 'Staff correction: original receipt reversed',
            '_sequence': len(rows),
        })
    for collection in loan.collection_payments.all():
        key = f'collection:{collection.pk}'
        if collection.settled_at and key not in represented:
            rows.append({
                'id': key, 'date': timezone.localtime(collection.settled_at).date().isoformat(),
                'kind': 'receipt', 'amount': str(collection.amount), 'payment_total': str(collection.amount),
                'interest': None, 'principal': None, 'fees_paid': None, 'balance_after': None,
                'status': 'completed', 'destination': collection.processor, 'method': 'EFT',
                'description': 'Allocation requires reconciliation', '_sequence': len(rows),
            })
            if collection.returned_at and collection.status in ('failed', 'returned', 'rejected'):
                rows.append({**rows[-1], 'id': f'return:{collection.pk}', 'kind': 'reversal',
                             'date': timezone.localtime(collection.returned_at).date().isoformat(),
                             'payment_total': str(-collection.amount), 'status': 'returned',
                             'description': collection.failure_reason or 'Returned payment', '_sequence': len(rows)})
        if collection.settled_at or collection.status == 'cancelled':
            continue
        when = collection.returned_at or collection.initiated_at
        day = timezone.localtime(when).date()
        quote = LoanService.daily_payoff_breakdown(loan, as_of_date=day)
        linked_fee = fee_events.get(f'fee:{collection.pk}')
        actual_balance = (linked_fee['balance_before'] if linked_fee
                          else quote.get('payoff_today'))
        rows.append({
            'id': f'attempt:{collection.pk}', 'date': day.isoformat(), 'kind': 'attempt',
            'payment_id': str(collection.payment_id) if collection.payment_id else None,
            'amount': str(collection.amount), 'payment_total': '0.00',
            'interest': '0.00', 'principal': '0.00', 'fees_paid': '0.00',
            'balance_before': actual_balance, 'balance_after': None, 'status': collection.status,
            'destination': collection.processor, 'method': 'EFT',
            'description': collection.failure_reason or '', '_sequence': len(rows),
        })
    # Do not hide completed receipts when missing historical evidence blocks allocation.
    represented_payments = {item.payment_id for item in loan.collection_payments.all() if item.settled_at}
    for payment in loan.payments.filter(status__in=['completed', 'failed', 'nsf']):
        key = f'payment:{payment.pk}'
        if key in represented or payment.pk in represented_payments or payment.collection_attempts.exists():
            continue
        rows.append({
            'id': key, 'payment_id': str(payment.pk), 'date': str(payment.original_date or payment.scheduled_date),
            'kind': 'receipt' if payment.status == 'completed' else 'attempt',
            'amount': str(payment.amount), 'payment_total': str(payment.amount) if payment.status == 'completed' else '0.00',
            'interest': None, 'principal': None, 'fees_paid': None, 'balance_after': None,
            'status': payment.status, 'destination': 'Manual / Interac', 'method': payment.type,
            'description': payment.failure_reason or 'Allocation requires reconciliation', '_sequence': len(rows),
        })
    rows.sort(key=lambda row: (row['date'], row['_sequence']))
    # Keep the failed attempt immediately before its separate NSF charge. The
    # charge stays where the calculator applied it (charges before same-day
    # receipts), so the Balance column follows the order the money moved.
    for attempt in [row for row in rows if row['kind'] == 'attempt']:
        collection_id = attempt['id'].removeprefix('attempt:')
        fee = next(
            (row for row in rows if row['id'] == f'fee:{collection_id}' and row['date'] == attempt['date']),
            None,
        )
        if fee is None:
            continue
        rows.remove(attempt)
        rows.insert(rows.index(fee), attempt)
    # Presentation dates must not change ledger dates or accounting order.
    collections = {str(item.pk): item for item in loan.collection_payments.select_related('payment')}
    def local_day(value):
        return timezone.localtime(value).date().isoformat() if value else None

    for row in rows:
        prefix, _, collection_id = row['id'].partition(':')
        collection = collections.get(collection_id) if prefix in ('collection', 'attempt') else None
        if collection is not None:
            scheduled = collection.payment.scheduled_date if collection.payment_id else None
            row.update({
                'display_date': str(scheduled) if scheduled else local_day(collection.initiated_at),
                'scheduled_date': str(scheduled) if scheduled else None,
                'processing_date': local_day(collection.initiated_at),
                'settled_date': local_day(collection.settled_at),
                'returned_date': local_day(collection.returned_at),
            })
        row.setdefault('balance_before', None)
        row.pop('_sequence')
    return {
        'balance': result.get('payoff_today'), 'payoff_today': result.get('payoff_today'),
        'scheduled_balance': str(LoanService.money(loan.balance)), 'available': result.get('daily_payoff_available', False),
        'warnings': result.get('calculation_warnings', []), 'transactions': rows,
        'breakdown': {key: result.get(key) for key in (
            'remaining_cash_principal', 'remaining_financed_brokerage', 'earned_unpaid_interest',
            'unpaid_nsf_fees', 'unapplied_credit')},
    }
