"""Owner-controlled collection stop policy and problematic-account flags.

Closed bank accounts stop Zum collections immediately (Stopped +
Unscheduled). One or two NSF/other misses move the loan to In Collections
(defaulted) and keep sending. After N consecutive failed collections (default 3), the
loan is Stopped until staff reactivate with a new agreement.
"""
COLLECTION_CONSECUTIVE_FAILURES_FROM_KEY = 'COLLECTION_CONSECUTIVE_FAILURES_FROM'

COLLECTION_AUTO_STOP_MODE_KEY = 'COLLECTION_AUTO_STOP_MODE'
COLLECTION_AUTO_STOP_MISSED_COUNT_KEY = 'COLLECTION_AUTO_STOP_MISSED_COUNT'
AUTO_STOP_MODE_MANUAL = 'manual'
AUTO_STOP_MODE_AFTER_MISSED = 'after_missed'
DEFAULT_AUTO_STOP_MODE = AUTO_STOP_MODE_AFTER_MISSED
DEFAULT_AUTO_STOP_MISSED_COUNT = 3
NSF_PROBLEM_THRESHOLD = 3
STOP_PAYMENT_PROBLEM_THRESHOLD = 2
OTHER_PROBLEM_THRESHOLD = 2
MIXED_PROBLEM_THRESHOLD = 3


def _setting_value(key, default):
    from accounts.models import GlobalSetting

    raw = GlobalSetting.get_value(key, default)
    if raw is None or str(raw).strip() == '':
        return default
    return str(raw).strip()


def auto_stop_mode() -> str:
    mode = _setting_value(COLLECTION_AUTO_STOP_MODE_KEY, DEFAULT_AUTO_STOP_MODE).lower()
    if mode == AUTO_STOP_MODE_MANUAL:
        return AUTO_STOP_MODE_MANUAL
    return AUTO_STOP_MODE_AFTER_MISSED


def auto_stop_missed_count() -> int:
    raw = _setting_value(
        COLLECTION_AUTO_STOP_MISSED_COUNT_KEY,
        str(DEFAULT_AUTO_STOP_MISSED_COUNT),
    )
    try:
        count = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_AUTO_STOP_MISSED_COUNT
    return max(1, min(count, 20))


def classify_failure_reason(reason: str | None) -> str:
    text = (reason or '').lower().replace('_', ' ').replace('-', ' ')
    compact = text.replace(' ', '')
    if (
        'accountclosed' in compact
        or 'closedaccount' in compact
    ):
        return 'account_closed'
    if 'stoppayment' in compact or 'stop pay' in text:
        return 'stop_payment'
    if (
        'nsf' in compact
        or 'insufficient' in compact
        or 'nonsufficient' in compact
    ):
        return 'nsf'
    return 'other'


def is_account_closed_reason(reason: str | None) -> bool:
    return classify_failure_reason(reason) == 'account_closed'


def arrangement_cutoff(loan):
    dates = [value for value in (loan.collections_recovered_at,
             getattr(loan, 'collections_arrangement_started_at', None)) if value]
    return max(dates) if dates else None


def is_fee_only_collection(collection):
    from .services import LoanService
    return bool(collection.payment_id and LoanService.is_non_installment_fee_payment(collection.payment))


def consecutive_failure_count(loan):
    """Count the terminal failure streak in attempt order within this agreement.

    Unsettled attempts interrupt proof of a consecutive streak; fee-only
    collections and cancellations are not installment repayments.
    """
    from django.utils.dateparse import parse_datetime
    from django.utils import timezone
    from .services import LoanService
    cutoff = arrangement_cutoff(loan)
    raw = _setting_value(COLLECTION_CONSECUTIVE_FAILURES_FROM_KEY, '')
    activation = parse_datetime(raw) if raw else None
    if activation and timezone.is_naive(activation):
        activation = timezone.make_aware(activation)
    if activation and (not cutoff or activation > cutoff):
        cutoff = activation
    events = []
    attempts = loan.collection_payments.select_related('payment').all()
    for attempt in attempts:
        if cutoff and attempt.initiated_at <= cutoff:
            continue
        if attempt.status == 'cancelled' or is_fee_only_collection(attempt):
            continue
        events.append((attempt.initiated_at, str(attempt.pk), attempt.status))
    # A successful manual/Interac repayment also interrupts a failure streak.
    for payment in loan.payments.filter(status='completed', type__in=('manual', 'etransfer')):
        if not payment.processed_at or (cutoff and payment.processed_at <= cutoff):
            continue
        if LoanService.is_non_installment_fee_payment(payment):
            continue
        if payment.collection_attempts.exists():
            continue
        events.append((payment.processed_at, str(payment.pk), 'completed'))
    count = 0
    for _, _, status in sorted(events, reverse=True):
        if status not in ('failed', 'returned', 'rejected'):
            break
        count += 1
    return count


def loan_failure_counts(loan, *, since_recovery=False) -> dict:
    counts = {
        'nsf': 0,
        'stop_payment': 0,
        'account_closed': 0,
        'other': 0,
        'total': 0,
    }
    collections = loan.collection_payments.filter(status__in=['failed', 'returned', 'rejected']).select_related('payment')
    cutoff = arrangement_cutoff(loan)
    if since_recovery and cutoff:
        # A delayed return belongs to the agreement under which it was sent.
        collections = collections.filter(
            initiated_at__gt=cutoff,
        )
    for collection in collections:
        if is_fee_only_collection(collection):
            continue
        kind = classify_failure_reason(collection.failure_reason)
        counts[kind] += 1
        counts['total'] += 1
    return counts


def problematic_reasons(counts: dict) -> list[str]:
    labels = []
    if counts.get('account_closed'):
        labels.append('account closed')
    if counts.get('nsf', 0) >= NSF_PROBLEM_THRESHOLD:
        labels.append(f"{counts['nsf']} NSF")
    if counts.get('stop_payment', 0) >= STOP_PAYMENT_PROBLEM_THRESHOLD:
        labels.append(f"{counts['stop_payment']} stop payment")
    if counts.get('other', 0) >= OTHER_PROBLEM_THRESHOLD:
        labels.append(f"{counts['other']} other returned")
    if (
        not labels
        and counts.get('total', 0) >= MIXED_PROBLEM_THRESHOLD
    ):
        labels.append(f"{counts['total']} returned collections")
    return labels


def is_problematic_counts(counts: dict) -> bool:
    return bool(problematic_reasons(counts))


def stop_history_reason(loan, reason: str | None = None) -> str:
    """Reason recorded when collections are stopped without a single return code."""
    counts = loan_failure_counts(loan, since_recovery=True)
    if counts.get('account_closed'):
        return 'Collections stopped: account closed'
    return f'Collections stopped: {consecutive_failure_count(loan)} consecutive failed collections'


def should_stop_collections(loan, reason: str | None) -> bool:
    """Stop for a closed account or N consecutive failures in this arrangement."""
    if is_account_closed_reason(reason):
        return True
    counts = loan_failure_counts(loan, since_recovery=True)
    if counts.get('account_closed'):
        return True
    if auto_stop_mode() != AUTO_STOP_MODE_AFTER_MISSED:
        return False
    return consecutive_failure_count(loan) >= auto_stop_missed_count()


def should_enter_collections(loan, reason: str | None) -> bool:
    """First missed NSF/other stays in collections and keeps sending."""
    if is_account_closed_reason(reason):
        return False
    if should_stop_collections(loan, reason):
        return False
    return consecutive_failure_count(loan) >= 1


def should_auto_stop_loan(loan, reason: str | None) -> bool:
    """True when this failure should stop future Zum collections."""
    return should_stop_collections(loan, reason)


def should_convert_defaulted_to_stopped(loan) -> bool:
    """Historical defaulted loans that were actually stopped, not in-collections."""
    counts = loan_failure_counts(loan, since_recovery=True)
    if counts.get('account_closed'):
        return True
    if counts.get('total', 0) == 0:
        return True
    if auto_stop_mode() == AUTO_STOP_MODE_AFTER_MISSED:
        return consecutive_failure_count(loan) >= auto_stop_missed_count()
    return False


def collection_risk_payload(loan) -> dict:
    counts = loan_failure_counts(loan)
    reasons = problematic_reasons(counts)
    return {
        'is_problematic': bool(reasons),
        'risk_label': (
            f'This is a problematic account ({", ".join(reasons)})'
            if reasons
            else ''
        ),
        'nsf_count': counts['nsf'],
        'stop_payment_count': counts['stop_payment'],
        'account_closed_count': counts['account_closed'],
        'returned_count': counts['total'],
    }


def settings_payload() -> dict:
    return {
        'mode': auto_stop_mode(),
        'missed_count': auto_stop_missed_count(),
        'account_closed_always_stops': True,
        'nsf_warning_count': NSF_PROBLEM_THRESHOLD,
        'stop_payment_warning_count': STOP_PAYMENT_PROBLEM_THRESHOLD,
    }


def save_settings(*, mode: str, missed_count: int | None = None) -> dict:
    from accounts.models import GlobalSetting

    normalized = (
        AUTO_STOP_MODE_MANUAL
        if str(mode).strip().lower() == AUTO_STOP_MODE_MANUAL
        else AUTO_STOP_MODE_AFTER_MISSED
    )
    GlobalSetting.objects.update_or_create(
        key=COLLECTION_AUTO_STOP_MODE_KEY,
        defaults={
            'value': normalized,
            'description': 'manual = staff stop loans; after_missed = auto-stop after N consecutive failed collections',
        },
    )
    if missed_count is not None:
        count = max(1, min(int(missed_count), 20))
        GlobalSetting.objects.update_or_create(
            key=COLLECTION_AUTO_STOP_MISSED_COUNT_KEY,
            defaults={
                'value': str(count),
                'description': 'Auto-stop a loan after this many consecutive failed collections (when mode is after_missed)',
            },
        )
    return settings_payload()


def annotate_problematic_loans(loan_ids):
    """Return {loan_id: risk_payload} for the given loans."""
    from .models import Loan

    payload = {}
    loans = (
        Loan.objects.filter(id__in=list(loan_ids))
        .prefetch_related('collection_payments')
    )
    for loan in loans:
        payload[str(loan.id)] = collection_risk_payload(loan)
    return payload
