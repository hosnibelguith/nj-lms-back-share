"""Record 29% on older decreasing-balance loans that were labelled 35%, reversibly.

Only the recorded rate changes (it drives the payoff quote and the rate shown to
staff). Totals, balances and payment rows are not touched. A loan is skipped if
its payoff would go up or its payoff cannot be calculated.
"""
from decimal import Decimal

from django.utils import timezone

from .equal_installments import fingerprint, snapshot
from .models import Loan

OLD_RATE = Decimal('35.00')
NEW_RATE = Decimal('29.00')
LIVE_STATUSES = (
    'ibv_pending', 'pending', 'pending_signature', 'pending_id', 'pending_funding',
    'active', 'defaulted', 'stopped',
)


def _payoff(loan):
    from .services import LoanService
    quote = LoanService.daily_payoff_breakdown(loan, check_stored_balance=False)
    if not quote.get('daily_payoff_available'):
        return None
    return Decimal(quote['payoff_today'])


def plan(loan):
    before = snapshot(loan)
    result = {
        'loan_id': str(loan.pk), 'customer': str(loan.customer), 'status': loan.status,
        'fingerprint': fingerprint(before), 'before': before, 'outcome': 'skipped',
        'loan_before': {}, 'loan_after': {}, 'summary': {},
    }

    def skip(reason):
        result['reason'] = reason
        return result

    if loan.interest_method != Loan.INTEREST_REMAINING_BALANCE:
        return skip('Not a decreasing-balance loan.')
    if loan.pricing_interest_percent != OLD_RATE:
        return skip('Recorded rate is not 35%.')
    if loan.status not in LIVE_STATUSES:
        return skip(f'Loan status {loan.status} is not changed.')
    if loan.funded_at:
        now = _payoff(loan)
        if now is None:
            return skip('Payoff cannot be calculated; needs a manual review.')
        loan.pricing_interest_percent = NEW_RATE  # in memory only
        try:
            after = _payoff(loan)
        finally:
            loan.pricing_interest_percent = OLD_RATE
        if after is None:
            return skip('Payoff cannot be calculated at 29%; needs a manual review.')
        if after > now:
            return skip('Payoff would go up.')
        result['summary'] = {'payoff_at_35': str(now), 'payoff_at_29': str(after), 'payoff_drops_by': str(now - after)}
    result['loan_before'] = {'pricing_interest_percent': str(OLD_RATE)}
    result['loan_after'] = {'pricing_interest_percent': str(NEW_RATE)}
    result['outcome'] = 'ready'
    return result


def apply_plan(loan, planned, *, restore=False):
    """Caller holds a loan lock. Abort if anything financial changed since the preview."""
    expected = planned.get('after_fingerprint') if restore else planned['fingerprint']
    if fingerprint(snapshot(loan)) != expected:
        raise ValueError('Financial state changed after the saved snapshot.')
    if not restore:
        fresh = plan(loan)
        if fresh['outcome'] != 'ready' or fresh['summary'] != planned['summary']:
            raise ValueError('Saved correction does not match the current plan.')
    using = loan._state.db or 'default'
    rate = Decimal((planned['loan_before'] if restore else planned['loan_after'])['pricing_interest_percent'])
    Loan.objects.using(using).filter(pk=loan.pk).update(pricing_interest_percent=rate, updated_at=timezone.now())
    from activity.models import ActivityHistory
    ActivityHistory.objects.using(using).create(
        customer_id=loan.customer_id, loan=loan, type='system',
        title='Recorded interest rate restored to 35%' if restore else 'Recorded interest rate corrected to 29%',
        description=('Restored the previous recorded rate.' if restore else
                     'The loan was priced at 29% but labelled 35%. Only the recorded rate changed; the schedule and total are unchanged.'),
        metadata={'action': 'restore_recorded_rate' if restore else 'recorded_rate_correction',
                  'loan_before': planned['loan_before'], 'loan_after': planned['loan_after'], 'summary': planned['summary']},
    )
    from .accounting import sync_account_entries
    sync_account_entries(loan.pk, using=using)
    return fingerprint(snapshot(Loan.objects.using(using).get(pk=loan.pk)))
