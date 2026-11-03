"""Lower the last scheduled payments so a loan never collects more than it owes, reversibly.

The projection credit is the amount a schedule would collect beyond what is
owed at 29% on the remaining balance. It always sits on the final payments, so
only those are reduced. Payments are never raised, payments in flight and
collected money are never touched, NSF rows keep their notes (that is how NSF
fees are tracked), and a loan is skipped if the result does not check out.
"""
from decimal import Decimal

from django.utils import timezone

from .equal_installments import fingerprint, snapshot
from .models import Loan, Payment

RATE = Decimal('29.00')
TOLERANCE = Decimal('0.05')
LIVE_STATUSES = ('active', 'defaulted', 'stopped')
OPEN = ('scheduled', 'pending', 'unscheduled')


def _money(value):
    return Decimal(value or 0).quantize(Decimal('.01'))


def _project(loan, rows):
    """rows: [(payment, amount)] -> (credit per payment id, still owing after the last row) or None."""
    from .services import LoanService
    quote = LoanService.daily_payoff_breakdown(loan)
    if not quote.get('daily_payoff_available'):
        return None
    projected, remaining = LoanService._project_open_rows(
        loan, [(str(p.pk), p.scheduled_date, amount, LoanService.is_deferral_fee_payment(p)) for p, amount in rows], quote)
    return {key: Decimal(value['credit']) for key, value in projected.items()}, Decimal(remaining)


def plan(loan):
    from .services import LoanService
    before = snapshot(loan)
    result = {
        'loan_id': str(loan.pk), 'customer': str(loan.customer), 'status': loan.status,
        'fingerprint': fingerprint(before), 'before': before, 'outcome': 'skipped',
        'changes': [], 'loan_before': {}, 'loan_after': {}, 'summary': {},
    }

    def done(outcome, reason):
        result['outcome'] = outcome
        result['reason'] = reason
        return result

    if loan.interest_method != Loan.INTEREST_REMAINING_BALANCE:
        return done('skipped', 'Not a decreasing-balance loan.')
    if loan.pricing_interest_percent != RATE:
        return done('skipped', 'Recorded rate is not 29%.')
    if loan.status not in LIVE_STATUSES or not loan.funded_at:
        return done('skipped', f'Loan status {loan.status} is not changed.')
    open_rows = list(loan.payments.filter(status__in=OPEN).order_by('scheduled_date', 'created_at', 'id'))
    base = _project(loan, [(p, p.amount) for p in open_rows])
    if base is None:
        return done('manual_review', 'Payoff cannot be calculated; needs a manual review.')
    credits, remaining = base
    over = sum(credits.values(), Decimal('0'))
    result['summary'] = {'over_collected': str(_money(over)), 'left_owing_after_last_payment': str(_money(remaining))}
    if over <= TOLERANCE:
        return done('unchanged', 'The schedule does not collect more than is owed.')
    if remaining > TOLERANCE:
        return done('manual_review', 'The schedule over-collects in places and leaves a balance elsewhere; needs a manual review.')

    protected = set(loan.collection_payments.filter(status__in=('processing', 'completed')).values_list('payment_id', flat=True))
    today = timezone.localdate()
    changes, new_amounts, cancelled = [], {}, set()
    for payment in open_rows:
        credit = credits.get(str(payment.pk), Decimal('0'))
        if credit <= 0:
            continue
        if (payment.status not in ('scheduled', 'unscheduled') or payment.pk in protected or payment.type != 'scheduled'
                or not payment.scheduled_date or payment.scheduled_date <= today or LoanService.is_deferral_fee_payment(payment)):
            return done('manual_review', 'The extra amount sits on a payment that cannot be changed.')
        after = _money(payment.amount) - _money(credit)
        if after <= 0:
            if LoanService.is_non_installment_fee_payment(payment):
                return done('manual_review', 'The extra amount would remove an NSF row; needs a manual review.')
            cancelled.add(payment.pk)
            changes.append({'payment_id': str(payment.pk), 'date': str(payment.scheduled_date), 'before': str(payment.amount),
                            'after': str(payment.amount), 'status_before': payment.status, 'status_after': 'cancelled'})
            continue
        new_amounts[payment.pk] = after
        changes.append({'payment_id': str(payment.pk), 'date': str(payment.scheduled_date), 'before': str(payment.amount),
                        'after': str(after), 'status_before': payment.status, 'status_after': payment.status})
    reduction = sum((_money(c['before']) - (Decimal('0') if c['status_after'] == 'cancelled' else _money(c['after']))
                     for c in changes), Decimal('0'))
    checked = _project(loan, [(p, new_amounts.get(p.pk, p.amount)) for p in open_rows if p.pk not in cancelled])
    if checked is None or sum(checked[0].values(), Decimal('0')) > TOLERANCE or checked[1] > TOLERANCE:
        return done('manual_review', 'The corrected schedule does not reconcile; needs a manual review.')
    total_after = _money(loan.total_amount) - reduction
    result['changes'] = changes
    result['summary'].update({'reduction': str(reduction), 'rows_changed': len(changes), 'rows_cancelled': len(cancelled)})
    result['loan_before'] = {'total_amount': str(loan.total_amount), 'fee': str(loan.fee), 'balance': str(loan.balance)}
    result['loan_after'] = {'total_amount': str(total_after),
                            'fee': str(max(total_after - _money(loan.principal), Decimal('0'))),
                            'balance': str(_money(loan.balance) - reduction)}
    result['outcome'] = 'ready'
    return result


def apply_plan(loan, planned, *, restore=False):
    """Caller holds a loan lock. Abort if anything financial changed since the preview."""
    expected = planned.get('after_fingerprint') if restore else planned['fingerprint']
    if fingerprint(snapshot(loan)) != expected:
        raise ValueError('Financial state changed after the saved snapshot.')
    if not restore:
        fresh = plan(loan)
        if fresh['outcome'] != 'ready' or fresh['changes'] != planned['changes'] or fresh['loan_after'] != planned['loan_after']:
            raise ValueError('Saved correction does not match the current plan.')
    using = loan._state.db or 'default'
    protected = set(loan.collection_payments.filter(status__in=('processing', 'completed')).values_list('payment_id', flat=True))
    rows = {str(p.pk): p for p in loan.payments.select_for_update()}
    for item in planned['changes']:
        row = rows[item['payment_id']]
        current = item['status_after'] if restore else item['status_before']
        if row.status != current or row.pk in protected:
            raise ValueError('A payment is no longer eligible to change.')
        row.amount = Decimal(item['before'] if restore else item['after'])
        row.status = item['status_before'] if restore else item['status_after']
        if row.status != 'cancelled' and (row.amount <= 0 or row.amount != row.amount.quantize(Decimal('.01'))):
            raise ValueError('Payments must be positive whole-cent amounts.')
    Payment.objects.using(using).bulk_update([rows[c['payment_id']] for c in planned['changes']], ['amount', 'status'])
    values = planned['loan_before'] if restore else planned['loan_after']
    Loan.objects.using(using).filter(pk=loan.pk).update(
        total_amount=Decimal(values['total_amount']), fee=Decimal(values['fee']), balance=Decimal(values['balance']),
        updated_at=timezone.now())
    from activity.models import ActivityHistory
    ActivityHistory.objects.using(using).create(
        customer_id=loan.customer_id, loan=loan, type='system',
        title='Schedule trim restored' if restore else 'Last payments lowered to what is owed',
        description=('Restored the previous payment amounts.' if restore else
                     f"The schedule collected {planned['summary']['over_collected']} more than the 29% decreasing balance owes. "
                     f"Total {planned['loan_before']['total_amount']} -> {planned['loan_after']['total_amount']}; dates unchanged."),
        metadata={'action': 'restore_schedule_trim' if restore else 'schedule_trim', 'summary': planned['summary'],
                  'loan_before': planned['loan_before'], 'loan_after': planned['loan_after'], 'changes': planned['changes']},
    )
    from .accounting import sync_account_entries
    sync_account_entries(loan.pk, using=using)
    return fingerprint(snapshot(Loan.objects.using(using).get(pk=loan.pk)))
