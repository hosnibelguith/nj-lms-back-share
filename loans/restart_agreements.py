"""Guarded recovery of staff agreements stopped by historical collection failures."""
from datetime import date
from decimal import Decimal, ROUND_CEILING
from django.db import transaction
from django.utils import timezone
from activity.models import ActivityHistory
from activity.services import log_staff_action
from .models import Loan
from .services import LoanService
from .collection_policy import should_stop_collections, should_enter_collections
from .business_calendar import iter_unadjusted_dates, local_today, payment_date_fields


def restart_plan(loan, *, as_of=None):
    if loan.status != 'stopped' or loan.balance <= 0 or not loan.funded_at:
        raise ValueError('Requires a stopped, funded loan with a positive balance.')
    if loan.collection_payments.filter(status='processing').exists() or loan.payments.filter(status='pending').exists():
        raise ValueError('Processing/pending payment: review before restarting.')
    restart = loan.state_events.filter(event_type='reactivated', created_by__isnull=False).order_by('-created_at').first()
    stop = loan.state_events.filter(event_type='stopped').order_by('-created_at').first()
    if not restart or not stop or stop.created_at <= restart.created_at:
        raise ValueError('No staff restart followed by a system stop.')
    if stop.created_by_id or stop.notes != 'Auto-stopped after missed collections':
        raise ValueError('Latest stop is not the daily historical-failure stop.')
    if loan.collection_payments.filter(initiated_at__gte=restart.created_at).exists():
        raise ValueError('Collection attempt since latest staff restart: review first.')
    agreement = ActivityHistory.objects.filter(
        loan=loan, title='Payment Schedule Adjusted',
        created_at__gte=restart.created_at, created_at__lte=stop.created_at,
    ).order_by('-created_at').first()
    if not agreement:
        raise ValueError('Missing staff payment agreement.')
    details = agreement.metadata or {}
    try:
        anchor = date.fromisoformat(details['start_date'])
        amount = Decimal(details['payment_amount'])
        frequency = details['frequency']
        days = LoanService._frequency_days(frequency)
        month_days = LoanService._normalized_month_days(frequency, details.get('month_days'))
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise ValueError('Agreement dates/amount/frequency need staff review.') from exc
    if not amount.is_finite() or amount <= 0:
        raise ValueError('Agreement amount must be positive.')
    if frequency != loan.schedule_frequency:
        raise ValueError('Frequency changed since the agreement.')
    if month_days and month_days != [loan.twice_monthly_day_1, loan.twice_monthly_day_2]:
        raise ValueError('Monthly dates changed since the agreement.')
    rows = list(loan.payments.filter(status__in=['scheduled', 'unscheduled']).order_by('scheduled_date', 'id'))
    if not rows or sum((p.amount for p in rows), Decimal('0')) != loan.balance:
        raise ValueError('Open schedule total differs from the balance; review first.')
    if loan.collection_payments.filter(payment__in=rows, status='completed').exists():
        raise ValueError('An open installment has a completed collection.')
    if LoanService.loan_needs_collection_failure_fee_heal(loan):
        raise ValueError('Missing historical failure fees require reconciliation first.')
    today = as_of or local_today()
    next_date = next((d for d in iter_unadjusted_dates(anchor, 1040, days, month_days)
                      if payment_date_fields(d)['scheduled_date'] > today), None)
    if next_date is None:
        raise ValueError('No future agreement date found.')
    count = int((loan.balance / amount).to_integral_value(rounding=ROUND_CEILING))
    if count < 1 or count > 260:
        raise ValueError('Agreement requires an unsupported number of installments.')
    return dict(restart=restart, stop=stop, agreement=agreement, anchor=anchor,
                start_date=next_date, amount=amount, frequency=frequency, days=days,
                month_days=month_days, count=count, rows=rows)


@transaction.atomic
def restart_stopped_agreement(loan, *, user=None, as_of=None):
    loan = Loan.objects.select_for_update().get(pk=loan.pk)
    plan = restart_plan(loan, as_of=as_of)
    before = (loan.balance, loan.fee, loan.total_amount, loan.funded_at, loan.bank_account_id, loan.collections_account_id)
    fee_history_before = LoanService._failed_payment_interest_section(loan, loan.fee)
    # Retain rows as cancelled history; archived fee evidence prevents recharging.
    for row in plan['rows']:
        row.status = 'cancelled'
        if LoanService.is_collection_failure_extra_payment(row):
            row.notes = ((row.notes or '') + '\n' + LoanService.ARCHIVED_FAILURE_FEE_MARKER).strip()
        row.save(update_fields=['status', 'notes'])
    loan.reactivate(user=user, notes='Historical-failure repair: resume next agreed pay date, no catch-up debit or deferral fee.')
    # Preserve the actual staff agreement boundary, rather than forgiving new failures.
    loan.collections_recovered_at = plan['restart'].created_at
    loan.save(update_fields=['collections_recovered_at', 'updated_at'])
    payments = LoanService.generate_payment_schedule(
        loan, plan['count'], plan['amount'], plan['start_date'],
        frequency_days=plan['days'], schedule_total=loan.balance, month_days=plan['month_days'],
    )
    loan.refresh_from_db()
    after = (loan.balance, loan.fee, loan.total_amount, loan.funded_at, loan.bank_account_id, loan.collections_account_id)
    if after != before or sum(p.amount for p in payments) != loan.balance:
        raise ValueError('Balance or banking verification failed.')
    if should_stop_collections(loan, '') or should_enter_collections(loan, ''):
        raise ValueError('Loan still meets the current-agreement stop rule.')
    if LoanService.loan_needs_collection_failure_fee_heal(loan):
        raise ValueError('Historical fee evidence was not preserved.')
    if LoanService._failed_payment_interest_section(loan, loan.fee) != fee_history_before:
        raise ValueError('Historical fee totals changed.')
    log_staff_action(
        customer=loan.customer, loan=loan, user=user, type_value='payment_scheduled',
        title='Payment Schedule Adjusted',
        description=f'Historical-failure repair: next {plan["frequency"]} payment {payments[0].scheduled_date}, '
                    f'${plan["amount"]}; balance and fees preserved. No catch-up debit or deferral fee.',
        metadata=dict(action='historical_failure_restart', prior_agreement_id=str(plan['agreement'].pk),
                      frequency=plan['frequency'], start_date=str(plan['start_date']),
                      payment_amount=str(plan['amount']), month_days=plan['month_days'] or []),
    )
    return dict(loan_id=str(loan.pk), customer_id=str(loan.customer_id), customer=loan.customer.full_name,
                previous_status='stopped', status=loan.status,
                previous_start_date=str(plan['anchor']), next_payment_date=str(payments[0].scheduled_date),
                payment_amount=str(plan['amount']), frequency=plan['frequency'], balance=str(loan.balance),
                fee=str(loan.fee), total_amount=str(loan.total_amount),
                agreement_id=str(plan['agreement'].pk), recovery_cutoff=str(loan.collections_recovered_at),
                schedule=[dict(date=str(p.scheduled_date), amount=str(p.amount)) for p in payments])
