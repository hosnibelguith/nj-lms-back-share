"""One-time fix: record the old loan's payoff for renewals that were funded without it.

The renewal sent the customer (new principal - full payoff), but the step that
records that payoff on the old loan failed after the money went out. The old
loan stayed open and kept collecting. The in-flight payment cannot be recalled,
so the payoff is recorded minus that payment, and the old loan is marked
Refinanced (no more debits). If the in-flight payment bounces, the normal
failure flow reopens the old loan with the NSF fee.
"""
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from .equal_installments import fingerprint, snapshot
from .models import FundedPayment, Loan, Payment

NOTE_PREFIX = 'Early renewal payoff from loan'


def _money(value):
    return Decimal(value or 0).quantize(Decimal('.01'))


def _note(renewal, in_flight):
    note = f'{NOTE_PREFIX} {renewal.id}'
    if in_flight['count']:
        note += (f'\nProcessing payments excluded from payoff: {in_flight["count"]} totaling ${in_flight["amount"]}. '
                 'They stay on this loan until they settle or return.')
    return note


def _received_date(renewal):
    from .services import LoanService
    funded_day = timezone.localtime(renewal.funded_at).date()
    return max(funded_day, timezone.localdate() - timedelta(days=LoanService.RECEIVED_PAYMENT_MAX_AGE_DAYS))


def _payoff_on(previous, day):
    """The payoff the receipt check uses, which is dated to the day the payoff is recorded."""
    from .renewal import settlement_amount
    from .services import LoanService
    quote = LoanService.daily_payoff_breakdown(previous, as_of_date=day, check_stored_balance=False)
    if quote.get('daily_payoff_available'):
        return _money(quote['payoff_today'])
    return _money(settlement_amount(previous))


def plan(renewal):
    from .renewal import processing_collection_summary
    previous = renewal.previous_loan
    result = {'renewal_loan_id': str(renewal.pk), 'customer': str(renewal.customer), 'previous_loan_id': str(previous.pk),
              'outcome': 'skipped', 'fingerprint': fingerprint(snapshot(previous)), 'summary': {}}

    def skip(reason):
        result['reason'] = reason
        return result

    if previous.status != 'active':
        return skip(f'Old loan is {previous.status}, not active.')
    if previous.payments.filter(type='manual', notes__startswith=f'{NOTE_PREFIX} {renewal.id}').exclude(status='cancelled').exists():
        return skip('The payoff is already recorded.')
    funding = FundedPayment.objects.filter(loan=renewal, status='completed').order_by('created_at').first()
    if funding is None:
        return skip('No completed funding payment on the renewal.')
    withheld = _money(renewal.principal) - _money(funding.amount)
    if withheld <= 0:
        return skip('Nothing was withheld for the old loan.')
    in_flight = processing_collection_summary(previous)
    payoff_today = _payoff_on(previous, _received_date(renewal))
    to_record = max(Decimal('0'), min(withheld, payoff_today) - _money(in_flight['amount']))
    result['summary'] = {
        'withheld_from_customer': str(withheld), 'in_flight_count': in_flight['count'], 'in_flight_amount': str(in_flight['amount']),
        'to_record_on_old_loan': str(to_record), 'old_balance_before': str(previous.balance),
        'old_payoff_on_funding_date': str(payoff_today), 'withheld_above_payoff': str(max(Decimal('0'), withheld - payoff_today)),
        'sent_to_customer': str(_money(funding.amount)),
    }
    result['outcome'] = 'ready'
    return result


def apply_plan(renewal, planned):
    from activity.models import ActivityHistory
    from .accounting import sync_account_entries
    from .renewal import processing_collection_summary
    from .services import LoanService
    previous = Loan.objects.select_for_update().get(pk=planned['previous_loan_id'])
    renewal = Loan.objects.select_for_update().get(pk=renewal.pk)
    if fingerprint(snapshot(previous)) != planned['fingerprint']:
        raise ValueError('The old loan changed after the preview.')
    fresh = plan(renewal)
    if fresh['outcome'] != 'ready' or fresh['summary'] != planned['summary']:
        raise ValueError('The saved fix does not match the current plan.')
    withheld = Decimal(planned['summary']['withheld_from_customer'])
    to_record = Decimal(planned['summary']['to_record_on_old_loan'])
    in_flight = processing_collection_summary(previous)
    payment_id = None
    if to_record > 0:
        payment = LoanService.record_payment(
            previous, to_record, payment_type='manual', received_date=_received_date(renewal),
            notes=_note(renewal, in_flight), user=None)
        payment_id = str(payment.pk)
    previous.refresh_from_db()
    if previous.status in ('active', 'defaulted', 'stopped') and in_flight['count']:
        previous.status = 'refinanced'
        previous.is_active = False
        previous.save(update_fields=['status', 'is_active', 'updated_at'])
    renewal.renewal_payoff_amount = withheld
    renewal.save(update_fields=['renewal_payoff_amount', 'updated_at'])
    ActivityHistory.objects.create(
        customer_id=renewal.customer_id, loan=previous, type='system', title='Renewal payoff recorded',
        description=(f'Loan {renewal.id} was funded without recording this loan\'s payoff. Recorded ${to_record} of the '
                     f'${withheld} withheld; ${in_flight["amount"]} is still processing and stays on this loan. Marked refinanced.'),
        metadata={'action': 'renewal_payoff_fix', 'renewal_loan_id': str(renewal.pk), 'payment_id': payment_id,
                  'summary': planned['summary']})
    sync_account_entries(previous.pk)
    return {'payment_id': payment_id, 'previous_status': previous.status}


def restore(renewal, applied):
    """Undo apply_plan. The normal revert refuses loans with a payment in flight, so it undoes the same steps directly."""
    from .accounting import sync_account_entries
    from .services import LoanService
    previous = Loan.objects.select_for_update().get(pk=applied['previous_loan_id'])
    previous.status = 'active'
    previous.is_active = True
    previous.save(update_fields=['status', 'is_active', 'updated_at'])
    payment_id = (applied.get('applied') or {}).get('payment_id')
    if payment_id:
        payment = Payment.objects.select_for_update().get(pk=payment_id)
        LoanService._unapply_recorded_payment(previous, payment)
        payment.status = 'cancelled'
        payment.processed_at = None
        payment.save(update_fields=['status', 'processed_at'])
        LoanService._align_scheduled_payments_to_balance(previous)
    Loan.objects.filter(pk=renewal.pk).update(renewal_payoff_amount=None, updated_at=timezone.now())
    sync_account_entries(previous.pk)


def candidates():
    return (Loan.objects.filter(previous_loan__isnull=False, funded_at__isnull=False, previous_loan__status='active')
            .select_related('customer', 'previous_loan').order_by('funded_at'))
