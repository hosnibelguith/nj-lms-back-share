"""Read-only replay of dated receipts and charges for daily-simple payoff quotes."""
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP


ZERO = Decimal('0')


def money(value):
    return value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Event:
    date: date
    key: str
    kind: str
    amount: Decimal
    reverses: str = ''
    application_order: str = ''
    sequence: str = ''


APPLICATION_ORDERS = {
    'fees_interest_first': ('fees', 'interest', 'brokerage', 'principal'),
    # Principal means the interest-bearing financed balance: brokerage, then cash.
    'principal_first': ('brokerage', 'principal', 'fees', 'interest'),
}
PUBLIC_BUCKETS = {
    'fees': 'nsf_fees',
    'interest': 'earned_interest',
    'brokerage': 'financed_brokerage',
    'principal': 'cash_principal',
}


def calculate(*, principal, brokerage, annual_rate, funded_date, as_of, events,
              application_order='fees_interest_first', interest_base=None,
              include_timeline=False):
    """Accrue [previous date, event date); preserve known intraday event ordering.

    interest_base: when given (the initial principal + brokerage), every day
    earns the same flat interest on that amount until the financed balance is
    repaid. Otherwise interest is earned on the remaining financed balance.

    When no timestamp is available, same-day charges precede receipts.

    Fees and interest never earn interest. A reversal restores precisely the
    original receipt's allocations, rather than adding a second principal debt.
    A return timestamped before its receipt is applied as soon as that receipt
    is known, so a late settlement time cannot fail the quote.
    """
    bucket_order = APPLICATION_ORDERS.get(application_order)
    if bucket_order is None:
        raise ValueError('Unknown payment application order.')
    buckets = {'fees': ZERO, 'interest': ZERO, 'brokerage': brokerage, 'principal': principal}
    allocations = {}
    seen = set()
    earned = ZERO
    credit = ZERO
    cursor = funded_date
    history = []
    interest_timeline = []
    priority = {'fee': 0, 'receipt': 1, 'reversal': 2}
    pending_reversals = []

    def bearing():
        outstanding = buckets['principal'] + buckets['brokerage']
        if interest_base is None:
            return outstanding
        return interest_base if outstanding > ZERO else ZERO

    def accrue(until):
        nonlocal cursor, earned
        days = max((until - cursor).days, 0)
        if not include_timeline:
            interest = bearing() * annual_rate / Decimal('36500') * days
            buckets['interest'] += interest
            earned += interest
            cursor = max(cursor, until)
            return
        for offset in range(days):
            day = cursor + timedelta(days=offset)
            interest = bearing() * annual_rate / Decimal('36500')
            buckets['interest'] += interest
            earned += interest
            if include_timeline:
                interest_timeline.append({
                    'day': len(interest_timeline) + 1,
                    'date': day.isoformat(),
                    'type': 'interest',
                    'amount': str(money(interest)),
                    'balance': str(money(max(sum(buckets.values()) - credit, ZERO))),
                })
        cursor = max(cursor, until)

    for event in sorted(events, key=lambda item: (item.date, item.sequence, priority[item.kind], item.key)):
        if event.key in seen or event.date > as_of:
            continue
        if event.date < funded_date:
            raise ValueError('A financial event predates funding.')
        if not event.amount.is_finite() or event.amount < ZERO:
            raise ValueError('Financial event amounts must be finite and nonnegative.')
        seen.add(event.key)
        accrue(event.date)
        allocation = {}
        balance_before = str(money(max(sum(buckets.values()) - credit, ZERO)))

        def remember(recorded, applied_allocation, before=balance_before):
            history.append({
                'date': recorded.date.isoformat(), 'event_id': recorded.key,
                'kind': recorded.kind, 'amount': str(money(recorded.amount)),
                'reverses': recorded.reverses,
                'application_order': (recorded.application_order or application_order) if recorded.kind == 'receipt' else '',
                'allocations': {
                    key: str(money(value)) for key, value in applied_allocation.items()
                },
                'balance_before': before,
                'balance_after': str(money(max(sum(buckets.values()) - credit, ZERO))),
            })

        def apply_reversal(reversal):
            nonlocal credit
            original = allocations.pop(reversal.reverses, None)
            if original is None:
                return False
            before = str(money(max(sum(buckets.values()) - credit, ZERO)))
            for name in buckets:
                buckets[name] += original[name]
            credit -= original['credit']
            remember(reversal, {key: -value for key, value in original.items()}, before)
            return True

        if event.kind == 'fee':
            buckets['fees'] += event.amount
            remember(event, allocation)
        elif event.kind == 'receipt':
            # Settle accrued interest to cents once per receipt, not every day.
            rounded_interest = money(buckets['interest'])
            earned += rounded_interest - buckets['interest']
            buckets['interest'] = rounded_interest
            remaining = event.amount
            receipt_order = APPLICATION_ORDERS.get(event.application_order or application_order)
            if receipt_order is None:
                raise ValueError('Unknown receipt payment application order.')
            for name in receipt_order:
                allocated = min(remaining, buckets[name])
                buckets[name] -= allocated
                remaining -= allocated
                allocation[name] = allocated
            allocation['credit'] = remaining
            credit += remaining
            allocations[event.key] = allocation
            remember(event, allocation)
            if pending_reversals:
                still_pending = []
                for reversal in pending_reversals:
                    if not apply_reversal(reversal):
                        still_pending.append(reversal)
                pending_reversals = still_pending
        elif not apply_reversal(event):
            pending_reversals.append(event)
    if pending_reversals:
        raise ValueError('Return has no unreversed receipt.')
    accrue(as_of)
    rounded = {key: money(value) for key, value in buckets.items()}
    return {
        'remaining_cash_principal': str(rounded['principal']),
        'remaining_financed_brokerage': str(rounded['brokerage']),
        'earned_unpaid_interest': str(rounded['interest']),
        'unpaid_nsf_fees': str(rounded['fees']),
        'unapplied_credit': str(money(credit)),
        'earned_interest_total': str(money(earned)),
        'payoff_today': str(money(max(sum(rounded.values()) - money(credit), ZERO))),
        'daily_interest': str(money(bearing() * annual_rate / Decimal('36500'))),
        'interest_method': 'initial_balance' if interest_base is not None else 'remaining_balance',
        'annual_rate_percent': str(annual_rate),
        'as_of_date': as_of.isoformat(),
        'day_count_convention': 'Actual/365; funding date included, quote date excluded',
        'allocation_order': [PUBLIC_BUCKETS[name] for name in bucket_order],
        'account_history': history,
        'interest_timeline': interest_timeline,
    }
