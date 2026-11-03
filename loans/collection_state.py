"""Repayment recovery and explicit Interac arrangements, independent of pricing."""
from django.db import transaction
from django.db.models import Max
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import Loan


def sync_customer_status(loan):
    """Keep the existing customer statuses in line with the current loans.

    ``active`` is a collecting loan with a balance. ``refinances`` is a
    refinance already started, or the payment before the last one is still
    processing. ``renewals`` is a paid-off loan at a zero balance, with no
    collecting loan left open. ``collections`` wins when a loan is defaulted
    or stopped.
    """
    from loans.renewal import IN_PROGRESS_APPLICATION_STATUSES, penultimate_is_processing

    customer = loan.customer
    collecting = customer.loans.filter(status='active', balance__gt=0)
    if customer.loans.filter(status__in=['defaulted', 'stopped']).exists():
        status = 'collections'
    elif customer.loans.filter(
        previous_loan__isnull=False,
        status__in=IN_PROGRESS_APPLICATION_STATUSES,
    ).exists() or any(penultimate_is_processing(item) for item in collecting):
        status = 'refinances'
    elif not collecting.exists() and customer.loans.filter(balance__lte=0).exclude(
        status__in=['human_declined', 'expired', 'ibv_pending', 'pending', 'pending_signature', 'pending_id', 'pending_funding']
    ).exists():
        status = 'renewals'
    else:
        status = 'active'
    if customer.status != status:
        customer.status = status
        customer.save(update_fields=['status', 'updated_at'])


@transaction.atomic
def interac_arrangement(loan, user):
    loan = Loan.objects.select_for_update().get(pk=loan.pk)
    if loan.status not in ('active', 'defaulted', 'stopped') or not loan.funded_at or loan.balance <= 0:
        raise ValueError('An Interac arrangement requires an outstanding funded loan.')
    if loan.collection_payments.filter(status='processing').exists() or loan.payments.filter(status='pending').exists():
        raise ValueError('An EFT is already processing. Resolve it before starting an Interac arrangement.')
    if loan.collection_mode == 'interac' and loan.status == 'active':
        return loan
    previous_status = loan.status
    loan.collection_mode = 'interac'
    loan.active_status_payment = None
    loan.status = 'active'
    loan.is_active = True
    loan.collections_recovered_at = timezone.now()
    loan.collections_arrangement_started_at = loan.collections_recovered_at
    loan.collections_recovery_payment = None
    loan._activity_actor = user
    loan.save(update_fields=['collection_mode', 'status', 'is_active', 'collections_recovered_at', 'collections_arrangement_started_at',
                             'collections_recovery_payment', 'active_status_payment', 'updated_at'])
    loan.unschedule_remaining_payments()
    from .services import LoanService
    LoanService.repack_open_installments(loan)
    loan.log_state_event(event_type='reactivated', previous_status=previous_status, new_status='active',
                         user=user, notes='Interac Arrangement confirmed; all future EFT collections disabled.')
    sync_customer_status(loan)
    return loan


@transaction.atomic
def resume_eft(loan, user, **schedule):
    from .services import LoanService

    loan = Loan.objects.select_for_update().get(pk=loan.pk)
    if loan.collection_mode != 'interac' or loan.status != 'active' or not loan.funded_at or loan.balance <= 0:
        raise ValueError('Only an active Interac arrangement with a remaining balance can resume EFT.')
    if schedule['start_date'] <= timezone.localdate():
        raise ValueError('Choose a future first EFT payment date.')
    if loan.collection_payments.filter(status='processing').exists() or loan.payments.filter(status='pending').exists():
        raise ValueError('Resolve the processing payment before resuming EFT.')
    loan.collection_mode = 'eft'
    loan.active_status_payment = None
    loan.collections_recovered_at = timezone.now()
    loan.collections_arrangement_started_at = loan.collections_recovered_at
    loan.collections_recovery_payment = None
    loan.reactivate(user=user, notes='Interac arrangement ended; staff confirmed Resume EFT.')
    LoanService.adjust_payment_schedule(
        loan,
        user=user,
        preserve_totals=True,
        replace_open_extras=True,
        **schedule,
    )
    if loan.payments.filter(status='scheduled', scheduled_date__lte=timezone.localdate()).exists():
        raise ValueError('The schedule contains past or same-day installments. Adjust those dates before resuming EFT.')
    sync_customer_status(loan)
    return loan


@transaction.atomic
def recover_after_receipt(loan, payment, *, collection=None, user=None):
    loan = Loan.objects.select_for_update().get(pk=loan.pk)
    from .services import LoanService

    if loan.status not in ('active', 'defaulted') or loan.balance <= 0 or payment is None or payment.status != 'completed':
        return loan
    if LoanService.is_deferral_fee_payment(payment):
        return loan
    failures = loan.collection_payments.filter(status__in=['failed', 'returned', 'rejected'])
    latest = failures.aggregate(value=Max(Coalesce('returned_at', 'initiated_at')))['value']
    if collection is not None:
        if collection.status != 'completed' or (latest and collection.initiated_at <= latest):
            return loan
        recovered_at = collection.settled_at
    else:
        if payment.type not in ('manual', 'etransfer'):
            return loan
        recovered_at = payment.processed_at
        if latest and (payment.original_date or payment.scheduled_date) < timezone.localtime(latest).date():
            return loan
    if not recovered_at or (latest and recovered_at <= latest):
        return loan
    # A late receipt from a previous agreement must not change the current label.
    if loan.collections_recovered_at and recovered_at < loan.collections_recovered_at:
        return loan
    current = loan.active_status_payment
    if (collection is not None or payment.type == 'etransfer') and (
        current is None or current.processed_at is None or recovered_at >= current.processed_at
    ):
        loan.active_status_payment = payment
    if loan.status == 'defaulted':
        loan.collections_recovered_at = recovered_at
        loan.collections_recovery_payment = payment
        loan.reactivate(user=user, notes=f'Repayment received ({payment.id}); collections recovery via {payment.type}.')
    else:
        loan.save(update_fields=['active_status_payment', 'updated_at'])
    sync_customer_status(loan)
    return loan


def undo_receipt_recovery(loan, payment, *, user=None):
    if loan.active_status_payment_id == payment.id:
        from .services import LoanService
        previous = loan.payments.filter(status='completed', type__in=('scheduled', 'etransfer'))
        previous = previous.exclude(pk=payment.pk).exclude(LoanService.deferral_fee_filter())
        if loan.collections_recovered_at:
            previous = previous.filter(processed_at__gte=loan.collections_recovered_at)
        loan.active_status_payment = previous.order_by('-processed_at', '-created_at', '-id').first()
        loan.save(update_fields=['active_status_payment', 'updated_at'])
    if loan.collections_recovery_payment_id != payment.id:
        return
    loan.collections_recovered_at = None
    loan.collections_recovery_payment = None
    loan.mark_defaulted(user=user, notes=f'Recovery payment {payment.id} reverted or corrected.')
    sync_customer_status(loan)


@transaction.atomic
def restart_on_next_pay_date(loan, user=None, *, as_of=None):
    """Resume a stopped agreement at its next future pay date, without catch-up debits."""
    from .business_calendar import iter_unadjusted_dates, local_today, payment_date_fields
    from .services import LoanService

    loan = Loan.objects.select_for_update().get(pk=loan.pk)
    if loan.status != 'stopped' or loan.collection_mode != 'eft' or loan.balance <= 0:
        raise ValueError('Only stopped EFT loans with an outstanding balance can be restarted.')
    if loan.collection_payments.filter(status='processing').exists() or loan.payments.filter(status='pending').exists():
        raise ValueError('Resolve processing collections before restarting the schedule.')
    rows = list(loan.payments.filter(status__in=['scheduled', 'unscheduled']).order_by('scheduled_date', 'created_at'))
    installments = [row for row in rows if not LoanService.is_non_installment_fee_payment(row)]
    if not installments:
        raise ValueError('No remaining agreement installments; staff must confirm a new schedule.')
    first = installments[0]
    frequency = loan.schedule_frequency
    if not frequency:
        raise ValueError('The agreed payment frequency must be confirmed before restarting.')
    month_days = None
    if frequency == 'twice-monthly':
        month_days = [loan.twice_monthly_day_1, loan.twice_monthly_day_2]
        if not all(month_days):
            raise ValueError('The two agreed monthly payment days must be confirmed.')
    today = as_of or local_today()
    anchor = first.original_date or first.scheduled_date
    start_date = None
    for candidate in iter_unadjusted_dates(anchor, 520, LoanService._frequency_days(frequency), month_days):
        if payment_date_fields(candidate)['scheduled_date'] > today:
            start_date = candidate
            break
    if start_date is None:
        raise ValueError('Could not find the next future agreement date.')
    loan.reactivate(user=user, notes='Restarted on next agreed pay date; missed date deferred, no catch-up debit.')
    LoanService.adjust_payment_schedule(
        loan, payment_amount=first.amount, frequency=frequency, start_date=start_date,
        month_days=month_days, preserve_totals=True, replace_open_extras=True, user=user,
        notes='Missed installments shifted to the next agreed pay date; balance and fees preserved.',
    )
    sync_customer_status(loan)
    return loan
