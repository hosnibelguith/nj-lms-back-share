# loans/tasks.py
"""
Simplified Loan Tasks - Only Loan and Payment models.
"""
from celery import shared_task
from django.db import transaction
from django.utils import timezone
from django.db import transaction
from datetime import timedelta
import logging
import uuid

from config.tenant_context import get_current_tenant_database

logger = logging.getLogger(__name__)


@shared_task
def send_contract_task(loan_id: str):
    """Send contract via DocuSign."""
    from .models import Loan

    try:
        loan = Loan.objects.get(id=loan_id)
    except Loan.DoesNotExist:
        logger.error(f"Loan {loan_id} not found")
        return False

    if loan.status not in ['ibv_pending', 'pending']:
        logger.warning(f"Loan {loan_id} not pending signature request")
        return False

    # TODO: Integrate with DocuSign API
    # 1. Generate contract PDF
    # 2. Send to DocuSign
    # 3. Get envelope_id

    # For now, placeholder
    contract_id = f"docusign_{uuid.uuid4().hex[:12]}"
    loan.mark_contract_sent(contract_id)

    logger.info(f"Contract sent for loan {loan_id}, contract_id={contract_id}")
    return True


@shared_task
def process_scheduled_payments(tenant_database_alias: str = None):
    """
    Initiate Zūm EFT collections for payments whose send window has opened.

    Instructions are sent after 7:00 PM America/Toronto on the calendar day
    before the adjusted payment date. Overdue rows remain eligible as catch-up.
    """
    from .business_calendar import is_instruction_send_ready, local_today
    from .models import Payment
    from .services import LoanService
    from .zumrails import CollectionService

    today = local_today()
    latest_due = today + timedelta(days=1)

    payments = Payment.objects.filter(
        scheduled_date__lte=latest_due,
        status='scheduled',
        loan__status__in=['active', 'defaulted'],
        loan__collection_mode='eft',
    ).select_related(
        'loan',
        'loan__customer',
        'loan__collections_account',
        'loan__bank_account',
    )

    logger.info("Queuing %s scheduled payments for Zūm collection", payments.count())

    initiated = 0
    skipped = 0
    errors = 0

    for payment in payments:
        if not is_instruction_send_ready(payment.scheduled_date):
            skipped += 1
            continue
        if payment.collection_attempts.filter(status__in=['processing', 'completed']).exists():
            skipped += 1
            continue
        if not LoanService.is_deferral_fee_payment(payment) and LoanService.close_if_fully_paid(payment.loan):
            skipped += 1  # Daily payoff is $0: the loan was closed instead of debited.
            continue

        try:
            CollectionService.initiate(
                loan=payment.loan,
                amount=payment.amount,
                payment=payment,
                user=None,
            )
            payment.status = 'pending'
            payment.save(update_fields=['status'])
            initiated += 1
        except Exception as exc:
            logger.error("Error initiating collection for payment %s: %s", payment.id, exc)
            errors += 1

    logger.info(
        "Scheduled collections: initiated=%s skipped=%s errors=%s",
        initiated,
        skipped,
        errors,
    )
    return {'initiated': initiated, 'skipped': skipped, 'errors': errors}


@shared_task
def check_defaulted_loans(tenant_database_alias: str = None, *, loan_ids=None):
    """
    Apply collection policy to EFT loans, excluding failures before recovery.
    """
    from .models import Loan
    from .collection_policy import should_enter_collections, should_stop_collections, stop_history_reason

    changed = 0
    candidates = Loan.objects.filter(status__in=['active', 'defaulted'], collection_mode='eft')
    if loan_ids is not None:
        candidates = candidates.filter(pk__in=loan_ids)
    for loan_id in candidates.values_list('pk', flat=True):
        with transaction.atomic():
            loan = Loan.objects.select_for_update().filter(
                pk=loan_id, status__in=['active', 'defaulted'], collection_mode='eft',
            ).first()
            if loan is None:
                continue
            if should_stop_collections(loan, ''):
                loan.mark_stopped(notes=stop_history_reason(loan))
                changed += 1
                logger.warning("Loan %s stopped (missed collections)", loan.id)
            elif loan.status == 'active' and should_enter_collections(loan, ''):
                loan.mark_defaulted(notes='Moved to collections after missed payment')
                changed += 1
                logger.warning("Loan %s moved to collections", loan.id)

    logger.info("Updated %s loans from collection policy", changed)
    return changed


@shared_task
def send_payment_reminders(tenant_database_alias: str = None):
    """
    Send payment reminders for payments due tomorrow.
    Run daily via celery beat.
    """
    from .models import Payment

    tomorrow = timezone.localdate() + timedelta(days=1)

    payments = Payment.objects.filter(
        scheduled_date=tomorrow,
        status='scheduled'
    ).select_related('loan', 'loan__customer')

    sent = 0
    for payment in payments:
        customer = payment.loan.customer

        # TODO: Send SMS/Email reminder
        # from communications.tasks import send_sms
        # send_sms.delay(str(customer.id), f"Payment reminder: ${payment.amount} due tomorrow")

        logger.info(f"Reminder sent to {customer.email} for ${payment.amount}")
        sent += 1

    logger.info(f"Sent {sent} payment reminders")
    return sent


@shared_task
def create_payment_schedule(loan_id: str, schedule: list):
    """
    Create payment schedule for a loan.

    schedule = [
        {'date': '2024-01-15', 'amount': 100.00},
        {'date': '2024-01-30', 'amount': 100.00},
        ...
    ]
    """
    from .models import Loan, Payment

    try:
        loan = Loan.objects.get(id=loan_id)
    except Loan.DoesNotExist:
        logger.error(f"Loan {loan_id} not found")
        return False

    for item in schedule:
        Payment.objects.create(
            loan=loan,
            amount=item['amount'],
            scheduled_date=item['date'],
            type='scheduled',
            status='scheduled'
        )

    logger.info(f"Created {len(schedule)} payments for loan {loan_id}")
    return True


@shared_task
def process_collection_settlements(tenant_database_alias: str = None):
    from .zumrails import SettlementService

    completed = SettlementService.process_due()
    logger.info("Completed %s collection settlements", completed)
    return {"completed": completed}


@shared_task
def send_early_renewal_offers(tenant_database_alias: str = None):
    """Email eligible collecting clients once per loan."""
    from django.conf import settings

    from communications.models import Communication, CommunicationTemplate
    from communications.tasks import send_template_message
    from loans.models import Loan
    from loans.renewal import (
        EARLY_RENEWAL_TEMPLATE_NAME,
        early_renewal_offer,
        eligible_early_renewal_loan,
    )

    template = CommunicationTemplate.objects.filter(
        name=EARLY_RENEWAL_TEMPLATE_NAME,
        type='email',
        is_active=True,
    ).first()
    if template is None:
        logger.warning('Early renewal email skipped: template %s missing', EARLY_RENEWAL_TEMPLATE_NAME)
        return {'sent': 0, 'skipped': 0}

    frontend_url = getattr(settings, 'FRONTEND_URL', 'http://localhost:3000').rstrip('/')
    sent = 0
    skipped = 0
    loans = (
        Loan.objects.filter(status='active')
        .select_related('customer')
        .order_by('created_at')
    )
    for loan in loans:
        eligible = eligible_early_renewal_loan(loan.customer)
        if eligible is None or eligible.id != loan.id:
            skipped += 1
            continue
        offer = early_renewal_offer(loan)
        if not offer.get('new_amount_covers_balance'):
            skipped += 1
            continue
        already_sent = Communication.objects.filter(
            loan=loan,
            direction='outbound',
            template_name=EARLY_RENEWAL_TEMPLATE_NAME,
        ).exists()
        if already_sent:
            skipped += 1
            continue
        send_template_message.delay(
            str(loan.customer_id),
            str(template.id),
            str(loan.id),
            tenant_database_alias=get_current_tenant_database(),
            extra_context={
                'old_balance': offer['old_balance'],
                'remaining_balance': offer['remaining_balance'],
                'amount_deducted': offer['amount_deducted'],
                'new_loan_amount': offer['new_loan_amount'],
                'net_to_client': offer['net_to_client'],
                'remaining_payments': str(offer['remaining_payments']),
                'portal_url': f'{frontend_url}/customer/loans',
            },
        )
        sent += 1
    logger.info('Early renewal offers sent=%s skipped=%s', sent, skipped)
    return {'sent': sent, 'skipped': skipped}
