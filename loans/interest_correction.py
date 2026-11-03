"""Move flat-interest loans to decreasing-balance interest at 29%, reversibly.

Preview first, apply only from a saved preview, restore from the same file.
No customer's total goes up: where the new total would be higher, the current
total stays (a rebate). Collected money, in-flight rows and fee rows are never
changed, and anything that does not reconcile is skipped for manual review.
"""
from decimal import Decimal

from django.utils import timezone

from .equal_installments import OPEN, fingerprint, snapshot, split_amounts
from .models import Loan, Payment

RATE = Decimal('29.00')
LIVE_STATUSES = (
    'ibv_pending', 'pending', 'pending_signature', 'pending_id', 'pending_funding',
    'active', 'defaulted', 'stopped',
)
LOAN_FIELDS = ('interest_method', 'pricing_interest_percent', 'total_amount', 'fee', 'balance')


def _money(value):
    return Decimal(value or 0).quantize(Decimal('.01'))


def plan(loan):
    from .services import LoanService
    before = snapshot(loan)
    result = {
        'loan_id': str(loan.pk), 'customer': str(loan.customer), 'status': loan.status,
        'fingerprint': fingerprint(before), 'before': before,
        'outcome': 'skipped', 'changes': [], 'loan_before': {}, 'loan_after': {},
    }

    def skip(reason, outcome='skipped'):
        result['outcome'] = outcome
        result['reason'] = reason
        return result

    if getattr(loan, 'interest_method', None) != Loan.INTEREST_INITIAL_BALANCE:
        return skip('Not a flat-interest loan.')
    if loan.status not in LIVE_STATUSES:
        return skip(f'Loan status {loan.status} is not changed.')
    payments = [p for p in loan.payments.exclude(status='cancelled').order_by('scheduled_date', 'created_at', 'id')]
    if any(LoanService.is_non_installment_fee_payment(p) or LoanService.is_deferral_fee_payment(p) for p in payments):
        return skip('Has fee or deferral rows; needs a manual review.')
    if any(p.status == 'nsf' for p in payments):
        return skip('Has a failed collection; needs a manual review.')
    installments = [p for p in payments if p.type == 'scheduled']
    if not installments:
        return skip('No scheduled installments.')
    open_rows = [p for p in installments if p.status in OPEN]
    completed = [p for p in payments if p.status == 'completed']
    paid = sum((_money(p.amount) for p in completed), Decimal('0'))
    if _money(loan.balance) != sum((_money(p.amount) for p in open_rows), Decimal('0')) and not completed:
        return skip('Open schedule does not reconcile to the stored balance.')

    count = len(installments)
    frequency = int(loan.pricing_frequency_days or 14)
    base = LoanService.initial_interest_base(loan)
    decreasing = LoanService.calculate_schedule_total(
        principal_balance=base, annual_rate_percent=RATE, start_date=None,
        num_payments=count, frequency_days=frequency, interest_base=None,
    )
    current = _money(loan.total_amount)
    new_total = min(_money(decreasing), current)
    result['summary'] = {
        'principal': str(loan.principal), 'payments': count, 'every_days': frequency,
        'total_before': str(current), 'total_decreasing_29': str(_money(decreasing)),
        'total_after': str(new_total), 'rebate': str(max(_money(decreasing) - current, Decimal('0'))),
        'paid_so_far': str(paid),
    }
    if paid > new_total:
        return skip(f'Customer already paid {paid}, more than the new total {new_total}.', outcome='refund_review')

    protected = set(loan.collection_payments.filter(status__in=('processing', 'completed')).values_list('payment_id', flat=True))
    today = timezone.localdate()
    funded = bool(loan.funded_at)
    editable = [
        p for p in open_rows
        if p.status in ('scheduled', 'unscheduled') and p.pk not in protected
        and (not funded or (p.scheduled_date and p.scheduled_date > today))
    ]
    if not editable:
        return skip('No installment is free to change.')
    fixed = sum((_money(p.amount) for p in installments if p not in editable and p.status in OPEN + ('completed',)), Decimal('0'))
    target = new_total - fixed - sum((_money(p.amount) for p in completed if p not in installments), Decimal('0'))
    if target < Decimal(len(editable)) / 100:
        return skip('Too little outstanding to keep every installment positive.')
    amounts = split_amounts(target, len(editable))
    result['changes'] = [
        {'payment_id': str(p.pk), 'date': str(p.scheduled_date), 'before': str(p.amount), 'after': str(a)}
        for p, a in zip(editable, amounts) if _money(p.amount) != a
    ]
    balance_after = sum((_money(a) for a in amounts), Decimal('0')) + sum(
        (_money(p.amount) for p in open_rows if p not in editable), Decimal('0'))
    result['loan_before'] = {
        'interest_method': loan.interest_method, 'pricing_interest_percent': str(loan.pricing_interest_percent),
        'total_amount': str(loan.total_amount), 'fee': str(loan.fee), 'balance': str(loan.balance),
    }
    result['loan_after'] = {
        'interest_method': Loan.INTEREST_REMAINING_BALANCE, 'pricing_interest_percent': str(RATE),
        'total_amount': str(new_total), 'fee': str(max(new_total - _money(loan.principal), Decimal('0'))),
        'balance': str(balance_after),
    }
    result['outcome'] = 'ready'
    return result


def apply_plan(loan, planned, *, restore=False):
    """Caller holds a loan lock. Abort if anything financial changed since the preview."""
    current = snapshot(loan)
    expected = planned.get('after_fingerprint') if restore else planned['fingerprint']
    if fingerprint(current) != expected:
        raise ValueError('Financial state changed after the saved snapshot.')
    if not restore:
        fresh = plan(loan)
        if fresh['changes'] != planned['changes'] or fresh['loan_after'] != planned['loan_after']:
            raise ValueError('Saved correction does not match the current eligible plan.')
    using = loan._state.db or 'default'
    protected = set(loan.collection_payments.filter(status__in=('processing', 'completed')).values_list('payment_id', flat=True))
    today = timezone.localdate()
    rows = {str(p.pk): p for p in loan.payments.select_for_update()}
    for item in planned['changes']:
        row = rows[item['payment_id']]
        if row.status not in ('scheduled', 'unscheduled') or row.pk in protected:
            raise ValueError('A payment is no longer eligible to change.')
        if loan.funded_at and (not row.scheduled_date or row.scheduled_date <= today) and not restore:
            raise ValueError('A payment date has passed; preview again.')
        row.amount = Decimal(item['before'] if restore else item['after'])
        if row.amount <= 0 or row.amount != row.amount.quantize(Decimal('.01')):
            raise ValueError('Installments must be positive whole-cent amounts.')
    Payment.objects.using(using).bulk_update([rows[c['payment_id']] for c in planned['changes']], ['amount'])
    values = planned['loan_before'] if restore else planned['loan_after']
    update = {
        'interest_method': values['interest_method'],
        'pricing_interest_percent': None if values['pricing_interest_percent'] == 'None' else Decimal(values['pricing_interest_percent']),
        'total_amount': Decimal(values['total_amount']), 'fee': Decimal(values['fee']),
        'balance': Decimal(values['balance']), 'updated_at': timezone.now(),
    }
    Loan.objects.using(using).filter(pk=loan.pk).update(**update)
    from activity.models import ActivityHistory
    ActivityHistory.objects.using(using).create(
        customer_id=loan.customer_id, loan=loan, type='system',
        title='Interest correction restored' if restore else 'Interest corrected to 29% decreasing',
        description=('Restored the previous interest method, rate and schedule.' if restore else
                     f"Interest now decreases with the balance at 29%. Total {planned['loan_before']['total_amount']} -> "
                     f"{planned['loan_after']['total_amount']}; payment dates unchanged."),
        metadata={'action': 'restore_interest_correction' if restore else 'interest_correction',
                  'loan_before': planned['loan_before'], 'loan_after': planned['loan_after'], 'changes': planned['changes']},
    )
    from .accounting import sync_account_entries
    sync_account_entries(loan.pk, using=using)
    fresh_loan = Loan.objects.using(using).get(pk=loan.pk)
    return fingerprint(snapshot(fresh_loan))
