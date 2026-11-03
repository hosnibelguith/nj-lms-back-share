"""Read-only audit of funded renewals and the payments on their previous loans.

A renewal funded while a payment on the old loan was still processing used to
close the old loan as Paid Off. If that payment later bounces, a paid-off loan
is not reopened and gets no NSF fee. This lists every funded renewal and sorts
it so those cases can be found and handled. It never writes anything.

Categories (worst first):
  BOUNCED_PAID_OFF      old loan is Paid Off but a payment that was in flight at funding has bounced
  AT_RISK_PROCESSING    old loan is Paid Off and a payment is still in flight; not marked refinanced
  PAYOFF_NOT_RECORDED   old loan is still open although the renewal was funded
  MONITORED             old loan is marked refinanced and a payment is still in flight
  BOUNCED_OLD_LOAN_OPEN a payment bounced and the old loan is open (handled by the normal NSF flow)
  SETTLED_OK            a payment was in flight at funding and has since settled
  OK                    nothing to do
"""
from decimal import Decimal

from .models import CollectionPayment, Loan

OPEN_STATUSES = ('active', 'defaulted', 'stopped')
BOUNCED = ('failed', 'returned', 'rejected')
ORDER = ['BOUNCED_PAID_OFF', 'AT_RISK_PROCESSING', 'PAYOFF_NOT_RECORDED', 'MONITORED',
         'BOUNCED_OLD_LOAN_OPEN', 'SETTLED_OK', 'OK']


def _money(value):
    return str(Decimal(value or 0).quantize(Decimal('.01')))


def _failure_time(collection):
    return collection.returned_at or collection.updated_at


def audit_renewal(renewal):
    from .services import LoanService
    previous = renewal.previous_loan
    funded_at = renewal.funded_at
    collections = list(previous.collection_payments.exclude(status='cancelled'))
    in_flight = [c for c in collections if c.status == 'processing']
    pending_rows = [p for p in previous.payments.filter(status='pending')
                    if not any(c.payment_id == p.id for c in in_flight)]
    in_flight_amount = sum((c.amount for c in in_flight), Decimal('0')) + sum((p.amount for p in pending_rows), Decimal('0'))
    in_flight_count = len(in_flight) + len(pending_rows)
    # Payments that had been sent but not settled when the renewal was funded.
    open_at_funding = [
        c for c in collections
        if c.initiated_at <= funded_at
        and (c.settled_at is None or c.settled_at > funded_at)
        and (c.status == 'processing' or c.status in BOUNCED or c.status == 'completed')
    ]
    bounced = [c for c in open_at_funding if c.status in BOUNCED and _failure_time(c) >= funded_at]
    due = [c.settlement_due_at for c in in_flight if c.settlement_due_at]

    if previous.status == 'refinanced':
        category = 'MONITORED' if in_flight_count else 'OK'
    elif bounced and previous.status == 'paid_off':
        category = 'BOUNCED_PAID_OFF'
    elif bounced:
        category = 'BOUNCED_OLD_LOAN_OPEN'
    elif previous.status == 'paid_off' and in_flight_count:
        category = 'AT_RISK_PROCESSING'
    elif previous.status in OPEN_STATUSES:
        category = 'PAYOFF_NOT_RECORDED'
    elif open_at_funding and not in_flight_count:
        category = 'SETTLED_OK'
    else:
        category = 'OK'

    payoff_today = None
    if previous.status in OPEN_STATUSES and previous.funded_at:
        try:
            quote = LoanService.daily_payoff_breakdown(previous, check_stored_balance=False)
            payoff_today = quote.get('payoff_today')
        except Exception:
            payoff_today = None
    customer = renewal.customer
    return {
        'category': category,
        'renewal_loan_id': str(renewal.pk),
        'customer': f'{customer.first_name} {customer.last_name}'.strip(),
        'renewal_status': renewal.status,
        'renewal_funded_at': funded_at.isoformat(),
        'renewal_payoff_recorded': _money(renewal.renewal_payoff_amount) if renewal.renewal_payoff_amount is not None else '',
        'previous_loan_id': str(previous.pk),
        'previous_status': previous.status,
        'previous_balance': _money(previous.balance),
        'previous_payoff_today': payoff_today or '',
        'in_flight_count': in_flight_count,
        'in_flight_amount': _money(in_flight_amount),
        'earliest_settlement_due': min(due).isoformat() if due else '',
        'bounced_count': len(bounced),
        'bounced_amount': _money(sum((c.amount for c in bounced), Decimal('0'))),
        'bounced_at': max((_failure_time(c) for c in bounced), default=None).isoformat() if bounced else '',
        'was_in_flight_at_funding': bool(open_at_funding),
    }


def audit_all(using='default'):
    renewals = (Loan.objects.using(using)
                .filter(previous_loan__isnull=False, funded_at__isnull=False)
                .select_related('customer', 'previous_loan').order_by('funded_at'))
    rows = [audit_renewal(renewal) for renewal in renewals]
    rows.sort(key=lambda r: (ORDER.index(r['category']), r['renewal_funded_at']))
    return rows
