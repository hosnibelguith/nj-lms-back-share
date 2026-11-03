"""Early renewal eligibility and net-disbursement math.

Each lender configures renewal rules on Owner Settings. Eligibility is
calculated when it is needed. It is not stored as its own customer status.

At funding, the previous loan's payoff today is withheld from the new
principal. Processing collections are not treated as received. A later
return stays on the previous loan.
"""
from __future__ import annotations

from decimal import Decimal

from accounts.models import Customer
from loans.models import Loan


REMAINING_PAYMENT_STATUSES = ('scheduled', 'unscheduled', 'pending')
IN_PROGRESS_APPLICATION_STATUSES = (
    'ibv_pending',
    'pending',
    'pending_signature',
    'pending_id',
    'pending_funding',
)
EARLY_RENEWAL_TEMPLATE_NAME = 'Early Renewal Offer'
MIN_COMPLETED_PAYMENTS = 1

# Owner-configurable renewal rules, in the order they are shown and combined.
# Each rule after the first joins the result so far with "and" or "or".
RENEWAL_RULES = (
    ('remaining_payments', 'Payments remaining'),
    ('repayment_percent', 'Minimum cash repayment'),
    ('cash_brokerage_repayment_percent', 'Minimum cash plus brokerage repayment'),
    ('completed_payments', 'Completed payments'),
    ('stop_payment', 'No stop payment'),
    ('processing', 'No processing payment'),
)
RENEWAL_RULE_OPERATORS = ('and', 'or')


def normalize_rule_operators(raw) -> dict:
    """One operator per rule after the first; anything unknown falls back to "and"."""
    raw = raw if isinstance(raw, dict) else {}
    operators = {}
    for key, _label in RENEWAL_RULES[1:]:
        value = str(raw.get(key) or 'and').lower()
        operators[key] = value if value in RENEWAL_RULE_OPERATORS else 'and'
    return operators


def money(value) -> Decimal:
    from loans.services import LoanService

    if not isinstance(value, Decimal):
        value = Decimal(str(value))
    return LoanService.money(value)


def renewal_rules(lender=None) -> dict:
    """Owner renewal settings for one lender, with safe defaults."""
    if lender is None:
        from accounts.models import Lender

        lender = Lender.default()
    max_remaining = int(getattr(lender, 'renewal_max_remaining_payments', 1) or 1)
    if max_remaining not in (1, 2):
        max_remaining = 1
    try:
        percent = money(getattr(lender, 'renewal_min_repayment_percent', None) or Decimal('1.00'))
    except Exception:
        percent = money(Decimal('1.00'))
    if percent < 1:
        percent = money(Decimal('1.00'))
    if percent > 100:
        percent = money(Decimal('100.00'))
    stop_policy = getattr(lender, 'renewal_stop_payment_policy', 'block') or 'block'
    if stop_policy not in ('allow', 'block'):
        stop_policy = 'block'
    history_scope = getattr(lender, 'renewal_history_scope', 'current_loan') or 'current_loan'
    if history_scope not in ('current_loan', 'all_loans'):
        history_scope = 'current_loan'
    processing_policy = getattr(lender, 'renewal_processing_policy', 'block') or 'block'
    if processing_policy not in ('allow', 'block'):
        processing_policy = 'block'
    enabled = getattr(lender, 'renewals_enabled', True)
    return {
        'enabled': True if enabled is None else bool(enabled),
        'max_remaining': max_remaining,
        'min_repayment_percent': percent,
        'min_cash_brokerage_repayment_percent': money(
            getattr(lender, 'renewal_min_cash_brokerage_repayment_percent', None)
            or Decimal('0.00')
        ),
        'percentage_basis': 'cash_principal',
        'stop_payment_policy': stop_policy,
        'history_scope': history_scope,
        'processing_policy': processing_policy,
        'min_completed_payments': MIN_COMPLETED_PAYMENTS,
        'rule_operators': normalize_rule_operators(getattr(lender, 'renewal_rule_operators', None)),
        'lender': lender,
    }


def rules_for_loan(loan: Loan) -> dict:
    from loans.services import LoanService

    return renewal_rules(LoanService._lender_for_customer(getattr(loan, 'customer', None)))


def is_arrive_customer(customer) -> bool:
    return bool(
        getattr(customer, 'source', None) == Customer.SOURCE_ARRIVE
        or getattr(customer, 'arrive_application_id', None)
    )


def _standalone_schedule_extra(payment) -> bool:
    """A fee or interest stub, not an installment that only kept the NSF note.

    After an NSF, the open schedule is repacked and the fee note is copied onto
    the remaining installments. Those rows are still payments left. A row counts
    as an extra only when its amount is the NSF fee, the extension interest, or
    both, or it is a deferral fee.
    """
    from loans.services import LoanService

    if LoanService.is_deferral_fee_payment(payment):
        return True
    if LoanService.is_collection_failure_recovery_payment(payment):
        return False
    fee_row = LoanService.is_collection_failure_fee_payment(payment)
    interest_row = LoanService.is_collection_failure_interest_payment(payment)
    if not fee_row and not interest_row:
        return False
    amount = LoanService.money(payment.amount or Decimal('0.00'))
    fee = (
        LoanService.collection_failure_nsf_fee_amount(payment)
        if fee_row else Decimal('0.00')
    )
    if fee_row and fee <= 0:
        fee = LoanService.money(LoanService.COLLECTION_FAILURE_FEE_AMOUNT)
    interest = LoanService.collection_failure_interest_amount(payment)
    extra = LoanService.money(fee + interest)
    if extra <= 0:
        return True
    return amount == extra


def _installment_payments(loan: Loan):
    for payment in loan.payments.all():
        if _standalone_schedule_extra(payment):
            continue
        yield payment


def remaining_payment_count(loan: Loan) -> int:
    """Open installments, including a payment that is still processing."""
    counted = set()
    total = 0
    for payment in _installment_payments(loan):
        if payment.status not in REMAINING_PAYMENT_STATUSES:
            continue
        counted.add(payment.id)
        total += 1
    for collection in loan.collection_payments.filter(status='processing'):
        if collection.payment_id and collection.payment_id in counted:
            continue
        counted.add(collection.payment_id or collection.id)
        total += 1
    return total


def successfully_collected_amount(loan: Loan) -> Decimal:
    """Completed collections only. Processing, failed, NSF, and returned do not count."""
    total = Decimal('0.00')
    from .services import LoanService
    for payment in loan.payments.filter(status='completed').exclude(LoanService.deferral_fee_filter()):
        total += money(payment.amount or Decimal('0.00'))
    return money(total)


def completed_payment_count(loan: Loan) -> int:
    from .services import LoanService
    return loan.payments.filter(status='completed').exclude(LoanService.deferral_fee_filter()).count()


def loan_has_stop_payment(loan: Loan) -> bool:
    from loans.collection_policy import classify_failure_reason

    if loan.status == 'stopped':
        return True
    for payment in loan.payments.exclude(failure_reason='').exclude(failure_reason=None):
        if classify_failure_reason(payment.failure_reason) == 'stop_payment':
            return True
    for collection in loan.collection_payments.exclude(failure_reason='').exclude(failure_reason=None):
        if classify_failure_reason(collection.failure_reason) == 'stop_payment':
            return True
    return False


def stop_payment_blocks(loan: Loan, rules: dict) -> bool:
    if rules['stop_payment_policy'] != 'block':
        return False
    if rules['history_scope'] == 'all_loans':
        customer = loan.customer
        return any(loan_has_stop_payment(item) for item in customer.loans.all())
    return loan_has_stop_payment(loan)


def open_installments(loan: Loan) -> list:
    """Installments still owed, oldest first. Scheduled and processing both count."""
    rows = [
        payment for payment in _installment_payments(loan)
        if payment.status in REMAINING_PAYMENT_STATUSES
    ]
    rows.sort(key=lambda payment: (payment.scheduled_date or payment.created_at, str(payment.id)))
    return rows


def installment_is_processing(loan: Loan, payment) -> bool:
    if payment.status == 'pending':
        return True
    return loan.collection_payments.filter(payment_id=payment.id, status='processing').exists()


def penultimate_is_processing(loan: Loan) -> bool:
    """The payment before the last open installment is still processing."""
    rows = open_installments(loan)
    if len(rows) < 2:
        return False
    return installment_is_processing(loan, rows[-2])


def has_processing_payment(loan: Loan) -> bool:
    return (
        loan.payments.filter(status='pending').exists()
        or loan.collection_payments.filter(status='processing').exists()
    )


def processing_collection_summary(loan: Loan) -> dict:
    """In-flight amounts that must not reduce the refinance payoff."""
    amount = Decimal('0.00')
    counted = set()
    count = 0
    for collection in loan.collection_payments.filter(status='processing'):
        amount += money(collection.amount or Decimal('0.00'))
        if collection.payment_id:
            counted.add(collection.payment_id)
        count += 1
    for payment in loan.payments.filter(status='pending'):
        if payment.id in counted:
            continue
        amount += money(payment.amount or Decimal('0.00'))
        count += 1
    return {'count': count, 'amount': money(amount)}


def required_collected_amount(loan: Loan, rules: dict | None = None) -> Decimal:
    rules = rules or rules_for_loan(loan)
    principal = money(loan.principal or Decimal('0.00'))
    return money(principal * rules['min_repayment_percent'] / Decimal('100'))


def required_cash_brokerage_collected_amount(loan: Loan, rules: dict | None = None) -> Decimal:
    """Owner threshold on cash capital plus financed brokerage; interest is excluded."""
    from loans.services import LoanService

    rules = rules or rules_for_loan(loan)
    financed_base = LoanService.initial_interest_base(loan)
    return money(
        financed_base
        * rules['min_cash_brokerage_repayment_percent']
        / Decimal('100')
    )


def remaining_window_for_loan(loan: Loan) -> dict:
    rules = rules_for_loan(loan)
    remaining = remaining_payment_count(loan)
    max_remaining = rules['max_remaining']
    return {
        'remaining_payments': remaining,
        'max_remaining': max_remaining,
        'window': 'configured',
        'in_window': 1 <= remaining <= max_remaining,
    }


def _eligible_again_note(loan: Loan) -> str:
    """The day the last in-flight collection settles, when the customer can renew again."""
    from django.utils import timezone

    due = (
        loan.collection_payments.filter(status='processing', settlement_due_at__isnull=False)
        .order_by('-settlement_due_at')
        .values_list('settlement_due_at', flat=True)
        .first()
    )
    if due is None:
        return ''
    day = timezone.localtime(due).date()
    return f' Eligible again on {day:%B} {day.day}, {day.year}.'


def _processing_failure(loan: Loan, rules: dict) -> str | None:
    if has_processing_payment(loan):
        return 'Early renewal is unavailable while a collection is processing.' + _eligible_again_note(loan)
    return None


def _stop_payment_failure(loan: Loan, rules: dict) -> str | None:
    if not stop_payment_blocks(loan, rules):
        return None
    if rules['history_scope'] == 'all_loans':
        return 'Early renewal is blocked by a stop payment on this customer\'s loans.'
    return 'Early renewal is blocked by a stop payment on this loan.'


def _no_payments_left_failure(loan: Loan, rules: dict) -> str | None:
    if remaining_payment_count(loan) < 1:
        return 'Early renewal is only available while payments are still remaining.'
    return None


def _remaining_payments_failure(loan: Loan, rules: dict) -> str | None:
    max_remaining = rules['max_remaining']
    if remaining_payment_count(loan) <= max_remaining:
        return None
    if max_remaining == 1:
        return 'Early renewal for this loan is available with 1 payment left.'
    return f'Early renewal for this loan is available with 1 to {max_remaining} payments left.'


def _completed_payments_failure(loan: Loan, rules: dict) -> str | None:
    if completed_payment_count(loan) < rules['min_completed_payments']:
        return 'At least one payment must be successfully completed before renewal.'
    return None


def _repayment_percent_failure(loan: Loan, rules: dict) -> str | None:
    collected = successfully_collected_amount(loan)
    required = required_collected_amount(loan, rules)
    if collected >= required:
        return None
    return (
        f'Completed collections of ${collected} are below the required '
        f'${required} ({rules["min_repayment_percent"]}% of the original cash principal).'
    )


def _cash_brokerage_repayment_percent_failure(loan: Loan, rules: dict) -> str | None:
    collected = successfully_collected_amount(loan)
    required = required_cash_brokerage_collected_amount(loan, rules)
    if collected >= required:
        return None
    return (
        f'Completed collections of ${collected} are below the required ${required} '
        f'({rules["min_cash_brokerage_repayment_percent"]}% of cash principal plus '
        'financed brokerage, excluding interest).'
    )


def _no_balance_failure(loan: Loan, rules: dict) -> str | None:
    if money(loan.balance or Decimal('0.00')) <= 0:
        return 'There is no remaining balance to renew against.'
    return None


def _renewal_checks(rules: dict) -> list:
    """(rule key, check) in the long-standing message order.

    A None key is always required. A rule the owner set to Allow is left out,
    so it can never make an OR combination pass on its own.
    """
    checks = []
    if rules['processing_policy'] == 'block':
        checks.append(('processing', _processing_failure))
    if rules['stop_payment_policy'] == 'block':
        checks.append(('stop_payment', _stop_payment_failure))
    checks += [
        (None, _no_payments_left_failure),
        ('remaining_payments', _remaining_payments_failure),
        ('completed_payments', _completed_payments_failure),
        ('repayment_percent', _repayment_percent_failure),
        ('cash_brokerage_repayment_percent', _cash_brokerage_repayment_percent_failure),
        (None, _no_balance_failure),
    ]
    return checks


def rules_pass(failures: dict, operators: dict) -> bool:
    """Combine the active rules left to right with the owner's AND/OR operators."""
    result = None
    for key, _label in RENEWAL_RULES:
        if key not in failures:
            continue
        passed = failures[key] is None
        if result is None:
            result = passed
        elif operators.get(key) == 'or':
            result = result or passed
        else:
            result = result and passed
    return True if result is None else result


def early_renewal_ineligible_reason(loan: Loan) -> str | None:
    rules = rules_for_loan(loan)
    if not rules['enabled']:
        return 'Renewals are turned off for this lender.'
    if loan.status != 'active':
        return 'Early renewal is only available on an active collecting loan.'
    if is_arrive_customer(loan.customer):
        return 'Early renewal is not available for Arrive applications.'

    checks = _renewal_checks(rules)
    operators = rules['rule_operators']
    if all(value == 'and' for value in operators.values()):
        # Every rule is required: stop at the first failure.
        for _key, check in checks:
            reason = check(loan, rules)
            if reason:
                return reason
        return None

    for key, check in checks:
        if key is None:
            reason = check(loan, rules)
            if reason:
                return reason
    failures = {key: check(loan, rules) for key, check in checks if key is not None}
    if rules_pass(failures, operators):
        return None
    reasons = [reason for reason in failures.values() if reason]
    return 'Renewal rules not met: ' + ' '.join(reasons)


def is_early_renewal_eligible(loan: Loan) -> bool:
    return early_renewal_ineligible_reason(loan) is None


def eligible_early_renewal_loan(customer: Customer):
    if is_arrive_customer(customer):
        return None
    if customer.loans.filter(status__in=IN_PROGRESS_APPLICATION_STATUSES).exists():
        return None
    loan = (
        customer.loans.filter(status='active')
        .order_by('-created_at')
        .first()
    )
    if loan is None or not is_early_renewal_eligible(loan):
        return None
    return loan


def suggested_renewal_principal(loan: Loan) -> Decimal:
    requested = getattr(loan.customer, 'requested_loan_amount', None)
    if requested:
        amount = money(requested)
        if amount > 0:
            return amount
    return money(loan.principal or Decimal('0.00'))


def settlement_amount(loan: Loan) -> Decimal:
    """Cash required to close this loan today.

    Payoff today is used when the daily engine can quote it, so a renewal
    does not collect interest that has not been earned. The contractual
    balance is used when that quote is unavailable.
    """
    from loans.services import LoanService

    payoff, _unused = LoanService.payoff_today_amount(loan)
    if payoff is None:
        return money(loan.balance or Decimal('0.00'))
    return money(payoff)


def early_renewal_offer(loan: Loan, new_principal=None) -> dict:
    old_balance = settlement_amount(loan)
    principal = (
        money(new_principal)
        if new_principal is not None
        else suggested_renewal_principal(loan)
    )
    net = money(principal - old_balance)
    net_to_client = net if net > 0 else Decimal('0.00')
    window = remaining_window_for_loan(loan)
    processing = processing_collection_summary(loan)
    return {
        'eligible': is_early_renewal_eligible(loan),
        'remaining_payments': window['remaining_payments'],
        'max_remaining': window['max_remaining'],
        'window': window['window'],
        'old_loan_id': str(loan.id),
        'old_balance': str(old_balance),
        'remaining_balance': str(old_balance),
        'amount_deducted': str(old_balance),
        'new_loan_amount': str(principal),
        'net_to_client': str(net_to_client),
        'new_amount_covers_balance': net > 0,
        'processing_payment_count': processing['count'],
        'processing_payments_excluded': str(processing['amount']),
    }


def renewal_payoff_amount(loan: Loan) -> Decimal:
    previous = getattr(loan, 'previous_loan', None)
    if previous is None:
        return Decimal('0.00')
    stored = getattr(loan, 'renewal_payoff_amount', None)
    if stored is not None:
        return money(stored)
    return settlement_amount(previous)


def disbursement_amount(loan: Loan) -> Decimal:
    principal = money(loan.principal or Decimal('0.00'))
    payoff = renewal_payoff_amount(loan)
    net = money(principal - payoff)
    if net <= 0:
        raise ValueError(
            'New loan amount must be greater than the old loan balance.'
        )
    return net
