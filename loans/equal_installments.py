"""Exact-cent installment allocation and guarded, reversible schedule updates."""
import hashlib
import json
from decimal import Decimal, ROUND_HALF_UP

from django.utils import timezone

from .models import Loan, Payment

OPEN = ('scheduled', 'pending', 'unscheduled')


def split_amounts(total, count):
    total = Decimal(total).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
    if count < 1 or total < 0:
        raise ValueError('A nonnegative total and positive payment count are required.')
    cents, extra = divmod(int(total * 100), count)
    return [Decimal(cents + (i < extra)) / 100 for i in range(count)]


def snapshot(loan):
    """Include financial state so a concurrent receipt/edit invalidates a preview."""
    using = loan._state.db or 'default'
    data = {
        'loan': Loan.objects.using(using).values().get(pk=loan.pk),
        'payments': list(loan.payments.order_by('id').values()),
        'collections': list(loan.collection_payments.order_by('id').values()),
        'charges': list(loan.charges.order_by('id').values()),
    }
    return json.loads(json.dumps(data, default=str))


def fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def plan(loan):
    """Keep total, dates, row count and fixed amounts; divide only eligible rows."""
    from .services import LoanService
    before = snapshot(loan)
    result = {'loan_id': str(loan.pk), 'customer': str(loan.customer),
              'fingerprint': fingerprint(before), 'before': before,
              'outcome': 'skipped', 'changes': []}
    def skip(reason):
        result['reason'] = reason
        return result
    if getattr(loan, 'interest_method', None) != 'initial_balance':
        return skip('Legacy interest schedules retain their existing behavior.')
    if not loan.funded_at or loan.status not in ('active', 'defaulted', 'stopped'):
        return skip('Loan is not funded and open.')
    payments = list(loan.payments.filter(status__in=OPEN).order_by('scheduled_date', 'created_at', 'id'))
    regular = [p for p in payments if not LoanService.is_deferral_fee_payment(p)]
    if sum((p.amount for p in regular), Decimal('0')) != loan.balance:
        return skip('Open schedule does not reconcile to the stored balance.')
    protected = set(loan.collection_payments.filter(status__in=('processing', 'completed')).values_list('payment_id', flat=True))
    today = timezone.localdate()
    editable = [p for p in regular if p.status in ('scheduled', 'unscheduled')
                and p.type == 'scheduled' and p.pk not in protected
                and p.scheduled_date and p.scheduled_date > today
                and not LoanService.is_non_installment_fee_payment(p)]
    if len(editable) < 2:
        return skip('Fewer than two future editable installments.')
    total = sum((p.amount for p in editable), Decimal('0'))
    if total < Decimal(len(editable)) / 100:
        return skip('Too little outstanding to keep every installment positive.')
    amounts = split_amounts(total, len(editable))
    result['changes'] = [{'payment_id': str(p.pk), 'date': str(p.scheduled_date),
                          'before': str(p.amount), 'after': str(amount.quantize(Decimal('.01')))}
                         for p, amount in zip(editable, amounts) if p.amount != amount]
    result['outcome'] = 'ready' if result['changes'] else 'unchanged'
    return result


def apply_plan(loan, planned, *, restore=False):
    """Caller holds a loan lock. Abort if anything financial changed since preview."""
    current = snapshot(loan)
    expected = planned.get('after_fingerprint') if restore else planned['fingerprint']
    if fingerprint(current) != expected:
        raise ValueError('Financial state changed after the saved snapshot.')
    if not restore and plan(loan)['changes'] != planned['changes']:
        raise ValueError('Saved allocation does not match the current eligible plan.')
    today = timezone.localdate()
    protected = set(loan.collection_payments.filter(status__in=('processing', 'completed')).values_list('payment_id', flat=True))
    rows = {str(p.pk): p for p in loan.payments.select_for_update()}
    for item in planned['changes']:
        row = rows[item['payment_id']]
        if row.status not in ('scheduled', 'unscheduled') or row.pk in protected or not row.scheduled_date or row.scheduled_date <= today:
            raise ValueError('A payment is no longer eligible to change.')
        row.amount = Decimal(item['before'] if restore else item['after'])
        if row.amount <= 0 or row.amount != row.amount.quantize(Decimal('.01')):
            raise ValueError('Installments must be positive whole-cent amounts.')
    if sum(Decimal(c['before']) for c in planned['changes']) != sum(Decimal(c['after']) for c in planned['changes']):
        raise ValueError('Allocation must preserve the exact total.')
    Payment.objects.using(loan._state.db).bulk_update([rows[c['payment_id']] for c in planned['changes']], ['amount'])
    from activity.models import ActivityHistory
    ActivityHistory.objects.using(loan._state.db).create(
        customer_id=loan.customer_id, loan=loan, type='system',
        title='Equal installment allocation restored' if restore else 'Installments divided equally',
        description='Payment amounts redistributed to the nearest cent; total and dates unchanged.',
        metadata={'action': 'restore_equal_installments' if restore else 'equal_installments',
                  'changes': planned['changes']},
    )
    return fingerprint(snapshot(loan))
