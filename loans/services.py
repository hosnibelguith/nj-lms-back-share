# loans/services.py
"""
Business logic services for loan operations.
Called by views and celery tasks.
"""
import logging
import re
from decimal import Decimal, ROUND_HALF_UP
from datetime import timedelta
from django.db import models, transaction
from django.utils import timezone
from config.tenant_context import get_current_tenant_database
from accounts.models import Customer, Lender
from . import business_calendar
from .models import CollectionPayment, FundedPayment, Loan, LoanFormula, Payment

logger = logging.getLogger(__name__)


class LoanService:
    """Service class for loan operations."""

    RECEIVED_PAYMENT_MAX_AGE_DAYS = 3
    DEFAULT_NSF_FEE_AMOUNT = Decimal('50.00')
    DEFAULT_BROKERAGE_PERCENT = Decimal('70.00')
    DEFAULT_INTEREST_PERCENT = Decimal('35.00')
    # Stopped loans still accept Interac/manual credits when PAD cannot run
    # (account closed / inactive). Do not reactivate; only reduce balance.
    STAFF_CREDIT_LOAN_STATUSES = ('active', 'defaulted', 'stopped')

    @staticmethod
    def money(value):
        return value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    @staticmethod
    def _lender_for_customer(customer: Customer | None) -> Lender:
        if customer is not None and getattr(customer, 'lender_id', None):
            return customer.lender
        return Lender.default()

    @staticmethod
    def lending_settings(lender: Lender | None = None) -> dict:
        lender = lender or Lender.default()
        default_formula = (
            LoanFormula.objects.filter(
                models.Q(lender=lender) | models.Q(lender__isnull=True),
                is_active=True,
                is_default=True,
            )
            .order_by('-created_at')
            .first()
        )
        default_brokerage = (
            default_formula.brokerage_percent
            if default_formula is not None
            else LoanService.DEFAULT_BROKERAGE_PERCENT
        )
        default_interest = (
            default_formula.repayment_percent
            if default_formula is not None
            else LoanService.DEFAULT_INTEREST_PERCENT
        )
        return {
            'require_government_id': lender.require_government_id,
            'lender_id': str(lender.id),
            'lender_name': lender.name,
            'lender_slug': lender.slug,
            'nsf_fee_amount': LoanService.money(
                lender.nsf_fee_amount
                if lender.nsf_fee_amount is not None
                else LoanService.DEFAULT_NSF_FEE_AMOUNT
            ),
            'brokerage_percent': LoanService.money(
                lender.brokerage_percent
                if lender.brokerage_percent is not None
                else default_brokerage
            ),
            'interest_percent': LoanService.money(
                lender.interest_percent
                if lender.interest_percent is not None
                else default_interest
            ),
        }

    @staticmethod
    def collection_failure_fee_amount(loan: Loan | None = None) -> Decimal:
        lender = LoanService._lender_for_customer(getattr(loan, 'customer', None))
        return LoanService.lending_settings(lender)['nsf_fee_amount']

    @staticmethod
    def normalize_received_payment_date(received_date=None):
        """Today by default; staff may backdate at most 3 days, never into the future."""
        today = timezone.localdate()
        if received_date is None:
            return today
        if received_date > today:
            raise ValueError('Received date cannot be in the future.')
        earliest = today - timedelta(days=LoanService.RECEIVED_PAYMENT_MAX_AGE_DAYS)
        if received_date < earliest:
            raise ValueError(
                f'Received date cannot be more than {LoanService.RECEIVED_PAYMENT_MAX_AGE_DAYS} days ago.'
            )
        return received_date

    @staticmethod
    def get_demo_first_payment_date():
        """
        First demo payment is Thursday of the week after this week.
        """
        today = timezone.localdate()
        days_until_thursday = (3 - today.weekday()) % 7

        this_week_thursday = today + timedelta(days=days_until_thursday)

        if this_week_thursday <= today:
            this_week_thursday += timedelta(days=7)

        return this_week_thursday + timedelta(days=7)

    @staticmethod
    def get_formula_for_amount(amount: Decimal, lender: Lender | None = None) -> LoanFormula | None:
        """
        Find exact active formula for requested amount.
        Fallback to default active formula if no exact amount match exists.
        """
        formula = LoanFormula.objects.filter(
            models.Q(lender=lender) | models.Q(lender__isnull=True),
            principal_amount=amount,
            is_active=True,
        ).order_by('-is_default', '-created_at').first()

        if formula:
            return formula

        return LoanFormula.objects.filter(
            models.Q(lender=lender) | models.Q(lender__isnull=True),
            is_active=True,
            is_default=True,
        ).order_by('-created_at').first()

    @staticmethod
    def calculate_from_formula(formula: LoanFormula, principal: Decimal) -> dict:
        return LoanService.calculate_from_pricing(
            principal=principal,
            brokerage_percent=formula.brokerage_percent,
        )

    @staticmethod
    def calculate_from_pricing(principal: Decimal, brokerage_percent: Decimal) -> dict:
        brokerage_fee = LoanService.money(
            principal * brokerage_percent / Decimal('100')
        )
        subtotal = LoanService.money(principal + brokerage_fee)

        return {
            'principal': principal,
            'brokerage_fee': brokerage_fee,
            'repayment_fee': Decimal('0.00'),
            'fee': brokerage_fee,
            'total_amount': subtotal,
        }

    @staticmethod
    def calculate_schedule_total(
        principal_balance: Decimal,
        annual_rate_percent: Decimal,
        start_date,
        num_payments: int,
        frequency_days: int,
    ) -> Decimal:
        """
        Interest is annualized and calculated by days outstanding.
        Simple MVP estimate:
        interest for each period = remaining_balance * annual_daily_rate * days
        """
        daily_rate = annual_rate_percent / Decimal('100') / Decimal('365')

        remaining = principal_balance
        total_interest = Decimal('0.00')

        for _ in range(num_payments):
            interest = remaining * daily_rate * Decimal(frequency_days)
            total_interest += interest

            principal_portion = principal_balance / Decimal(num_payments)
            remaining = max(Decimal('0.00'), remaining - principal_portion)

        return LoanService.money(principal_balance + total_interest)

    @staticmethod
    def get_interest_breakdown(loan: Loan, as_of_date=None, *, include_timeline: bool = True) -> dict:
        """
        Decompose a loan's already-priced fee into brokerage + day-by-day
        interest so staff can explain early-payoff savings or late-payoff
        additions. This reads the values already stored on the loan/formula
        and does NOT re-price the loan.

        planned interest = fee - brokerage fee
        planned duration = number_of_payments * frequency_days
        daily interest   = planned interest / planned duration
        actual interest  = daily interest * days the loan actually existed
        """
        money = LoanService.money
        principal = loan.principal or Decimal('0.00')
        formula = loan.formula
        brokerage_percent = (
            loan.pricing_brokerage_percent
            if loan.pricing_brokerage_percent is not None
            else getattr(formula, 'brokerage_percent', Decimal('0.00'))
        )

        if principal:
            brokerage_fee = money(
                principal * brokerage_percent / Decimal('100')
            )
        else:
            brokerage_fee = Decimal('0.00')

        planned_interest = (loan.fee or Decimal('0.00')) - brokerage_fee
        if planned_interest < 0:
            planned_interest = Decimal('0.00')
        planned_interest = money(planned_interest)

        if loan.pricing_number_of_payments and loan.pricing_frequency_days:
            planned_days = (
                int(loan.pricing_number_of_payments)
                * int(loan.pricing_frequency_days)
            )
        elif formula:
            planned_days = (
                int(formula.default_number_of_payments)
                * int(formula.default_frequency_days)
            )
        else:
            # No formula attached: derive the planned duration from the
            # loan's own payment schedule span so the timeline still works.
            schedule_dates = list(
                loan.payments.order_by('scheduled_date').values_list(
                    'scheduled_date', flat=True
                )
            )
            if len(schedule_dates) >= 2:
                planned_days = max((schedule_dates[-1] - schedule_dates[0]).days, 0)
            else:
                planned_days = 0

        daily_interest = (
            planned_interest / Decimal(planned_days)
            if planned_days > 0 else Decimal('0.00')
        )

        start_date = loan.funded_at.date() if loan.funded_at else None
        today = as_of_date or timezone.localdate()

        if start_date is None:
            # Not funded yet: only the planned timeline is meaningful.
            charged_days = planned_days
            as_of = today
            projection_start = today
        else:
            if loan.status == 'paid_off':
                last_payment = loan.payments.filter(
                    status='completed'
                ).order_by('-processed_at', '-scheduled_date').first()
                end_date = (
                    last_payment.processed_at.date()
                    if last_payment and last_payment.processed_at
                    else loan.updated_at.date()
                )
            else:
                end_date = today
            charged_days = max((end_date - start_date).days, 0)
            as_of = end_date
            projection_start = start_date

        actual_interest = money(daily_interest * Decimal(charged_days))
        interest_adjustment = money(actual_interest - planned_interest)

        rounded_daily = money(daily_interest)
        base_balance = money(principal + brokerage_fee)
        remaining_balance = money(loan.balance or Decimal('0.00'))
        unused_daily_interest = money(
            max(-interest_adjustment, Decimal('0.00'))
        )
        payoff_today = money(max(remaining_balance - unused_daily_interest, Decimal('0.00')))
        timeline = []
        if include_timeline:
            for day in range(1, charged_days + 1):
                timeline.append({
                    'day': day,
                    'type': 'interest' if day <= planned_days else 'late_interest',
                    'amount': str(rounded_daily),
                    'balance': str(money(base_balance + rounded_daily * Decimal(day))),
                    'date': (projection_start + timedelta(days=day)).isoformat(),
                })

        failed_section = LoanService._failed_payment_interest_section(
            loan, planned_interest
        )

        return {
            'capital': str(money(principal)),
            'brokerage_fee': str(brokerage_fee),
            'planned_interest': str(planned_interest),
            'planned_days': planned_days,
            'daily_interest': str(rounded_daily),
            'total_amount': str(money(loan.total_amount or Decimal('0.00'))),
            'funded_at': loan.funded_at.isoformat() if loan.funded_at else None,
            'as_of_date': as_of.isoformat() if as_of else None,
            'elapsed_days': charged_days,
            'is_funded': start_date is not None,
            'status': loan.status,
            'actual_interest': str(actual_interest),
            'interest_adjustment': str(interest_adjustment),
            'unused_daily_interest': str(unused_daily_interest),
            'payoff_today': str(payoff_today),
            'timeline': timeline,
            **failed_section,
        }

    @staticmethod
    def payoff_today_amount(loan: Loan, as_of_date=None):
        """Remaining balance if the client pays today (unearned daily interest removed)."""
        money = LoanService.money
        breakdown = LoanService.get_interest_breakdown(
            loan, as_of_date=as_of_date, include_timeline=False
        )
        return (
            money(Decimal(breakdown['payoff_today'])),
            money(Decimal(breakdown['unused_daily_interest'])),
        )

    @staticmethod
    @transaction.atomic
    def create_initial_application(customer: Customer) -> Loan:
        """
        Create the customer's first pending loan application after signup.
        Prevents duplicate active/pending applications.
        """
        blocking_statuses = list(LoanService.BLOCKING_APPLICATION_STATUSES)

        existing_loan = customer.loans.filter(
            status__in=blocking_statuses
        ).order_by('-created_at').first()

        if existing_loan:
            return existing_loan

        if customer.contract_completed:
            customer.contract_completed = False
            customer.save(update_fields=['contract_completed', 'updated_at'])

        return LoanService._create_priced_application(
            customer,
            status='ibv_pending',
            notes='Initial application loan created automatically after customer signup.',
        )

    @staticmethod
    def _create_priced_application(
        customer: Customer,
        *,
        status: str,
        notes: str,
        previous_loan: Loan = None,
    ) -> Loan:
        principal = customer.requested_loan_amount or Decimal('0.00')
        if not isinstance(principal, Decimal):
            principal = Decimal(str(principal))
        if previous_loan is not None and principal <= 0:
            principal = LoanService.money(previous_loan.principal or Decimal('0.00'))
        lender = LoanService._lender_for_customer(customer)
        formula = LoanService.get_formula_for_amount(principal, lender=lender)

        if formula:
            lending_settings = LoanService.lending_settings(lender)
            if not formula.lender_id:
                formula.pk = None
                formula.lender = lender
                formula.name = f'{lender.name} {principal}'
                formula.is_default = False
                formula.save()
            brokerage_percent = lending_settings['brokerage_percent']
            interest_percent = lending_settings['interest_percent']
            amounts = LoanService.calculate_from_pricing(principal, brokerage_percent)

            first_date = LoanService.get_demo_first_payment_date()
            total_amount = LoanService.calculate_schedule_total(
                principal_balance=amounts['total_amount'],
                annual_rate_percent=interest_percent,
                start_date=first_date,
                num_payments=formula.default_number_of_payments,
                frequency_days=formula.default_frequency_days,
            )

            fee = total_amount - principal
        else:
            first_date = LoanService.get_demo_first_payment_date()
            fee = Decimal('0.00')
            total_amount = principal + fee

        loan = Loan.objects.create(
            customer=customer,
            formula=formula,
            type='nojuice',
            principal=principal,
            fee=fee,
            total_amount=total_amount,
            balance=total_amount,
            pricing_brokerage_percent=brokerage_percent if formula else None,
            pricing_interest_percent=interest_percent if formula else None,
            pricing_number_of_payments=formula.default_number_of_payments if formula else None,
            pricing_frequency_days=formula.default_frequency_days if formula else None,
            status=status,
            is_active=True,
            previous_loan=previous_loan,
            notes=notes,
        )

        if formula:
            LoanService.generate_payment_schedule(
                loan=loan,
                num_payments=formula.default_number_of_payments,
                payment_amount=LoanService.money(
                    total_amount / Decimal(formula.default_number_of_payments)
                ),
                start_date=first_date,
                frequency_days=formula.default_frequency_days,
            )

        return loan
    
    BLOCKING_APPLICATION_STATUSES = (
        'ibv_pending',
        'pending',
        'pending_signature',
        'pending_id',
        'pending_funding',
        'active',
    )

    @staticmethod
    def can_start_new_application(customer: Customer) -> bool:
        """Terminal declined/expired applicants can open a fresh application."""
        loans = customer.loans.all()
        if loans.filter(status__in=LoanService.BLOCKING_APPLICATION_STATUSES).exists():
            return False
        return loans.filter(status__in=['human_declined', 'expired']).exists()

    @staticmethod
    @transaction.atomic
    def start_new_application(customer: Customer) -> Loan:
        """
        Open a fresh application for a declined or expired customer.

        Previous loans are kept. Customer onboarding is reset so IBV and
        contract run again on the new loan.
        """
        if customer.loans.filter(
            status__in=LoanService.BLOCKING_APPLICATION_STATUSES
        ).exists():
            raise ValueError(
                'A new application cannot be started while another '
                'application or loan is in progress.'
            )
        if not customer.loans.filter(status__in=['human_declined', 'expired']).exists():
            raise ValueError('Only declined or expired applicants can start a new application.')

        from banking.models import BankConnection
        from activity.services import log_staff_action

        BankConnection.objects.filter(customer=customer, is_active=True).update(
            is_active=False
        )

        customer.banking_verified = False
        customer.contract_completed = False
        customer.onboarding_stage = 'banking_verification'
        customer.save(
            update_fields=[
                'banking_verified',
                'contract_completed',
                'onboarding_stage',
                'updated_at',
            ]
        )

        loan = LoanService.create_initial_application(customer)

        log_staff_action(
            customer=customer,
            loan=loan,
            user=getattr(customer, 'portal_user', None),
            type_value='system',
            title='New Application Started',
            description=(
                'Customer started a new application after a previous decline. '
                'Previous loans were kept. Banking and contract must be completed again.'
            ),
            metadata={'action': 'start_new_application'},
        )
        return loan

    @staticmethod
    def can_start_early_renewal(customer: Customer) -> bool:
        from loans.renewal import eligible_early_renewal_loan

        return eligible_early_renewal_loan(customer) is not None

    @staticmethod
    def early_renewal_offer_for_customer(customer: Customer):
        from loans.renewal import early_renewal_offer, eligible_early_renewal_loan

        loan = eligible_early_renewal_loan(customer)
        if loan is None:
            return None
        return early_renewal_offer(loan)

    @staticmethod
    def disbursement_amount(loan: Loan) -> Decimal:
        from loans.renewal import disbursement_amount

        return disbursement_amount(loan)

    @staticmethod
    @transaction.atomic
    def start_early_renewal(customer: Customer, *, user=None, requested_amount=None) -> Loan:
        """Open a new application that will pay off the current active loan at funding."""
        from activity.services import actor_label, log_staff_action
        from loans.renewal import (
            early_renewal_ineligible_reason,
            eligible_early_renewal_loan,
            IN_PROGRESS_APPLICATION_STATUSES,
        )

        old_loan = eligible_early_renewal_loan(customer)
        if old_loan is None:
            in_progress = customer.loans.filter(
                status__in=IN_PROGRESS_APPLICATION_STATUSES
            ).order_by('-created_at').first()
            if in_progress:
                raise ValueError(
                    'An application is already in progress. Finish or cancel it first.'
                )
            active = (
                customer.loans.filter(status='active').order_by('-created_at').first()
            )
            if active is None:
                raise ValueError('No active loan is available for early renewal.')
            raise ValueError(
                early_renewal_ineligible_reason(active)
                or 'This loan is not eligible for early renewal.'
            )

        if requested_amount is not None:
            customer.requested_loan_amount = LoanService.money(requested_amount)
            customer.save(update_fields=['requested_loan_amount', 'updated_at'])

        customer.contract_completed = False
        customer.onboarding_stage = (
            'contract' if customer.banking_verified else 'banking_verification'
        )
        customer.save(
            update_fields=['contract_completed', 'onboarding_stage', 'updated_at']
        )

        principal = customer.requested_loan_amount or Decimal('0.00')
        if not isinstance(principal, Decimal):
            principal = Decimal(str(principal))
        if principal <= 0:
            principal = LoanService.money(old_loan.principal or Decimal('0.00'))
        old_balance = LoanService.money(old_loan.balance or Decimal('0.00'))
        if principal <= old_balance:
            raise ValueError(
                'New loan amount must be greater than the old loan balance.'
            )

        status = 'pending_signature' if customer.banking_verified else 'ibv_pending'
        loan = LoanService._create_priced_application(
            customer,
            status=status,
            previous_loan=old_loan,
            notes=f'Early renewal of loan {old_loan.id}.',
        )

        actor = actor_label(user) if user else 'Customer'
        log_staff_action(
            customer=customer,
            loan=loan,
            user=user if getattr(user, 'is_authenticated', False) else getattr(
                customer, 'portal_user', None
            ),
            type_value='loan_renewed',
            title='Early Renewal Started',
            description=(
                f'{actor} started an early renewal. New loan ${loan.principal} will '
                f'pay off remaining ${LoanService.money(old_loan.balance)} on the '
                'current loan at funding. The client receives the difference.'
            ),
            metadata={
                'action': 'start_early_renewal',
                'previous_loan_id': str(old_loan.id),
                'old_balance': str(LoanService.money(old_loan.balance)),
                'new_principal': str(loan.principal),
            },
        )
        return loan

    @staticmethod
    def finalize_early_renewal_funding(loan: Loan, *, user=None) -> Decimal:
        if not getattr(loan, 'previous_loan_id', None):
            return Decimal('0.00')
        return LoanService.complete_early_renewal_payoff(loan, user=user)

    @staticmethod
    def assert_renewal_ready_to_fund(loan: Loan) -> None:
        previous = getattr(loan, 'previous_loan', None)
        if previous is None:
            return
        if previous.payments.filter(status='pending').exists():
            raise ValueError(
                'Cannot fund this renewal while a collection is processing on the previous loan.'
            )
        LoanService.disbursement_amount(loan)

    @staticmethod
    @transaction.atomic
    def complete_early_renewal_payoff(loan: Loan, *, user=None) -> Decimal:
        """Apply the new loan's withheld amount to close the previous loan."""
        from activity.services import log_staff_action

        previous = getattr(loan, 'previous_loan', None)
        if previous is None:
            return Decimal('0.00')

        previous = Loan.objects.select_for_update().get(pk=previous.pk)
        note = f'Early renewal payoff from loan {loan.id}'
        existing = previous.payments.filter(type='manual', notes=note).first()
        if existing:
            stored = LoanService.money(loan.renewal_payoff_amount or existing.amount)
            return stored

        payoff = LoanService.money(previous.balance or Decimal('0.00'))
        if payoff <= 0:
            if loan.renewal_payoff_amount is None:
                loan.renewal_payoff_amount = Decimal('0.00')
                loan.save(update_fields=['renewal_payoff_amount', 'updated_at'])
            return Decimal('0.00')

        Payment.objects.create(
            loan=previous,
            amount=payoff,
            type='manual',
            status='completed',
            scheduled_date=timezone.localdate(),
            original_date=timezone.localdate(),
            processed_at=timezone.now(),
            notes=note,
            created_by=user if getattr(user, 'is_authenticated', False) else None,
        )
        previous.apply_payment(payoff, user=user)
        LoanService._align_scheduled_payments_to_balance(previous)
        loan.renewal_payoff_amount = payoff
        loan.save(update_fields=['renewal_payoff_amount', 'updated_at'])
        log_staff_action(
            customer=loan.customer,
            loan=loan,
            user=user if getattr(user, 'is_authenticated', False) else None,
            type_value='loan_renewed',
            title='Previous Loan Paid Off',
            description=(
                f'${payoff} from this renewal paid off loan {previous.id}. '
                'The previous loan is closed.'
            ),
            metadata={
                'action': 'early_renewal_payoff',
                'previous_loan_id': str(previous.id),
                'payoff_amount': str(payoff),
            },
        )
        return payoff

    @staticmethod
    @transaction.atomic
    def approve_loan(loan: Loan, approved_by=None, notes: str = None, source='human') -> Loan:
        if source != 'human':
            raise ValueError('AI decisions must be recorded with set_ai_decision.')
        if loan.status not in ['pending', 'pending_signature', 'pending_id']:
            raise ValueError(f"Cannot approve loan in status: {loan.status}")

        from activity.services import actor_label, log_staff_action

        previous_display = loan.get_status_display()
        previous_status = loan.status
        loan.approve(user=approved_by, source=source)

        if notes:
            loan.notes = ((loan.notes or '') + f"\n{notes}").strip()
            loan.save(update_fields=['notes', 'updated_at'])

        actor = actor_label(approved_by)
        description = (
            f'Approved by {actor}. '
            f'Status changed from {previous_display} to {loan.get_status_display()}.'
        )
        if notes:
            description = f'{description} Notes: {notes.strip()}'
        log_staff_action(
            customer=loan.customer,
            loan=loan,
            user=approved_by,
            type_value='system',
            title='Loan Approved',
            description=description,
            metadata={
                'previous_status': previous_status,
                'new_status': loan.status,
                'action': 'approve',
            },
        )

        # Arrive card funding is confirmed by staff via Fund Customer → Card Issuance
        # (not auto-funded here). EFT/EMT remains for non-Arrive loans.

        from accounts.arrive_integration import queue_decision_webhook
        queue_decision_webhook(loan, 'approved')

        return loan
    
    @staticmethod
    @transaction.atomic
    def decline_loan(
        loan: Loan,
        reason: str,
        declined_by=None,
        source='human',
        reason_label: str | None = None,
        comment: str = '',
    ) -> Loan:
        if source != 'human':
            raise ValueError('AI decisions must be recorded with set_ai_decision.')
        if loan.status not in ['ibv_pending', 'pending', 'pending_signature', 'pending_id', 'pending_funding']:
            raise ValueError(f"Cannot decline loan in status: {loan.status}")

        from activity.services import actor_label, log_staff_action

        previous_display = loan.get_status_display()
        previous_status = loan.status
        loan.decline(reason=reason, user=declined_by, source=source)

        label = (reason_label or reason.split('\n', 1)[0]).strip()
        actor = actor_label(declined_by)
        description = (
            f'Declined by {actor}. '
            f'Status changed from {previous_display} to {loan.get_status_display()}. '
            f'Reason: {label}.'
        )
        if comment:
            description = f'{description} Comment: {comment.strip()}'
        log_staff_action(
            customer=loan.customer,
            loan=loan,
            user=declined_by,
            type_value='comment',
            title='Loan Declined',
            description=description,
            metadata={
                'decline_reason': label,
                'comment': (comment or '').strip(),
                'previous_status': previous_status,
                'new_status': loan.status,
                'action': 'decline',
            },
        )

        from accounts.arrive_integration import queue_decision_webhook
        queue_decision_webhook(loan, 'declined')

        decline_template_names = ['Deny Template', 'DENIED']
        from communications.models import CommunicationTemplate
        from communications.tasks import send_template_message

        template = CommunicationTemplate.objects.filter(
            name__in=decline_template_names,
            type='email',
            is_active=True,
        ).order_by('name').first()
        if template and not loan.communications.filter(
            direction='outbound',
            type='email',
            template_name__in=decline_template_names,
        ).exists():
            customer_id = str(loan.customer_id)
            loan_id = str(loan.id)
            template_id = str(template.id)
            tenant_database_alias = get_current_tenant_database()
            transaction.on_commit(
                lambda: send_template_message.delay(
                    customer_id,
                    template_id,
                    loan_id,
                    tenant_database_alias=tenant_database_alias,
                )
            )

        return loan

    @staticmethod
    def _customer_is_arrive(customer: Customer) -> bool:
        return bool(
            getattr(customer, 'source', None) == Customer.SOURCE_ARRIVE
            or getattr(customer, 'arrive_application_id', None)
        )

    @staticmethod
    @transaction.atomic
    def expire_unsigned_contract(loan: Loan, expired_by=None, comment: str = '') -> Loan:
        """Cancel an approved unsigned contract as expired (not a human decline).

        Used by staff Cancel and by the 3-day signature reminder job. Landing and
        Arrive both use status ``expired`` so Deny is not required.
        """
        loan = Loan.objects.select_for_update().select_related('customer').get(pk=loan.pk)
        if loan.status not in ('pending_signature', 'pending_funding'):
            raise ValueError('Only unsigned approved contracts can be cancelled as expired.')
        if (
            loan.status == 'pending_signature'
            and not loan.approved_at
            and not LoanService._customer_is_arrive(loan.customer)
        ):
            raise ValueError('Only approved unsigned contracts can be cancelled as expired.')
        if loan.contract_signed:
            raise ValueError('This contract is already signed.')
        if loan.funded_payments.filter(status__in=['processing', 'completed']).exists():
            raise ValueError('Cannot expire a loan after funding has started.')

        from django.conf import settings
        from activity.services import actor_label, log_staff_action
        from accounts.arrive_integration import queue_decision_webhook
        from communications.models import CommunicationTemplate
        from communications.tasks import send_template_message

        previous_status = loan.status
        previous_display = loan.get_status_display()
        loan.status = 'expired'
        loan.is_active = False
        loan.decline_reason = 'expired'
        loan._suppress_status_activity = True
        loan.save(update_fields=['status', 'is_active', 'decline_reason', 'updated_at'])
        loan.log_state_event(
            event_type='expired',
            previous_status=previous_status,
            new_status=loan.status,
            user=expired_by,
            notes='Unsigned contract cancelled as expired.',
        )

        actor = actor_label(expired_by)
        description = (
            f'Unsigned contract cancelled as expired by {actor}. '
            f'Status changed from {previous_display} to {loan.get_status_display()}.'
        )
        if comment:
            description = f'{description} Comment: {comment.strip()}'
        log_staff_action(
            customer=loan.customer,
            loan=loan,
            user=expired_by,
            type_value='system',
            title='Loan Expired',
            description=description,
            metadata={
                'decline_reason': 'expired',
                'comment': (comment or '').strip(),
                'previous_status': previous_status,
                'new_status': loan.status,
                'action': 'expire_unsigned_contract',
            },
        )
        queue_decision_webhook(loan, 'declined')

        template = CommunicationTemplate.objects.filter(
            name='Application Expired Template',
            type='email',
            is_active=True,
        ).first()
        if template and not loan.communications.filter(
            direction='outbound',
            type='email',
            template_name='Application Expired Template',
        ).exists():
            frontend_url = getattr(settings, 'FRONTEND_URL', 'http://localhost:3000').rstrip('/')
            customer_id = str(loan.customer_id)
            loan_id = str(loan.id)
            template_id = str(template.id)
            extra_context = {'portal_url': f'{frontend_url}/customer/login'}
            tenant_database_alias = get_current_tenant_database()
            transaction.on_commit(
                lambda: send_template_message.delay(
                    customer_id,
                    template_id,
                    loan_id,
                    tenant_database_alias=tenant_database_alias,
                    extra_context=extra_context,
                )
            )

        return loan

    @staticmethod
    @transaction.atomic
    def revert_decline_to_approve(loan: Loan, approved_by=None, notes: str = None) -> Loan:
        """Undo a human decline and move the loan back to approved (pending funding)."""
        if loan.status != 'human_declined':
            raise ValueError(f"Cannot revert decline for loan in status: {loan.status}")

        from activity.services import actor_label, log_staff_action

        previous_status = loan.status
        previous_display = loan.get_status_display()
        loan.status = loan.status_after_approval()
        loan.is_active = True
        loan.approved_at = timezone.now()
        loan.approved_by = approved_by
        loan.declined_at = None
        loan.decline_reason = ''
        if notes:
            loan.notes = ((loan.notes or '') + f"\n{notes}").strip()
        loan._suppress_status_activity = True
        loan.save()

        loan.log_state_event(
            event_type='human_approved',
            previous_status=previous_status,
            new_status=loan.status,
            user=approved_by,
            notes=notes or 'Reverted decline to approve',
        )

        actor = actor_label(approved_by)
        description = (
            f'Decline reverted and approved by {actor}. '
            f'Status changed from {previous_display} to {loan.get_status_display()}.'
        )
        if notes:
            description = f'{description} Notes: {notes.strip()}'
        log_staff_action(
            customer=loan.customer,
            loan=loan,
            user=approved_by,
            type_value='system',
            title='Decline Reverted',
            description=description,
            metadata={
                'previous_status': previous_status,
                'new_status': loan.status,
                'action': 'revert_decline',
            },
        )

        from accounts.arrive_integration import queue_decision_webhook
        queue_decision_webhook(loan, 'approved')

        return loan

    @staticmethod
    @transaction.atomic
    def update_approved_amount(loan: Loan, principal: Decimal, user=None, notes: str = '') -> Loan:
        # Lock only this row. select_related('previous_loan') is a nullable
        # outer join; PostgreSQL rejects FOR UPDATE on that join (Heroku 500).
        loan = Loan.objects.select_for_update().get(pk=loan.pk)

        if loan.status not in ['ibv_pending', 'pending_signature', 'pending', 'pending_id', 'pending_funding']:
            raise ValueError(f"Cannot update approved amount in status: {loan.status}")
        if loan.funded_payments.filter(status__in=['processing', 'completed']).exists():
            raise ValueError('Cannot update approved amount after funding has started.')

        from activity.services import actor_label, log_staff_action

        old_principal = loan.principal
        principal = LoanService.money(principal)
        if principal <= 0:
            raise ValueError('Approved amount must be greater than zero.')
        if loan.previous_loan_id:
            old_balance = LoanService.money(
                (loan.previous_loan.balance if loan.previous_loan else Decimal('0.00'))
                or Decimal('0.00')
            )
            if principal <= old_balance:
                raise ValueError(
                    'New loan amount must be greater than the old loan balance.'
                )

        loan.principal = principal
        loan.save(update_fields=['principal', 'updated_at'])
        LoanService.rebuild_payment_schedule(loan, reprice=True)
        loan.refresh_from_db()

        actor = actor_label(user)
        detail = (
            f'Approved amount changed from ${old_principal} to ${loan.principal} by {actor}.'
        )
        if notes:
            loan.notes = ((loan.notes or '') + f"\n{notes}").strip()
            loan.save(update_fields=['notes', 'updated_at'])
            detail = f'{detail} Notes: {notes.strip()}'
        loan.log_state_event(
            event_type='amount_updated',
            previous_status=loan.status,
            new_status=loan.status,
            user=user,
            notes=detail,
        )
        log_staff_action(
            customer=loan.customer,
            loan=loan,
            user=user,
            type_value='system',
            title='Approved Amount Changed',
            description=detail,
            metadata={
                'previous_principal': str(old_principal),
                'new_principal': str(loan.principal),
                'action': 'update_approved_amount',
            },
        )

        return loan
    
    @staticmethod
    @transaction.atomic
    def fund_loan(loan: Loan, method: str = 'eft', reference: str = '', user=None) -> Loan:
        if loan.status != 'pending_funding':
            raise ValueError(f"Cannot fund loan in status: {loan.status}")
        if not loan.contract_signed:
            raise ValueError('Contract must be signed before funding.')
        if loan.government_id_required and not loan.has_government_id:
            raise ValueError('Government ID must be uploaded before funding.')

        from activity.services import actor_label, log_staff_action

        previous_display = loan.get_status_display()
        ref = reference or f"{method.upper()}-{timezone.now().strftime('%Y%m%d')}-{str(loan.id)[:8].upper()}"
        LoanService.assert_renewal_ready_to_fund(loan)
        disbursement = LoanService.disbursement_amount(loan)

        loan.fund(method, ref, user=user)

        FundedPayment.objects.create(
            loan=loan,
            amount=disbursement,
            method=method,
            status='completed',
            reference=ref,
            completed_at=timezone.now(),
            notes='Funding created from staff portal.',
        )
        LoanService.finalize_early_renewal_funding(loan, user=user)

        actor = actor_label(user)
        log_staff_action(
            customer=loan.customer,
            loan=loan,
            user=user,
            type_value='loan_funded',
            title='Loan Funded',
            description=(
                f'Funded by {actor} via {method.upper()}. '
                f'Status changed from {previous_display} to {loan.get_status_display()}. '
                f'Reference: {ref}.'
            ),
            metadata={'method': method, 'reference': ref, 'action': 'fund'},
        )

        template_name = 'Fund/Approve Template'
        from communications.models import CommunicationTemplate
        from communications.tasks import send_template_message

        template = CommunicationTemplate.objects.filter(
            name=template_name,
            type='email',
            is_active=True,
        ).first()
        if template and not loan.communications.filter(
            direction='outbound',
            type='email',
            template_name=template_name,
        ).exists():
            customer_id = str(loan.customer_id)
            loan_id = str(loan.id)
            template_id = str(template.id)
            tenant_database_alias = get_current_tenant_database()
            transaction.on_commit(
                lambda: send_template_message.delay(
                    customer_id,
                    template_id,
                    loan_id,
                    tenant_database_alias=tenant_database_alias,
                )
            )

        return loan

    @staticmethod
    @transaction.atomic
    def mark_pending_signature(loan: Loan) -> Loan:
        if loan.status not in ['ibv_pending', 'pending']:
            raise ValueError(f"Cannot request signature in status: {loan.status}")

        contract_id = loan.contract_id or f"demo-contract-{str(loan.id)[:8]}"
        loan.mark_contract_sent(contract_id=contract_id)
        return loan

    @staticmethod
    @transaction.atomic
    def sign_customer_contract(customer: Customer) -> Loan:
        loan = customer.loans.filter(
            status__in=['pending_signature', 'pending', 'ibv_pending', 'pending_id', 'pending_funding']
        ).order_by('-created_at').first()

        if not loan:
            raise ValueError('No application available for signature.')

        if not customer.banking_verified:
            raise ValueError('Banking verification must be completed before signing.')

        if loan.status not in ['pending_signature', 'pending_funding', 'pending_id']:
            LoanService.mark_pending_signature(loan)

        loan.mark_contract_signed()

        customer.contract_completed = True
        customer.onboarding_stage = 'portal_active'
        customer.save(update_fields=['contract_completed', 'onboarding_stage', 'updated_at'])

        return loan

    @staticmethod
    @transaction.atomic
    def complete_pending_id(customer: Customer) -> None:
        """Move pending-ID applications forward once a government ID is on file."""
        from accounts.models import CustomerDocument

        if not CustomerDocument.objects.filter(
            customer=customer,
            document_type=CustomerDocument.TYPE_GOVERNMENT_ID,
        ).exists():
            return

        for loan in customer.loans.filter(status='pending_id'):
            loan.status = 'pending_funding' if loan.approved_at else 'pending'
            loan.save(update_fields=['status', 'updated_at'])

    @staticmethod
    def mock_ai_decision_for_loan(loan: Loan) -> str:
        outcomes = ['approved', 'declined', 'review_required']
        index = sum(ord(char) for char in str(loan.id)) % len(outcomes)
        return outcomes[index]

    @staticmethod
    @transaction.atomic
    def run_mock_ai_analysis(customer: Customer) -> Loan:
        loan = customer.loans.filter(
            status__in=['pending', 'pending_signature', 'pending_id', 'pending_funding']
        ).order_by('-created_at').first()

        if not loan:
            raise ValueError('No application available for AI analysis.')

        if not customer.banking_verified:
            raise ValueError('Banking verification is required before analysis.')

        # Continue-to-dashboard always POSTs this after sign. Approved files are
        # already past mock AI; re-running it 500'd (status missing) or could
        # overwrite a human approval with a random AI outcome.
        if loan.status == 'pending_funding' or loan.approved_at:
            return loan

        decision = LoanService.mock_ai_decision_for_loan(loan)
        previous_status = loan.status

        notes = ''
        if decision == 'declined':
            notes = 'AI declined the application based on current verification results.'
        elif decision == 'review_required':
            notes = 'AI requested human review.'

        loan.set_ai_decision(decision, notes=notes)

        if loan.status == 'pending_signature' and loan.contract_signed_at:
            loan.status = 'pending'
            loan.save(update_fields=['status', 'updated_at'])

        return loan
    
    @staticmethod
    @transaction.atomic
    def record_payment(
        loan: Loan,
        amount: Decimal,
        payment_type: str = 'manual',
        *,
        received_date=None,
        reference: str = '',
        notes: str = '',
                user=None,
    ) -> Payment:
        """Record a received Interac/manual payment and shorten remaining PAD rows."""
        loan = Loan.objects.select_for_update().get(pk=loan.pk)
        if loan.status not in LoanService.STAFF_CREDIT_LOAN_STATUSES:
            raise ValueError(
                'Only collecting or stopped loans can record a received payment.'
            )
        if payment_type not in ('manual', 'etransfer'):
            raise ValueError('Payment type must be manual or Interac e-transfer.')

        amount = LoanService.money(amount)
        if amount <= 0:
            raise ValueError('Amount must be greater than zero.')
        balance = LoanService.money(loan.balance or Decimal('0.00'))
        if amount > balance:
            raise ValueError(
                f'Amount cannot exceed the remaining balance of ${balance}.'
            )

        received_date = LoanService.normalize_received_payment_date(received_date)
        forgive = LoanService._unused_interest_to_forgive(loan, amount)
        payment_notes = notes or ''
        if forgive > 0:
            forgive_line = (
                f'{LoanService.RECORDED_INTEREST_FORGIVEN_NOTE}{forgive}'
            )
            payment_notes = (
                f'{payment_notes}\n{forgive_line}'.strip()
                if payment_notes
                else forgive_line
            )
        payment = Payment.objects.create(
            loan=loan,
            amount=amount,
            type=payment_type,
            status='completed',
            scheduled_date=received_date,
            original_date=received_date,
            processed_at=timezone.now(),
            reference=reference or '',
            notes=payment_notes,
            created_by=user if getattr(user, 'is_authenticated', False) else None,
        )
        if forgive > 0:
            LoanService._apply_interest_forgiveness(loan, forgive)
        loan.apply_payment(amount, user=user)
        LoanService._align_scheduled_payments_to_balance(loan)

        from activity.services import actor_label, log_staff_action

        method_label = LoanService._staff_credit_label(payment_type)
        try:
            customer = Customer.objects.get(pk=loan.customer_id)
        except Customer.DoesNotExist:
            customer = None
        if customer is not None:
            log_staff_action(
                customer=customer,
                loan=loan,
                user=user,
                type_value='payment_completed',
                title='Payment Received',
                description=(
                    f'{method_label} payment of ${amount} recorded on {received_date} '
                    f'by {actor_label(user)}.'
                ),
                metadata={
                    'action': 'record_payment',
                    'payment_id': str(payment.id),
                    'amount': str(amount),
                    'type': payment_type,
                    'received_date': str(received_date),
                    'interest_forgiven': str(forgive),
                },
            )
        return payment

    RECORDED_INTEREST_FORGIVEN_NOTE = 'Unused daily interest forgiven: $'

    @staticmethod
    def recorded_interest_forgiven_amount(payment: Payment) -> Decimal:
        prefix = LoanService.RECORDED_INTEREST_FORGIVEN_NOTE
        for line in (payment.notes or '').splitlines():
            if not line.startswith(prefix):
                continue
            try:
                return LoanService.money(Decimal(line.split('$', 1)[1]))
            except Exception:
                return Decimal('0.00')
        return Decimal('0.00')

    @staticmethod
    def _unused_interest_to_forgive(loan: Loan, amount: Decimal) -> Decimal:
        """Forgive leftover unearned interest when the payment pays the loan off today."""
        money = LoanService.money
        amount = money(amount)
        payoff, _unused = LoanService.payoff_today_amount(loan)
        if amount < payoff:
            return Decimal('0.00')
        forgive = money((loan.balance or Decimal('0.00')) - amount)
        if forgive <= 0:
            return Decimal('0.00')
        return forgive

    @staticmethod
    def _apply_interest_forgiveness(loan: Loan, amount: Decimal) -> None:
        money = LoanService.money
        amount = money(amount)
        if amount <= 0:
            return
        loan.fee = money(max((loan.fee or Decimal('0.00')) - amount, Decimal('0.00')))
        loan.total_amount = money(
            max((loan.total_amount or Decimal('0.00')) - amount, Decimal('0.00'))
        )
        loan.balance = money(
            max((loan.balance or Decimal('0.00')) - amount, Decimal('0.00'))
        )
        loan.save(update_fields=['fee', 'total_amount', 'balance', 'updated_at'])

    @staticmethod
    def _restore_interest_forgiveness(loan: Loan, amount: Decimal) -> None:
        money = LoanService.money
        amount = money(amount)
        if amount <= 0:
            return
        loan.fee = money((loan.fee or Decimal('0.00')) + amount)
        loan.total_amount = money((loan.total_amount or Decimal('0.00')) + amount)
        loan.balance = money((loan.balance or Decimal('0.00')) + amount)
        loan.save(update_fields=['fee', 'total_amount', 'balance', 'updated_at'])

    @staticmethod
    def is_recorded_staff_payment(payment: Payment) -> bool:
        return (
            payment.type in ('manual', 'etransfer', 'rebate')
            and payment.status == 'completed'
        )

    @staticmethod
    def _staff_credit_label(payment_type: str) -> str:
        if payment_type == 'etransfer':
            return 'Interac'
        if payment_type == 'rebate':
            return 'rebate'
        return 'manual'

    REBATE_NOTE_PREFIX = 'Rebate: '
    REBATE_REASONS = {
        'nsf_discount': 'NSF discount',
        'courtesy': 'Courtesy discount',
        'other': 'Other',
    }

    @staticmethod
    @transaction.atomic
    def apply_rebate(
        loan: Loan,
        amount: Decimal,
        *,
        reason: str = 'nsf_discount',
        applied_date=None,
        notes: str = '',
        user=None,
    ) -> Payment:
        """Credit the client balance (e.g. NSF fee discount) and shorten remaining PAD."""
        loan = Loan.objects.select_for_update().get(pk=loan.pk)
        if loan.status not in ('active', 'defaulted'):
            raise ValueError('Only collecting loans can receive a rebate.')
        if reason not in LoanService.REBATE_REASONS:
            raise ValueError('Choose a valid rebate reason.')
        if loan.payments.filter(status='pending').exists():
            raise ValueError(
                'Cannot apply a rebate while a collection is processing.'
            )

        amount = LoanService.money(amount)
        if amount <= 0:
            raise ValueError('Amount must be greater than zero.')
        balance = LoanService.money(loan.balance or Decimal('0.00'))
        if amount > balance:
            raise ValueError(
                f'Amount cannot exceed the remaining balance of ${balance}.'
            )

        applied_date = applied_date or timezone.localdate()
        reason_label = LoanService.REBATE_REASONS[reason]
        payment_notes = f'{LoanService.REBATE_NOTE_PREFIX}{reason_label}'
        if notes:
            payment_notes = f'{payment_notes}\n{notes}'
        payment = Payment.objects.create(
            loan=loan,
            amount=amount,
            type='rebate',
            status='completed',
            scheduled_date=applied_date,
            original_date=applied_date,
            processed_at=timezone.now(),
            notes=payment_notes,
            created_by=user if getattr(user, 'is_authenticated', False) else None,
        )
        loan.apply_payment(amount, user=user)
        LoanService._align_scheduled_payments_to_balance(loan)

        from activity.services import actor_label, log_staff_action

        try:
            customer = Customer.objects.get(pk=loan.customer_id)
        except Customer.DoesNotExist:
            customer = None
        if customer is not None:
            log_staff_action(
                customer=customer,
                loan=loan,
                user=user,
                type_value='system',
                title='Rebate Applied',
                description=(
                    f'Rebate of ${amount} ({reason_label}) applied on {applied_date} '
                    f'by {actor_label(user)}.'
                ),
                metadata={
                    'action': 'apply_rebate',
                    'payment_id': str(payment.id),
                    'amount': str(amount),
                    'reason': reason,
                    'applied_date': str(applied_date),
                },
            )
        return payment

    @staticmethod
    def _collecting_status_after_revert(loan: Loan) -> str:
        event = (
            loan.state_events.filter(event_type='paid_off')
            .order_by('-created_at')
            .first()
        )
        if event and event.previous_status in LoanService.STAFF_CREDIT_LOAN_STATUSES:
            return event.previous_status
        if loan.payments.filter(status__in=('nsf', 'failed')).exists():
            return 'defaulted'
        return 'active'

    @staticmethod
    def _assert_recorded_payment_mutable(payment: Payment, loan: Loan) -> None:
        if not LoanService.is_recorded_staff_payment(payment):
            raise ValueError(
                'Only recorded Interac, manual, or rebate rows can be reverted or updated.'
            )
        if loan.status not in LoanService.STAFF_CREDIT_LOAN_STATUSES + ('paid_off',):
            raise ValueError(
                'This recorded payment can no longer be reverted or updated.'
            )
        if loan.payments.filter(status='pending').exists():
            raise ValueError(
                'Cannot change a recorded payment while a collection is processing.'
            )

    @staticmethod
    def _unapply_recorded_payment(loan: Loan, payment: Payment, *, user=None) -> None:
        money = LoanService.money
        amount = money(payment.amount or Decimal('0.00'))
        forgiven = LoanService.recorded_interest_forgiven_amount(payment)
        if forgiven > 0:
            LoanService._restore_interest_forgiveness(loan, forgiven)
        loan.balance = money((loan.balance or Decimal('0.00')) + amount)
        if loan.status == 'paid_off':
            restore = LoanService._collecting_status_after_revert(loan)
            loan.status = restore
            loan.is_active = restore == 'active'
        loan.save(update_fields=['balance', 'status', 'is_active', 'updated_at'])

    @staticmethod
    def _strip_forgiven_interest_note(notes: str) -> str:
        prefix = LoanService.RECORDED_INTEREST_FORGIVEN_NOTE
        lines = [
            line
            for line in (notes or '').splitlines()
            if not line.startswith(prefix)
        ]
        return '\n'.join(lines).strip()

    @staticmethod
    @transaction.atomic
    def revert_recorded_payment(payment: Payment, *, user=None) -> Payment:
        """Cancel a staff-recorded Interac/manual payment and restore the schedule."""
        payment = Payment.objects.select_for_update().select_related('loan').get(
            pk=payment.pk
        )
        loan = Loan.objects.select_for_update().get(pk=payment.loan_id)
        LoanService._assert_recorded_payment_mutable(payment, loan)

        amount = LoanService.money(payment.amount or Decimal('0.00'))
        received_date = payment.scheduled_date
        payment_type = payment.type
        LoanService._unapply_recorded_payment(loan, payment, user=user)
        payment.status = 'cancelled'
        payment.processed_at = None
        payment.save(update_fields=['status', 'processed_at'])
        LoanService._align_scheduled_payments_to_balance(loan)

        from activity.services import actor_label, log_staff_action

        method_label = LoanService._staff_credit_label(payment_type)
        try:
            customer = Customer.objects.get(pk=loan.customer_id)
        except Customer.DoesNotExist:
            customer = None
        if customer is not None:
            log_staff_action(
                customer=customer,
                loan=loan,
                user=user,
                type_value='system',
                title='Recorded Payment Reverted',
                description=(
                    f'{method_label} payment of ${amount} on {received_date} '
                    f'reverted by {actor_label(user)}.'
                ),
                metadata={
                    'action': 'revert_recorded_payment',
                    'payment_id': str(payment.id),
                    'amount': str(amount),
                    'type': payment_type,
                },
            )
        return payment

    @staticmethod
    @transaction.atomic
    def update_recorded_payment(
        payment: Payment,
        *,
        amount: Decimal = None,
        received_date=None,
        user=None,
    ) -> Payment:
        """Correct amount/date on a staff-recorded Interac/manual payment."""
        payment = Payment.objects.select_for_update().select_related('loan').get(
            pk=payment.pk
        )
        loan = Loan.objects.select_for_update().get(pk=payment.loan_id)
        LoanService._assert_recorded_payment_mutable(payment, loan)
        if amount is None and received_date is None:
            raise ValueError('Provide amount and/or received date to update.')

        previous_amount = LoanService.money(payment.amount or Decimal('0.00'))
        previous_date = payment.scheduled_date
        LoanService._unapply_recorded_payment(loan, payment, user=user)

        next_amount = previous_amount if amount is None else LoanService.money(amount)
        if next_amount <= 0:
            raise ValueError('Amount must be greater than zero.')
        balance = LoanService.money(loan.balance or Decimal('0.00'))
        if next_amount > balance:
            raise ValueError(
                f'Amount cannot exceed the remaining balance of ${balance}.'
            )
        next_date = payment.scheduled_date
        if received_date is not None and received_date != payment.scheduled_date:
            next_date = LoanService.normalize_received_payment_date(received_date)

        forgive = (
            Decimal('0.00')
            if payment.type == 'rebate'
            else LoanService._unused_interest_to_forgive(loan, next_amount)
        )
        notes = LoanService._strip_forgiven_interest_note(payment.notes or '')
        if forgive > 0:
            forgive_line = (
                f'{LoanService.RECORDED_INTEREST_FORGIVEN_NOTE}{forgive}'
            )
            notes = f'{notes}\n{forgive_line}'.strip() if notes else forgive_line

        payment.amount = next_amount
        payment.scheduled_date = next_date
        payment.original_date = next_date
        payment.status = 'completed'
        payment.processed_at = timezone.now()
        payment.notes = notes
        payment._suppress_payment_activity = True
        payment.save(
            update_fields=[
                'amount',
                'scheduled_date',
                'original_date',
                'status',
                'processed_at',
                'notes',
            ]
        )
        if forgive > 0:
            LoanService._apply_interest_forgiveness(loan, forgive)
        loan.apply_payment(next_amount, user=user)
        LoanService._align_scheduled_payments_to_balance(loan)

        from activity.services import actor_label, log_staff_action

        try:
            customer = Customer.objects.get(pk=loan.customer_id)
        except Customer.DoesNotExist:
            customer = None
        if customer is not None:
            log_staff_action(
                customer=customer,
                loan=loan,
                user=user,
                type_value='payment_completed',
                title='Recorded Payment Updated',
                description=(
                    f'Recorded payment updated by {actor_label(user)}: '
                    f'${previous_amount} on {previous_date} → '
                    f'${next_amount} on {next_date}.'
                ),
                metadata={
                    'action': 'update_recorded_payment',
                    'payment_id': str(payment.id),
                    'previous_amount': str(previous_amount),
                    'new_amount': str(next_amount),
                    'previous_date': str(previous_date),
                    'new_date': str(next_date),
                    'interest_forgiven': str(forgive),
                },
            )
        return payment

    @staticmethod
    def _trim_scheduled_payments_to_balance(loan: Loan, *, statuses=('scheduled',)) -> None:
        """Drop or shrink remaining installment rows so they match remaining balance."""
        money = LoanService.money
        target = money(loan.balance or Decimal('0.00'))
        scheduled = list(
            loan.payments.filter(status__in=statuses).order_by(
                '-scheduled_date', '-created_at', '-id'
            )
        )
        current = money(
            sum((money(row.amount or Decimal('0.00')) for row in scheduled), Decimal('0.00'))
        )
        extra = money(current - target)
        if extra <= 0:
            return

        for row in scheduled:
            if extra <= 0:
                break
            amount = money(row.amount or Decimal('0.00'))
            if amount <= extra:
                extra = money(extra - amount)
                row.delete()
                continue
            row.amount = money(amount - extra)
            row.save(update_fields=['amount'])
            extra = Decimal('0.00')

    @staticmethod
    def _expand_scheduled_payments_by_amount(loan: Loan, amount: Decimal, *, status='scheduled') -> None:
        """Add amount back onto the last matching installment (or create one)."""
        money = LoanService.money
        amount = money(amount)
        if amount <= 0:
            return
        last = (
            loan.payments.filter(status=status)
            .order_by('-scheduled_date', '-created_at', '-id')
            .first()
        )
        if last:
            last.amount = money((last.amount or Decimal('0.00')) + amount)
            last.save(update_fields=['amount'])
            return
        frequency_days = LoanService._schedule_frequency_days(loan)
        last_any = (
            loan.payments.exclude(status='cancelled')
            .order_by('-scheduled_date', '-created_at', '-id')
            .first()
        )
        start = timezone.localdate()
        if last_any and last_any.scheduled_date:
            start = last_any.scheduled_date + timedelta(days=frequency_days)
            if start < timezone.localdate():
                start = timezone.localdate() + timedelta(days=frequency_days)
        date_fields = business_calendar.payment_date_fields(start)
        Payment.objects.create(
            loan=loan,
            amount=amount,
            type='scheduled',
            status=status,
            **date_fields,
        )

    @staticmethod
    def _align_scheduled_payments_to_balance(loan: Loan) -> None:
        money = LoanService.money
        target = money(loan.balance or Decimal('0.00'))
        if loan.status == 'stopped':
            # Closed/inactive account: keep remaining rows unscheduled. Never
            # create live PAD; Reactivate Loan is what restarts collections.
            LoanService._trim_scheduled_payments_to_balance(
                loan,
                statuses=('scheduled', 'unscheduled'),
            )
            current = money(
                sum(
                    (
                        money(row.amount or Decimal('0.00'))
                        for row in loan.payments.filter(
                            status__in=('scheduled', 'unscheduled')
                        )
                    ),
                    Decimal('0.00'),
                )
            )
            shortfall = money(target - current)
            if shortfall > 0:
                LoanService._expand_scheduled_payments_by_amount(
                    loan,
                    shortfall,
                    status='unscheduled',
                )
            loan.unschedule_remaining_payments()
            return
        if target == 0:
            # Payoff (including Interac on a previously stopped loan): drop
            # leftover installment rows without creating scheduled PAD.
            LoanService._trim_scheduled_payments_to_balance(
                loan,
                statuses=('scheduled', 'unscheduled'),
            )
            return
        current = money(
            sum(
                (
                    money(row.amount or Decimal('0.00'))
                    for row in loan.payments.filter(status='scheduled')
                ),
                Decimal('0.00'),
            )
        )
        extra = money(current - target)
        if extra > 0:
            LoanService._trim_scheduled_payments_to_balance(loan)
        elif extra < 0:
            LoanService._expand_scheduled_payments_by_amount(loan, money(-extra))

    @staticmethod
    @transaction.atomic
    def rebuild_payment_schedule(loan: Loan, *, reprice: bool = True) -> list:
        """
        Replace unprocessed scheduled payments so the calendar matches
        the loan's current principal.

        When reprice=True (default), apply LoanFormula the same way as
        create_initial_application:
          principal + brokerage%  →  subtotal
          + annual_rate/365 interest over the repayment plan  →  total_amount
        Then split total_amount across the formula payment count.
        """
        Payment.objects.filter(loan=loan, status='scheduled').delete()

        principal = LoanService.money(loan.principal or Decimal('0.00'))
        if principal <= 0:
            return []

        formula = LoanService.get_formula_for_amount(principal) or loan.formula
        first_date = LoanService.get_demo_first_payment_date()

        if reprice and formula:
            amounts = LoanService.calculate_from_formula(formula, principal)
            total_amount = LoanService.calculate_schedule_total(
                principal_balance=amounts['total_amount'],
                annual_rate_percent=formula.annual_interest_rate,
                start_date=first_date,
                num_payments=formula.default_number_of_payments,
                frequency_days=formula.default_frequency_days,
            )
            fee = LoanService.money(total_amount - principal)
            loan.formula = formula
            loan.fee = fee
            loan.total_amount = total_amount
            loan.balance = total_amount
            loan.save(
                update_fields=[
                    'formula',
                    'fee',
                    'total_amount',
                    'balance',
                    'updated_at',
                ]
            )
            num_payments = max(1, int(formula.default_number_of_payments or 1))
            frequency_days = int(formula.default_frequency_days or 14)
        elif formula:
            total_amount = LoanService.money(
                loan.total_amount or loan.principal or Decimal('0.00')
            )
            num_payments = max(1, int(formula.default_number_of_payments or 1))
            frequency_days = int(formula.default_frequency_days or 14)
        else:
            total_amount = LoanService.money(
                principal if reprice else (loan.total_amount or loan.principal or Decimal('0.00'))
            )
            if reprice:
                loan.fee = Decimal('0.00')
                loan.total_amount = total_amount
                loan.balance = total_amount
                loan.save(update_fields=['fee', 'total_amount', 'balance', 'updated_at'])
            num_payments = 1
            frequency_days = 14

        if total_amount <= 0:
            return []

        payment_amount = LoanService.money(total_amount / Decimal(num_payments))
        return LoanService.generate_payment_schedule(
            loan=loan,
            num_payments=num_payments,
            payment_amount=payment_amount,
            start_date=first_date,
            frequency_days=frequency_days,
        )

    @staticmethod
    @transaction.atomic
    def adjust_payment_schedule(
        loan: Loan,
        *,
        calculation_mode: str = 'payment_amount',
        payment_amount: Decimal = None,
        number_of_payments: int = None,
        frequency: str,
        start_date,
        user=None,
        notes: str = '',
        month_days=None,
        preserve_totals: bool = False,
    ) -> list:
        """
        Replace remaining PAD rows for a new installment amount or count.

        Default: reprice from principal + formula (Adjust Schedule).
        preserve_totals=True (reactivate): keep fee / total / balance, including
        NSF extras already on the loan, and do not delete NSF/failed history.
        """
        if loan.status not in [
            'pending_signature',
            'pending_id',
            'pending',
            'pending_funding',
            'active',
            'defaulted',
        ]:
            raise ValueError(f"Cannot adjust schedule in status: {loan.status}")

        calculation_mode = calculation_mode or 'payment_amount'
        if calculation_mode not in ['payment_amount', 'number_of_payments']:
            raise ValueError('Invalid schedule calculation mode.')

        frequency_days = LoanService._frequency_days(frequency)
        month_days = LoanService._normalized_month_days(
            frequency,
            month_days,
        )

        principal = LoanService.money(loan.principal or Decimal('0.00'))
        if principal <= 0:
            raise ValueError('Loan principal must be greater than zero.')

        max_payments = 260
        num_payments = None
        total_amount = None
        balance_due = None
        formula = loan.formula

        if preserve_totals:
            balance_due = LoanService.money(loan.balance or Decimal('0.00'))
            total_amount = LoanService.money(loan.total_amount or Decimal('0.00'))
            if calculation_mode == 'number_of_payments':
                if number_of_payments is None:
                    raise ValueError('Number of payments is required.')
                num_payments = int(number_of_payments)
                if num_payments < 1 or num_payments > max_payments:
                    raise ValueError(
                        f'Number of payments must be between 1 and {max_payments}.'
                    )
                payment_amount = LoanService.money(balance_due / Decimal(num_payments))
            else:
                if payment_amount is None:
                    raise ValueError('Payment amount is required.')
                payment_amount = LoanService.money(payment_amount)
                if payment_amount <= 0:
                    raise ValueError('Payment amount must be greater than zero.')
                for candidate_count in range(1, max_payments + 1):
                    if payment_amount * Decimal(candidate_count) >= balance_due:
                        num_payments = candidate_count
                        break
                if num_payments is None:
                    minimum_payment = LoanService.money(
                        balance_due / Decimal(max_payments)
                    )
                    raise ValueError(
                        f'Payment amount is too low for this schedule. '
                        f'Use at least ${minimum_payment}.'
                    )
        else:
            formula = LoanService.get_formula_for_amount(principal) or loan.formula
            if formula:
                amounts = LoanService.calculate_from_formula(formula, principal)
                priced_principal = amounts['total_amount']
                annual_rate = formula.annual_interest_rate
            else:
                priced_principal = principal
                annual_rate = Decimal('0.00')

            paid_total = loan.payments.filter(status='completed').aggregate(
                total=models.Sum('amount')
            )['total'] or Decimal('0.00')

            if calculation_mode == 'number_of_payments':
                if number_of_payments is None:
                    raise ValueError('Number of payments is required.')
                num_payments = int(number_of_payments)
                if num_payments < 1 or num_payments > max_payments:
                    raise ValueError(
                        f'Number of payments must be between 1 and {max_payments}.'
                    )

                total_amount = LoanService.calculate_schedule_total(
                    principal_balance=priced_principal,
                    annual_rate_percent=annual_rate,
                    start_date=start_date,
                    num_payments=num_payments,
                    frequency_days=frequency_days,
                )
                balance_due = max(
                    LoanService.money(total_amount - paid_total),
                    Decimal('0.00'),
                )
                payment_amount = LoanService.money(balance_due / Decimal(num_payments))
            else:
                if payment_amount is None:
                    raise ValueError('Payment amount is required.')
                payment_amount = LoanService.money(payment_amount)
                if payment_amount <= 0:
                    raise ValueError('Payment amount must be greater than zero.')

                for candidate_count in range(1, max_payments + 1):
                    candidate_total = LoanService.calculate_schedule_total(
                        principal_balance=priced_principal,
                        annual_rate_percent=annual_rate,
                        start_date=start_date,
                        num_payments=candidate_count,
                        frequency_days=frequency_days,
                    )
                    candidate_balance = max(
                        LoanService.money(candidate_total - paid_total),
                        Decimal('0.00'),
                    )
                    if payment_amount * Decimal(candidate_count) >= candidate_balance:
                        num_payments = candidate_count
                        total_amount = candidate_total
                        balance_due = candidate_balance
                        break

                if num_payments is None or total_amount is None or balance_due is None:
                    minimum_payment = LoanService.money(
                        max(
                            LoanService.calculate_schedule_total(
                                principal_balance=priced_principal,
                                annual_rate_percent=annual_rate,
                                start_date=start_date,
                                num_payments=max_payments,
                                frequency_days=frequency_days,
                            ) - paid_total,
                            Decimal('0.00'),
                        ) / Decimal(max_payments)
                    )
                    raise ValueError(
                        f'Payment amount is too low for this schedule. '
                        f'Use at least ${minimum_payment}.'
                    )

        if balance_due <= 0:
            raise ValueError('This loan has no remaining balance to schedule.')

        # Pending installments are in-flight collections. Rebuilding only deleted
        # "scheduled" rows before, which left Pending + a new schedule (duplicate
        # same-day payments and Balance After clamping to $0 twice).
        if loan.payments.filter(
            collection_attempts__status='processing'
        ).exists() or loan.payments.filter(status='pending').exists():
            raise ValueError(
                'Cannot adjust schedule while a payment collection is pending. '
                'Wait for the collection to finish or fail, then try again.'
            )

        if calculation_mode == 'number_of_payments':
            detail = (
                f'Schedule adjusted to {num_payments} {frequency} payment(s) '
                f'from {start_date}; calculated payment ${payment_amount}.'
            )
        else:
            detail = (
                f'Schedule adjusted to {num_payments} {frequency} payment(s) '
                f'from {start_date}; target payment ${payment_amount}.'
            )
        if preserve_totals:
            detail = f'{detail} Existing fees and balance kept.'

        money = LoanService.money
        locked_extra_sum = Decimal('0.00')
        for payment in loan.payments.filter(status__in=['scheduled', 'unscheduled']):
            if LoanService.is_collection_failure_extra_payment(payment):
                locked_extra_sum += money(payment.amount or Decimal('0.00'))
        locked_extra_sum = money(locked_extra_sum)
        keep_ids = LoanService._permanent_schedule_keep_ids(loan)
        Payment.objects.filter(
            loan=loan,
            status__in=['scheduled', 'unscheduled'],
        ).exclude(id__in=keep_ids).delete()
        for extra in loan.payments.filter(status='unscheduled', id__in=keep_ids):
            extra.status = 'scheduled'
            extra.save(update_fields=['status'])

        loan.schedule_frequency = frequency
        if month_days:
            loan.twice_monthly_day_1 = month_days[0]
            loan.twice_monthly_day_2 = month_days[1]
        else:
            loan.twice_monthly_day_1 = None
            loan.twice_monthly_day_2 = None
        update_fields = [
            'schedule_frequency',
            'twice_monthly_day_1',
            'twice_monthly_day_2',
            'updated_at',
        ]
        if not preserve_totals:
            loan.formula = formula
            loan.fee = money((total_amount - principal) + locked_extra_sum)
            loan.total_amount = money(total_amount + locked_extra_sum)
            loan.balance = money(balance_due + locked_extra_sum)
            update_fields.extend(['formula', 'fee', 'total_amount', 'balance'])
        loan.save(update_fields=update_fields)

        generate_total = money(
            max((loan.balance or Decimal('0.00')) - locked_extra_sum, Decimal('0.00'))
        )
        payments = []
        if generate_total > 0:
            if calculation_mode == 'number_of_payments':
                payment_amount = money(generate_total / Decimal(num_payments))
            else:
                num_payments = None
                for candidate_count in range(1, max_payments + 1):
                    if payment_amount * Decimal(candidate_count) >= generate_total:
                        num_payments = candidate_count
                        break
                if num_payments is None:
                    minimum_payment = money(generate_total / Decimal(max_payments))
                    raise ValueError(
                        f'Payment amount is too low for this schedule. '
                        f'Use at least ${minimum_payment}.'
                    )
            payments = LoanService.generate_payment_schedule(
                loan=loan,
                num_payments=num_payments,
                payment_amount=payment_amount,
                start_date=start_date,
                frequency_days=frequency_days,
                schedule_total=generate_total,
                month_days=month_days,
            )

        if notes:
            detail = f'{detail} {notes}'
            loan.log_state_event(
            event_type='amount_updated',
            previous_status=loan.status,
            new_status=loan.status,
            user=user,
            notes=detail,
        )

        from activity.services import actor_label, log_staff_action

        actor = actor_label(user)
        log_staff_action(
            customer=loan.customer,
            loan=loan,
            user=user,
            type_value='payment_scheduled',
            title='Payment Schedule Adjusted',
            description=f'{detail} By {actor}.',
            metadata={
                'action': 'adjust_schedule',
                'num_payments': num_payments,
                'frequency': frequency,
                'payment_amount': str(payment_amount),
                'start_date': str(start_date),
                'month_days': month_days or [],
            },
        )

        return payments

    @staticmethod
    def _frequency_days(frequency: str) -> int:
        frequency_days_by_key = {
            'weekly': 7,
            'bi-weekly': 14,
            'twice-monthly': 15,
            'monthly': 30,
        }
        days = frequency_days_by_key.get(frequency)
        if not days:
            raise ValueError('Invalid payment frequency.')
        return days

    @staticmethod
    def _normalized_month_days(frequency: str, month_days=None):
        if frequency != 'twice-monthly':
            return None
        days = [int(value) for value in (month_days or [])]
        unique = []
        for day in days:
            if day < 1 or day > 31:
                raise ValueError('Twice-a-month days must be between 1 and 31.')
            if day not in unique:
                unique.append(day)
        if len(unique) != 2:
            raise ValueError(
                'Twice a month requires two different days of the month.'
            )
        return sorted(unique)

    @staticmethod
    def _stored_month_days(loan: Loan):
        day_1 = getattr(loan, 'twice_monthly_day_1', None)
        day_2 = getattr(loan, 'twice_monthly_day_2', None)
        if not day_1 or not day_2:
            return None
        try:
            return LoanService._normalized_month_days(
                'twice-monthly',
                [day_1, day_2],
            )
        except ValueError:
            return None

    @staticmethod
    def _frequency_key_from_days(days: int) -> str:
        """Map a day cadence to the staff Adjust Schedule frequency choice."""
        if days <= 9:
            return 'weekly'
        if days <= 20:
            return 'bi-weekly'
        return 'monthly'

    @staticmethod
    def schedule_frequency_key(loan: Loan) -> str:
        """Selected/active payment cadence for UI."""
        stored = (getattr(loan, 'schedule_frequency', None) or '').strip()
        if stored in ('weekly', 'bi-weekly', 'monthly', 'twice-monthly'):
            return stored
        return LoanService._frequency_key_from_days(
            LoanService._schedule_frequency_days(loan)
        )

    @staticmethod
    def _protected_in_flight_payments(loan: Loan):
        """Pending collections and any installment with a processing attempt."""
        return (
            loan.payments.filter(
                models.Q(status='pending')
                | models.Q(collection_attempts__status='processing')
            )
            .distinct()
            .order_by('scheduled_date', 'created_at', 'id')
        )

    @staticmethod
    def plan_heal_upcoming_schedule_keeping_pending(
        loan: Loan,
        *,
        calculation_mode: str = 'payment_amount',
        payment_amount: Decimal = None,
        number_of_payments: int = None,
        frequency: str = 'bi-weekly',
        start_date=None,
        reprice: bool = False,
        month_days=None,
    ) -> dict:
        """Simulate rebuilding Scheduled/failed/nsf rows while keeping Pending.

        Does not write. Remaining to schedule =
        loan.total_amount (or repriced total) − completed − protected in-flight.
        Interest for the keep-total path is already baked into total_amount;
        ``reprice=True`` uses the same daily-interest math as Adjust Schedule.
        """
        if loan.status not in [
            'pending_signature',
            'pending_id',
            'pending',
            'pending_funding',
            'active',
            'defaulted',
        ]:
            raise ValueError(f'Cannot heal schedule in status: {loan.status}')

        calculation_mode = calculation_mode or 'payment_amount'
        if calculation_mode not in ['payment_amount', 'number_of_payments']:
            raise ValueError('Invalid schedule calculation mode.')

        money = LoanService.money
        frequency_days = LoanService._frequency_days(frequency)
        if frequency == 'twice-monthly':
            month_days = LoanService._normalized_month_days(
                frequency,
                month_days or LoanService._stored_month_days(loan),
            )
        else:
            month_days = None
        principal = money(loan.principal or Decimal('0.00'))
        if principal <= 0:
            raise ValueError('Loan principal must be greater than zero.')

        protected = list(LoanService._protected_in_flight_payments(loan))
        protected_ids = {p.id for p in protected}
        completed = list(
            loan.payments.filter(status='completed').order_by(
                'scheduled_date', 'created_at', 'id'
            )
        )
        replaceable = list(
            loan.payments.filter(status__in=['scheduled', 'failed', 'nsf', 'unscheduled'])
            .exclude(id__in=protected_ids)
            .order_by('scheduled_date', 'created_at', 'id')
        )
        keep_ids = LoanService._permanent_schedule_keep_ids(loan)
        extra_sum = Decimal('0.00')
        kept_replaceable = []
        for payment in replaceable:
            if payment.id in keep_ids:
                if LoanService.is_collection_failure_extra_payment(payment):
                    extra_sum += money(payment.amount or Decimal('0.00'))
                continue
            kept_replaceable.append(payment)
        replaceable = kept_replaceable
        extra_sum = money(extra_sum)

        completed_sum = sum(
            (money(p.amount or Decimal('0.00')) for p in completed),
            Decimal('0.00'),
        )
        protected_sum = sum(
            (money(p.amount or Decimal('0.00')) for p in protected),
            Decimal('0.00'),
        )
        reserved = money(completed_sum + protected_sum + extra_sum)

        formula = LoanService.get_formula_for_amount(principal) or loan.formula
        if start_date is None:
            if protected:
                start_date = protected[-1].scheduled_date + timedelta(days=frequency_days)
            else:
                start_date = timezone.localdate()
            if start_date < timezone.localdate():
                start_date = timezone.localdate()

        max_payments = 260
        total_amount = money(loan.total_amount or Decimal('0.00'))
        annual_rate = Decimal('0.00')
        priced_principal = principal

        if reprice:
            if formula:
                amounts = LoanService.calculate_from_formula(formula, principal)
                priced_principal = amounts['total_amount']
                annual_rate = formula.annual_interest_rate
            else:
                priced_principal = principal
                annual_rate = Decimal('0.00')

        if calculation_mode == 'number_of_payments':
            if number_of_payments is None:
                raise ValueError('Number of payments is required.')
            num_payments = int(number_of_payments)
            if num_payments < 1 or num_payments > max_payments:
                raise ValueError(
                    f'Number of payments must be between 1 and {max_payments}.'
                )
            if reprice:
                total_amount = LoanService.calculate_schedule_total(
                    principal_balance=priced_principal,
                    annual_rate_percent=annual_rate,
                    start_date=start_date,
                    num_payments=num_payments,
                    frequency_days=frequency_days,
                )
            schedule_total = max(money(total_amount - reserved), Decimal('0.00'))
            installment = money(schedule_total / Decimal(num_payments)) if schedule_total else Decimal('0.00')
        else:
            if payment_amount is None:
                # Prefer a typical open scheduled amount, else formula default split.
                sample = next(
                    (
                        p.amount
                        for p in replaceable
                        if p.status == 'scheduled'
                        and money(p.amount or 0) > Decimal('1.00')
                    ),
                    None,
                )
                if sample is not None:
                    payment_amount = money(sample)
                elif formula and int(formula.default_number_of_payments or 0) > 0:
                    payment_amount = money(
                        max(money(total_amount - reserved), Decimal('0.00'))
                        / Decimal(int(formula.default_number_of_payments))
                    )
                else:
                    raise ValueError('Payment amount is required.')
            payment_amount = money(payment_amount)
            if payment_amount <= 0:
                raise ValueError('Payment amount must be greater than zero.')

            if reprice:
                num_payments = None
                for candidate_count in range(1, max_payments + 1):
                    candidate_total = LoanService.calculate_schedule_total(
                        principal_balance=priced_principal,
                        annual_rate_percent=annual_rate,
                        start_date=start_date,
                        num_payments=candidate_count,
                        frequency_days=frequency_days,
                    )
                    candidate_schedule = max(
                        money(candidate_total - reserved),
                        Decimal('0.00'),
                    )
                    if payment_amount * Decimal(candidate_count) >= candidate_schedule:
                        num_payments = candidate_count
                        total_amount = candidate_total
                        schedule_total = candidate_schedule
                        break
                if num_payments is None:
                    raise ValueError(
                        'Payment amount is too low for this remaining schedule.'
                    )
                installment = payment_amount
            else:
                schedule_total = max(money(total_amount - reserved), Decimal('0.00'))
                if schedule_total <= 0:
                    num_payments = 0
                    installment = Decimal('0.00')
                else:
                    num_payments = int(
                        (schedule_total / payment_amount).to_integral_value(
                            rounding=ROUND_HALF_UP
                        )
                    )
                    if num_payments < 1:
                        num_payments = 1
                    if payment_amount * Decimal(num_payments) < schedule_total:
                        num_payments += 1
                    num_payments = min(num_payments, max_payments)
                    installment = payment_amount

        if schedule_total < 0:
            schedule_total = Decimal('0.00')

        proposed = []
        remaining = schedule_total
        unadjusted_dates = list(
            business_calendar.iter_unadjusted_dates(
                start_date,
                num_payments,
                frequency_days,
                month_days=month_days,
            )
        )
        holidays = business_calendar.holiday_dates_for_years(
            {value.year for value in unadjusted_dates} or {start_date.year}
        )
        for index in range(num_payments):
            if remaining <= 0:
                break
            is_last = index == num_payments - 1
            amount = remaining if is_last else min(installment, remaining)
            amount = money(amount)
            if amount <= 0:
                break
            date_fields = business_calendar.payment_date_fields(
                unadjusted_dates[index], holidays=holidays
            )
            proposed.append(
                {
                    'original_date': date_fields['original_date'],
                    'scheduled_date': date_fields['scheduled_date'],
                    'amount': amount,
                    'status': 'scheduled',
                }
            )
            remaining = money(remaining - amount)

        def _row(payment):
            return {
                'id': str(payment.id),
                'scheduled_date': payment.scheduled_date,
                'amount': money(payment.amount or Decimal('0.00')),
                'status': payment.status,
            }

        open_after = money(
            protected_sum
            + extra_sum
            + sum((p['amount'] for p in proposed), Decimal('0.00'))
        )
        return {
            'loan_id': str(loan.id),
            'loan_status': loan.status,
            'reprice': reprice,
            'frequency': frequency,
            'frequency_days': frequency_days,
            'calculation_mode': calculation_mode,
            'start_date': start_date,
            'payment_amount': money(installment),
            'num_payments': len(proposed),
            'total_amount_before': money(loan.total_amount or Decimal('0.00')),
            'total_amount_after': money(total_amount),
            'balance_before': money(loan.balance or Decimal('0.00')),
            'balance_after': money(total_amount - completed_sum),
            'completed_sum': completed_sum,
            'protected_sum': protected_sum,
            'schedule_total': schedule_total,
            'open_sum_after': open_after,
            'protected': [_row(p) for p in protected],
            'will_delete': [_row(p) for p in replaceable],
            'proposed': proposed,
            'completed': [_row(p) for p in completed],
        }
    
    @staticmethod
    @transaction.atomic
    def heal_upcoming_schedule_keeping_pending(
        loan: Loan,
        *,
        calculation_mode: str = 'payment_amount',
        payment_amount: Decimal = None,
        number_of_payments: int = None,
        frequency: str = 'bi-weekly',
        start_date=None,
        reprice: bool = False,
        dry_run: bool = True,
        user=None,
        notes: str = '',
        month_days=None,
    ) -> dict:
        """Rebuild upcoming schedule rows; never modify Pending / in-flight payments.

        dry_run=True (default) only returns the simulation plan.
        """
        plan = LoanService.plan_heal_upcoming_schedule_keeping_pending(
            loan,
            calculation_mode=calculation_mode,
            payment_amount=payment_amount,
            number_of_payments=number_of_payments,
            frequency=frequency,
            start_date=start_date,
            reprice=reprice,
            month_days=month_days,
        )
        plan['dry_run'] = dry_run
        if dry_run:
            return plan

        loan = Loan.objects.select_for_update().get(pk=loan.pk)
        # Recompute under lock so apply matches current DB.
        plan = LoanService.plan_heal_upcoming_schedule_keeping_pending(
            loan,
            calculation_mode=calculation_mode,
            payment_amount=payment_amount,
            number_of_payments=number_of_payments,
            frequency=frequency,
            start_date=start_date,
            reprice=reprice,
            month_days=month_days,
        )
        plan['dry_run'] = False

        protected_ids = [p['id'] for p in plan['protected']]
        keep_ids = LoanService._permanent_schedule_keep_ids(loan)
        delete_qs = loan.payments.filter(status__in=['scheduled', 'failed', 'nsf', 'unscheduled'])
        if protected_ids:
            delete_qs = delete_qs.exclude(id__in=protected_ids)
        if keep_ids:
            delete_qs = delete_qs.exclude(id__in=keep_ids)
        delete_qs.delete()
        for extra in loan.payments.filter(status='unscheduled', id__in=keep_ids):
            extra.status = 'scheduled'
            extra.save(update_fields=['status'])

        if reprice:
            principal = LoanService.money(loan.principal or Decimal('0.00'))
            loan.formula = LoanService.get_formula_for_amount(principal) or loan.formula
            loan.total_amount = plan['total_amount_after']
            loan.fee = LoanService.money(plan['total_amount_after'] - principal)
            loan.balance = plan['balance_after']
            loan.save(
                update_fields=['formula', 'fee', 'total_amount', 'balance', 'updated_at']
            )
        else:
            # Keep priced totals; only refresh balance to total − completed.
            loan.balance = plan['balance_after']
            loan.save(update_fields=['balance', 'updated_at'])

        created = []
        for row in plan['proposed']:
            created.append(
                Payment.objects.create(
            loan=loan,
                    amount=row['amount'],
                    scheduled_date=row['scheduled_date'],
                    original_date=row.get('original_date') or row['scheduled_date'],
                    type='scheduled',
                    status='scheduled',
                )
            )

        from activity.services import actor_label, log_staff_action

        actor = actor_label(user)
        detail = (
            f'Upcoming schedule healed by {actor}: kept {len(plan["protected"])} '
            f'in-flight payment(s), removed {len(plan["will_delete"])} open row(s), '
            f'created {len(created)} scheduled payment(s) totaling '
            f'${plan["schedule_total"]} from {plan["start_date"]}.'
        )
        if notes:
            detail = f'{detail} {notes}'
        log_staff_action(
            customer=loan.customer,
            loan=loan,
            user=user,
            type_value='payment_scheduled',
            title='Upcoming Schedule Healed',
            description=detail,
            metadata={
                'action': 'heal_upcoming_schedule_keeping_pending',
                'protected_payment_ids': list(protected_ids),
                'num_created': len(created),
                'schedule_total': str(plan['schedule_total']),
                'reprice': reprice,
            },
        )
        plan['created_ids'] = [str(p.id) for p in created]
        return plan
    
    @staticmethod
    @transaction.atomic
    def generate_payment_schedule(loan: Loan, num_payments: int, 
                                  payment_amount: Decimal, 
                                  start_date,
                                  frequency_days: int = 14,
                                  schedule_total: Decimal = None,
                                  month_days=None) -> list:
        """Generate a payment schedule for a loan."""
        payments = []
        remaining = LoanService.money(schedule_total or loan.total_amount)
        unadjusted_dates = list(
            business_calendar.iter_unadjusted_dates(
                start_date, num_payments, frequency_days, month_days=month_days
            )
        )
        holidays = business_calendar.holiday_dates_for_years(
            {value.year for value in unadjusted_dates} or {start_date.year}
        )

        for i, original_date in enumerate(unadjusted_dates):
            is_last = (i == num_payments - 1)
            amt = remaining if is_last else min(payment_amount, remaining)
            remaining -= amt
            date_fields = business_calendar.payment_date_fields(
                original_date, holidays=holidays
            )
            payment = Payment.objects.create(
                loan=loan,
                amount=amt,
                type='scheduled',
                status='scheduled',
                **date_fields,
            )
            payments.append(payment)
        
        return payments

    @staticmethod
    def rebalance_open_schedule_to_total(loan: Loan, *, protect_payment_id=None) -> None:
        """Keep open installments aligned with loan.total_amount after a manual edit.

        Overschedule (e.g. balloon one payment without lowering the rest) causes
        multiple trailing Balance After $0 rows. Reduce/remove later scheduled
        installments; never touch pending/in-flight or deferral-fee rows.
        """
        money = LoanService.money
        payments = list(
            loan.payments.exclude(status='cancelled').order_by(
                'scheduled_date', 'created_at', 'id'
            )
        )
        completed_sum = sum(
            (money(p.amount or Decimal('0.00')) for p in payments if p.status == 'completed'),
            Decimal('0.00'),
        )
        target_open = money((loan.total_amount or Decimal('0.00')) - completed_sum)
        if target_open < 0:
            target_open = Decimal('0.00')

        open_payments = [
            p for p in payments if p.status in ('scheduled', 'pending')
        ]
        open_sum = sum(
            (money(p.amount or Decimal('0.00')) for p in open_payments),
            Decimal('0.00'),
        )
        delta = money(open_sum - target_open)
        # Only correct overshoot (ballooned installment / leftover stubs).
        # Underschedule is left alone — staff use Adjust Schedule to rebuild.
        if delta <= 0:
            return

        for payment in reversed(open_payments):
            if delta <= 0:
                break
            if protect_payment_id and payment.id == protect_payment_id:
                continue
            if payment.status != 'scheduled':
                continue
            if LoanService.is_non_installment_fee_payment(payment):
                continue
            amount = money(payment.amount or Decimal('0.00'))
            if amount <= delta:
                delta = money(delta - amount)
                payment.delete()
            else:
                payment.amount = money(amount - delta)
                payment.save(update_fields=['amount'])
                delta = Decimal('0.00')

    @staticmethod
    def _assert_future_scheduled_installment(payment: Payment, *, action: str) -> None:
        if payment.status in ('failed', 'nsf'):
            raise ValueError('Missed or failed installments cannot be updated.')
        if LoanService.is_collection_failure_extra_payment(payment):
            raise ValueError(
                'Collection failure fees and extra interest cannot be updated.'
            )
        if payment.status in ('completed', 'cancelled'):
            raise ValueError(f'Paid installments cannot be {action}.')
        if payment.status != 'scheduled':
            raise ValueError(f'Only scheduled installments can be {action}.')
        if payment.scheduled_date and payment.scheduled_date < timezone.localdate():
            raise ValueError('Past-due installments cannot be updated.')

    @staticmethod
    @transaction.atomic
    def update_scheduled_payment(
        payment: Payment,
        *,
        scheduled_date=None,
        amount: Decimal = None,
        user=None,
    ) -> Payment:
        """Edit one open installment's date and/or amount without rebuilding the schedule."""
        payment = Payment.objects.select_for_update().select_related('loan').get(
            pk=payment.pk
        )
        loan = Loan.objects.select_for_update().get(pk=payment.loan_id)

        if loan.status not in [
            'pending_signature',
            'pending_id',
            'pending',
            'pending_funding',
            'active',
            'defaulted',
        ]:
            raise ValueError(f'Cannot edit payments for loan in status: {loan.status}')

        LoanService._assert_future_scheduled_installment(payment, action='edited')

        if payment.collection_attempts.filter(status__in=['processing', 'completed']).exists():
            raise ValueError(
                'This installment has an active collection and cannot be edited.'
            )

        if scheduled_date is None and amount is None:
            raise ValueError('Select modify date and/or modify payment before saving.')

        previous_date = payment.scheduled_date
        previous_amount = payment.amount
        update_fields = []
        amount_changed = False

        if scheduled_date is not None and scheduled_date != payment.scheduled_date:
            date_fields = business_calendar.payment_date_fields(scheduled_date)
            payment.original_date = date_fields['original_date']
            payment.scheduled_date = date_fields['scheduled_date']
            update_fields.extend(['original_date', 'scheduled_date'])

        if amount is not None:
            amount = LoanService.money(amount)
            if amount <= 0:
                raise ValueError('Payment amount must be greater than zero.')
            if amount != payment.amount:
                payment.amount = amount
                update_fields.append('amount')
                amount_changed = True

        if not update_fields:
            return payment

        payment._suppress_payment_activity = True
        payment.save(update_fields=list(dict.fromkeys(update_fields)))

        if amount_changed:
            LoanService.rebalance_open_schedule_to_total(
                loan,
                protect_payment_id=payment.id,
            )
            payment.refresh_from_db()

        from activity.services import actor_label, log_staff_action

        actor = actor_label(user)
        changes = []
        if 'scheduled_date' in update_fields:
            date_note = f'date {previous_date} → {payment.scheduled_date}'
            if (
                payment.original_date
                and payment.original_date != payment.scheduled_date
            ):
                date_note += (
                    f' (system moved {payment.original_date} to previous business day)'
                )
            changes.append(date_note)
        if 'amount' in update_fields:
            changes.append(f'amount ${previous_amount} → ${payment.amount}')
        detail = f'Schedule installment updated by {actor}: {", ".join(changes)}.'
        try:
            customer = Customer.objects.get(pk=loan.customer_id)
        except Exception:
            customer = None
        if customer is not None:
            log_staff_action(
                customer=customer,
                loan=loan,
                user=user,
                type_value='payment_scheduled',
                title='Payment Installment Updated',
                description=detail,
                metadata={
                    'action': 'update_scheduled_payment',
                    'payment_id': str(payment.id),
                    'previous_date': str(previous_date),
                    'new_date': str(payment.scheduled_date),
                    'previous_amount': str(previous_amount),
                    'new_amount': str(payment.amount),
                    'original_amount': str(previous_amount),
                },
            )
        return payment

    DEFERRAL_FEE_AMOUNT = Decimal('35.00')
    DEFERRAL_FEE_NOTE = 'Deferral fee $35'
    COLLECTION_FAILURE_FEE_AMOUNT = DEFAULT_NSF_FEE_AMOUNT
    COLLECTION_FAILURE_FEE_NOTE = 'Collection failure fee'
    COLLECTION_FAILURE_RECOVERY_NOTE = 'Failed collection recovery'
    COLLECTION_FAILURE_INTEREST_NOTE = 'Collection failure daily interest'
    COLLECTION_FAILURE_ID_RE = re.compile(r'Collection failure id:\s*([0-9a-fA-F-]{36})')

    @staticmethod
    def is_deferral_fee_payment(payment: Payment) -> bool:
        notes = (payment.notes or '').strip()
        return (
            payment.amount == LoanService.DEFERRAL_FEE_AMOUNT
            and notes.startswith('Deferral fee')
        )

    @staticmethod
    def is_collection_failure_fee_payment(payment: Payment) -> bool:
        notes = (payment.notes or '').strip()
        return notes.startswith(LoanService.COLLECTION_FAILURE_FEE_NOTE)

    @staticmethod
    def is_collection_failure_recovery_payment(payment: Payment) -> bool:
        notes = (payment.notes or '').strip()
        return notes.startswith(LoanService.COLLECTION_FAILURE_RECOVERY_NOTE)

    @staticmethod
    def is_collection_failure_interest_payment(payment: Payment) -> bool:
        notes = (payment.notes or '').strip()
        return notes.startswith(LoanService.COLLECTION_FAILURE_INTEREST_NOTE)

    @staticmethod
    def is_collection_failure_extra_payment(payment: Payment) -> bool:
        """NSF fee and extra-interest rows that stay on the schedule."""
        return (
            LoanService.is_collection_failure_fee_payment(payment)
            or LoanService.is_collection_failure_interest_payment(payment)
        )

    @staticmethod
    def _permanent_schedule_keep_ids(loan: Loan) -> set:
        keep = set()
        for payment in loan.payments.exclude(status='cancelled'):
            if payment.status in ('failed', 'nsf'):
                keep.add(payment.id)
            elif LoanService.is_collection_failure_extra_payment(payment):
                keep.add(payment.id)
        return keep

    @staticmethod
    def collection_failure_interest_amount(payment: Payment) -> Decimal:
        for line in (payment.notes or '').splitlines():
            if not line.startswith('Extension interest: $'):
                continue
            try:
                return LoanService.money(Decimal(line.split('$', 1)[1]))
            except Exception:
                return Decimal('0.00')
        return Decimal('0.00')

    @staticmethod
    def collection_failure_nsf_fee_amount(payment: Payment) -> Decimal:
        for line in (payment.notes or '').splitlines():
            if not line.startswith('NSF fee: $'):
                continue
            try:
                return LoanService.money(Decimal(line.split('$', 1)[1]))
            except Exception:
                return Decimal('0.00')
        return Decimal('0.00')

    ARCHIVED_FAILURE_FEE_MARKER = '[Fee included in restarted agreement]'

    @staticmethod
    def collection_fee_history_payments(loan):
        """Include archived fee evidence without scheduling or charging it twice."""
        return loan.payments.filter(
            ~models.Q(status='cancelled')
            | models.Q(status='cancelled', notes__contains=LoanService.ARCHIVED_FAILURE_FEE_MARKER)
        )

    @staticmethod
    def _failed_payment_interest_section(loan: Loan, planned_interest: Decimal) -> dict:
        """Fees and updated interest for loans that have a failed/NSF payment.

        Planned interest on the loan is ``fee - brokerage``, which already
        includes NSF fees when they were applied. Updated interest is that
        figure with the NSF fees removed (original planned + extra interest).
        """
        money = LoanService.money
        payments = list(LoanService.collection_fee_history_payments(loan))
        has_failed_payments = any(
            payment.status in ('failed', 'nsf') for payment in payments
        )
        if not has_failed_payments:
            return {
                'has_failed_payments': False,
                'collection_failure_fees': None,
                'updated_interest': None,
            }

        fees_by_id: dict[str, Decimal] = {}
        unmatched_fees = Decimal('0.00')
        for payment in payments:
            nsf = LoanService.collection_failure_nsf_fee_amount(payment)
            if nsf <= 0 and LoanService.is_collection_failure_fee_payment(payment):
                nsf = LoanService.collection_failure_fee_amount(loan)
            if nsf <= 0:
                continue
            ids = LoanService._collection_failure_ids_from_payment(payment)
            if ids:
                for collection_id in ids:
                    fees_by_id.setdefault(collection_id, nsf)
            else:
                unmatched_fees = money(unmatched_fees + nsf)

        collection_failure_fees = money(
            sum(fees_by_id.values(), unmatched_fees)
        )
        updated_interest = money(
            max(planned_interest - collection_failure_fees, Decimal('0.00'))
        )
        return {
            'has_failed_payments': True,
            'collection_failure_fees': str(collection_failure_fees),
            'updated_interest': str(updated_interest),
        }

    @staticmethod
    def _collection_failure_original_fill_plan(payments, *, amount: Decimal, cap: Decimal):
        """Top up original remainder installments to the regular cap.

        Returns leftover extra and ``(payment, new_amount, addition)`` updates.
        Only scheduled original rows are changed so failed history, pending
        collections, and generated recovery/fee rows stay intact.
        """
        money = LoanService.money
        remaining = money(amount)
        cap = money(cap or Decimal('0.00'))
        updates = []
        if remaining <= 0 or cap <= 0:
            return remaining, updates

        originals = [
            payment
            for payment in payments
            if payment.status == 'scheduled'
            and not LoanService.is_non_installment_fee_payment(payment)
        ]
        for payment in reversed(originals):
            current = money(payment.amount or Decimal('0.00'))
            space = money(max(cap - current, Decimal('0.00')))
            if space <= 0:
                continue
            addition = min(remaining, space)
            updates.append((payment, money(current + addition), addition))
            remaining = money(remaining - addition)
            if remaining <= 0:
                break
        return remaining, updates

    @staticmethod
    def _collection_failure_original_cap_space(payments, cap: Decimal) -> Decimal:
        money = LoanService.money
        cap = money(cap or Decimal('0.00'))
        if cap <= 0:
            return Decimal('0.00')
        space = Decimal('0.00')
        for payment in payments:
            if payment.status != 'scheduled':
                continue
            if LoanService.is_non_installment_fee_payment(payment):
                continue
            current = money(payment.amount or Decimal('0.00'))
            if current < cap:
                space += cap - current
        return money(space)

    @staticmethod
    def _collection_failure_payment_cap(
        loan: Loan,
        failed_payment: Payment | None,
        missed_amount: Decimal,
    ) -> Decimal:
        money = LoanService.money
        if (
            failed_payment is not None
            and (failed_payment.amount or Decimal('0.00')) > 0
        ):
            return money(failed_payment.amount)
        if missed_amount > 0:
            return money(missed_amount)
        for payment in loan.payments.order_by('scheduled_date', 'created_at', 'id'):
            if LoanService.is_non_installment_fee_payment(payment):
                continue
            if payment.amount and payment.amount > 0:
                return money(payment.amount)
        return Decimal('0.00')

    @staticmethod
    def _allocate_collection_failure_extra(
        loan: Loan,
        *,
        amount: Decimal,
        cap: Decimal,
        first_bucket_date,
        frequency_days: int,
        failure_note: str,
    ) -> Payment | None:
        money = LoanService.money
        remaining = money(amount)
        if remaining <= 0:
            return None

        originals = list(
            loan.payments.exclude(status__in=['completed', 'cancelled', 'failed', 'nsf'])
            .order_by('scheduled_date', 'created_at', 'id')
        )
        remaining, original_updates = LoanService._collection_failure_original_fill_plan(
            originals,
            amount=remaining,
            cap=cap,
        )
        for payment, new_amount, _addition in original_updates:
            payment.amount = new_amount
            payment.save(update_fields=['amount'])
        if remaining <= 0:
            return original_updates[-1][0] if original_updates else None

        buckets = list(
            loan.payments.filter(
                notes__startswith=LoanService.COLLECTION_FAILURE_FEE_NOTE,
            ).order_by('scheduled_date', 'created_at', 'id')
        )
        touched_bucket = None

        if cap <= 0:
            cap = remaining

        if buckets:
            active_bucket = buckets[-1]
            current_amount = money(active_bucket.amount or Decimal('0.00'))
            space = money(max(cap - current_amount, Decimal('0.00')))
            if space > 0:
                addition = min(remaining, space)
                active_bucket.amount = money(current_amount + addition)
                active_bucket.notes = (
                    f'{(active_bucket.notes or "").strip()}\n{failure_note}'
                ).strip()
                active_bucket.save(update_fields=['amount', 'notes'])
                touched_bucket = active_bucket
                remaining = money(remaining - addition)
            next_date = (active_bucket.scheduled_date or first_bucket_date) + timedelta(
                days=frequency_days
            )
        else:
            next_date = first_bucket_date

        while remaining > 0:
            bucket_amount = min(remaining, cap)
            unadjusted_date = next_date
            date_fields = business_calendar.payment_date_fields(unadjusted_date)
            touched_bucket = Payment.objects.create(
                loan=loan,
                amount=bucket_amount,
                type='scheduled',
                status='scheduled',
                notes=(
                    f'{LoanService.COLLECTION_FAILURE_FEE_NOTE}\n'
                    f'{failure_note}'
                ),
                **date_fields,
            )
            remaining = money(remaining - bucket_amount)
            next_date = unadjusted_date + timedelta(days=frequency_days)

        return touched_bucket

    @staticmethod
    def _collection_failure_ids_from_payment(payment: Payment) -> set[str]:
        return set(
            LoanService.COLLECTION_FAILURE_ID_RE.findall((payment.notes or '').strip())
        )

    @staticmethod
    @transaction.atomic
    def rebuild_collection_failure_schedule(
        loan: Loan,
        *,
        dry_run: bool = True,
    ) -> dict:
        """Rebuild old generated collection-failure rows into capped fee buckets."""
        # Keep the row lock off nullable joins; Postgres rejects FOR UPDATE on
        # the nullable side of an outer join.
        loan = Loan.objects.select_for_update().get(pk=loan.pk)
        money = LoanService.money
        frequency_days = LoanService._schedule_frequency_days(loan)

        generated_payments = list(
            loan.payments.filter(
                models.Q(notes__startswith=LoanService.COLLECTION_FAILURE_RECOVERY_NOTE)
                | models.Q(notes__startswith=LoanService.COLLECTION_FAILURE_FEE_NOTE)
                | models.Q(notes__startswith=LoanService.COLLECTION_FAILURE_INTEREST_NOTE)
            ).order_by('scheduled_date', 'created_at', 'id')
        )
        legacy_interest_payments = [
            payment
            for payment in generated_payments
            if LoanService.is_collection_failure_interest_payment(payment)
        ]

        collection_ids = set()
        interest_by_collection_id: dict[str, Decimal] = {}
        for payment in generated_payments:
            ids = LoanService._collection_failure_ids_from_payment(payment)
            collection_ids.update(ids)
            if LoanService.is_collection_failure_interest_payment(payment):
                interest_amount = LoanService.collection_failure_interest_amount(payment)
                for collection_id in ids:
                    interest_by_collection_id[collection_id] = money(
                        interest_by_collection_id.get(collection_id, Decimal('0.00'))
                        + interest_amount
                    )
            elif LoanService.is_collection_failure_fee_payment(payment):
                interest_amount = LoanService.collection_failure_interest_amount(payment)
                for collection_id in ids:
                    if collection_id not in interest_by_collection_id:
                        interest_by_collection_id[collection_id] = interest_amount

        collections = list(
            loan.collection_payments.select_related('payment')
            .filter(
                models.Q(id__in=collection_ids)
                | models.Q(status__in=['failed', 'returned'], payment__status__in=['failed', 'nsf'])
            )
            .order_by('payment__scheduled_date', 'initiated_at', 'created_at', 'id')
        )

        non_generated_payments = list(
            loan.payments.exclude(pk__in=[payment.pk for payment in generated_payments])
            .exclude(status='cancelled')
            .order_by('scheduled_date', 'created_at', 'id')
        )
        last_original_date = None
        for payment in non_generated_payments:
            if payment.scheduled_date and (
                last_original_date is None or payment.scheduled_date > last_original_date
            ):
                last_original_date = payment.scheduled_date
        if last_original_date is None:
            last_original_date = timezone.localdate()

        recovery_date = last_original_date + timedelta(days=frequency_days)
        bucket_date = recovery_date + timedelta(days=frequency_days)
        cap = Decimal('0.00')
        for collection in collections:
            amount = money(collection.payment.amount if collection.payment else collection.amount)
            cap = max(cap, amount)
        if cap <= 0:
            cap = Decimal('0.00')
        has_over_cap_fee_bucket = any(
            LoanService.is_collection_failure_fee_payment(payment)
            and cap > 0
            and money(payment.amount or Decimal('0.00')) > cap
            for payment in generated_payments
        )
        has_missing_generated_rows = bool(collections) and not generated_payments
        has_underfilled_original = (
            bool(collections)
            and LoanService._collection_failure_original_cap_space(
                non_generated_payments,
                cap,
            )
            > 0
        )
        if (
            not legacy_interest_payments
            and not has_over_cap_fee_bucket
            and not has_missing_generated_rows
            and not has_underfilled_original
        ):
            return {
                'loan_id': str(loan.id),
                'dry_run': dry_run,
                'frequency_days': frequency_days,
                'collections_count': 0,
                'delete_count': 0,
                'create_count': 0,
                'existing_generated_total': money(
                    sum(
                        (
                            money(payment.amount or Decimal('0.00'))
                            for payment in generated_payments
                        ),
                        Decimal('0.00'),
                    )
                ),
                'new_generated_total': Decimal('0.00'),
                'balance_before': money(loan.balance or Decimal('0.00')),
                'balance_after': money(loan.balance or Decimal('0.00')),
                'total_amount_before': money(loan.total_amount or Decimal('0.00')),
                'total_amount_after': money(loan.total_amount or Decimal('0.00')),
                'fee_before': money(loan.fee or Decimal('0.00')),
                'fee_after': money(loan.fee or Decimal('0.00')),
                'will_delete': [],
                'proposed': [],
                'skipped_reason': 'already_current_shape',
            }

        proposed = []
        bucket_amount = Decimal('0.00')
        current_bucket_date = bucket_date
        bucket_notes: list[str] = []
        simulated_balance = money(loan.balance or Decimal('0.00'))
        original_amounts_before = {
            payment.id: payment.amount
            for payment in non_generated_payments
        }
        original_amount_updates = {}

        def flush_bucket():
            nonlocal bucket_amount, current_bucket_date, bucket_notes
            if bucket_amount <= 0:
                return
            proposed.append({
                'amount': money(bucket_amount),
                'status': 'scheduled',
                'type': 'scheduled',
                'scheduled_date': current_bucket_date,
                'notes': (
                    f'{LoanService.COLLECTION_FAILURE_FEE_NOTE}\n'
                    + '\n'.join(bucket_notes)
                ),
                'kind': 'fee_interest',
            })
            bucket_amount = Decimal('0.00')
            bucket_notes = []
            current_bucket_date = current_bucket_date + timedelta(days=frequency_days)

        for collection in collections:
            collection_id = str(collection.id)
            reason = (
                collection.failure_reason
                or (collection.payment.failure_reason if collection.payment else '')
                or 'Unknown'
            ).strip()
            missed_amount = money(
                collection.payment.amount if collection.payment else collection.amount
            )
            if missed_amount > 0:
                proposed.append({
                    'amount': missed_amount,
                    'status': 'scheduled',
                    'type': 'scheduled',
                    'scheduled_date': recovery_date,
                    'notes': (
                        f'{LoanService.COLLECTION_FAILURE_RECOVERY_NOTE} ${missed_amount}\n'
                        f'Collection failure id: {collection_id}\n'
                        f'Reason: {reason}'
                    ),
                    'kind': 'recovery',
                })

            stored_interest = collection_id in interest_by_collection_id
            if stored_interest:
                interest = money(interest_by_collection_id[collection_id])
            else:
                interest = LoanService._period_interest_for_balance(
                    loan,
                    outstanding=simulated_balance,
                    days=frequency_days * 2,
                )
            nsf_fee_amount = LoanService.collection_failure_fee_amount(loan)
            extra = money(nsf_fee_amount + interest)
            simulated_balance = money(simulated_balance + extra)
            remaining, fill_updates = LoanService._collection_failure_original_fill_plan(
                non_generated_payments,
                amount=extra,
                cap=cap,
            )
            for payment, new_amount, _addition in fill_updates:
                payment.amount = new_amount
                original_amount_updates[payment.id] = payment
            note = (
                f'Collection failure id: {collection_id}\n'
                f'Reason: {reason}\n'
                f'NSF fee: ${nsf_fee_amount}\n'
                f'Extension interest: ${interest}'
            )
            while remaining > 0:
                if cap <= 0:
                    addition = remaining
                else:
                    space = money(cap - bucket_amount)
                    if space <= 0:
                        flush_bucket()
                        space = cap
                    addition = min(remaining, space)

                bucket_amount = money(bucket_amount + addition)
                if note not in bucket_notes:
                    bucket_notes.append(note)
                remaining = money(remaining - addition)

        flush_bucket()

        existing_generated_total = sum(
            (money(payment.amount or Decimal('0.00')) for payment in generated_payments),
            Decimal('0.00'),
        )
        new_generated_total = money(
            sum((row['amount'] for row in proposed), Decimal('0.00'))
        )
        completed_sum = sum(
            (
                money(payment.amount or Decimal('0.00'))
                for payment in non_generated_payments
                if payment.status == 'completed'
            ),
            Decimal('0.00'),
        )
        open_original_sum = sum(
            (
                money(payment.amount or Decimal('0.00'))
                for payment in non_generated_payments
                if payment.status not in ('completed', 'cancelled', 'failed', 'nsf')
            ),
            Decimal('0.00'),
        )
        balance_after = money(open_original_sum + new_generated_total)
        total_after = money(completed_sum + balance_after)
        fee_after = money(total_after - money(loan.principal or Decimal('0.00')))

        plan = {
            'loan_id': str(loan.id),
            'dry_run': dry_run,
            'frequency_days': frequency_days,
            'collections_count': len(collections),
            'delete_count': len(generated_payments),
            'create_count': len(proposed),
            'existing_generated_total': money(existing_generated_total),
            'new_generated_total': new_generated_total,
            'balance_before': money(loan.balance or Decimal('0.00')),
            'balance_after': balance_after,
            'total_amount_before': money(loan.total_amount or Decimal('0.00')),
            'total_amount_after': total_after,
            'fee_before': money(loan.fee or Decimal('0.00')),
            'fee_after': fee_after,
            'will_delete': [
                {
                    'id': str(payment.id),
                    'scheduled_date': payment.scheduled_date,
                    'amount': money(payment.amount or Decimal('0.00')),
                    'status': payment.status,
                    'notes': (payment.notes or '').splitlines()[0] if payment.notes else '',
                }
                for payment in generated_payments
            ],
            'proposed': proposed,
        }

        if dry_run or not collections:
            for payment in non_generated_payments:
                payment.amount = original_amounts_before[payment.id]
            return plan

        for payment in original_amount_updates.values():
            payment.save(update_fields=['amount'])
        for payment in generated_payments:
            payment.delete()
        for row in proposed:
            date_fields = business_calendar.payment_date_fields(row['scheduled_date'])
            Payment.objects.create(
                loan=loan,
                amount=row['amount'],
                type=row['type'],
                status=row['status'],
                notes=row['notes'],
                **date_fields,
            )

        loan.balance = balance_after
        loan.total_amount = total_after
        loan.fee = fee_after
        loan.save(update_fields=['balance', 'total_amount', 'fee', 'updated_at'])
        if loan.status == 'stopped':
            loan.unschedule_remaining_payments()
        return plan

    @staticmethod
    def is_non_installment_fee_payment(payment: Payment) -> bool:
        return (
            LoanService.is_deferral_fee_payment(payment)
            or LoanService.is_collection_failure_fee_payment(payment)
            or LoanService.is_collection_failure_recovery_payment(payment)
            or LoanService.is_collection_failure_interest_payment(payment)
        )

    @staticmethod
    def _schedule_frequency_days(loan: Loan) -> int:
        """Cadence for deferral placement and frequency badge (selected schedule).

        Prefer the staff-selected cadence stored on the loan, then gaps between
        real installments, then formula default, then bi-weekly.
        """
        stored = (getattr(loan, 'schedule_frequency', None) or '').strip()
        if stored:
            try:
                return LoanService._frequency_days(stored)
            except ValueError:
                pass
        dates = []
        for payment in loan.payments.order_by('scheduled_date', 'created_at', 'id'):
            if LoanService.is_non_installment_fee_payment(payment):
                continue
            if payment.scheduled_date is None:
                continue
            if not dates or payment.scheduled_date != dates[-1]:
                dates.append(payment.scheduled_date)
        if len(dates) >= 2:
            for index in range(len(dates) - 1):
                delta = (dates[index + 1] - dates[index]).days
                if delta > 0:
                    return delta

        formula = getattr(loan, 'formula', None)
        if formula and getattr(formula, 'default_frequency_days', None):
            days = int(formula.default_frequency_days)
            if days > 0:
                return days
        return 14

    @staticmethod
    def _deferral_extra_interest(loan: Loan, frequency_days: int) -> Decimal:
        """Interest for extending the schedule by one payment period.

        Uses the same annualized daily rate as Adjust Schedule
        (``repayment_percent / 100 / 365``) on the current outstanding balance.
        Falls back to flat daily interest from the fee breakdown when no rate.
        """
        if frequency_days <= 0:
            return Decimal('0.00')

        money = LoanService.money
        formula = getattr(loan, 'formula', None)
        outstanding = money(loan.balance or Decimal('0.00'))

        if formula is not None:
            annual_rate = formula.annual_interest_rate or Decimal('0.00')
            if annual_rate > 0 and outstanding > 0:
                daily_rate = annual_rate / Decimal('100') / Decimal('365')
                return money(outstanding * daily_rate * Decimal(frequency_days))

        principal = loan.principal or Decimal('0.00')
        brokerage = Decimal('0.00')
        if formula is not None and principal:
            brokerage = money(principal * formula.brokerage_percent / Decimal('100'))

        deferral_fee_total = Decimal('0.00')
        for payment in loan.payments.all():
            if LoanService.is_non_installment_fee_payment(payment):
                deferral_fee_total += money(payment.amount or Decimal('0.00'))

        planned_interest = money(
            max(
                (loan.fee or Decimal('0.00')) - brokerage - deferral_fee_total,
                Decimal('0.00'),
            )
        )
        if formula is not None:
            planned_days = (
                int(formula.default_number_of_payments)
                * int(formula.default_frequency_days)
            )
        else:
            schedule_dates = list(
                loan.payments.order_by('scheduled_date').values_list(
                    'scheduled_date', flat=True
                )
            )
            if len(schedule_dates) >= 2:
                planned_days = max((schedule_dates[-1] - schedule_dates[0]).days, 0)
            else:
                planned_days = 0

        if planned_days <= 0 or planned_interest <= 0:
            return Decimal('0.00')
        daily_interest = planned_interest / Decimal(planned_days)
        return money(daily_interest * Decimal(frequency_days))

    @staticmethod
    def _period_interest_for_balance(
        loan: Loan,
        *,
        outstanding: Decimal,
        days: int,
    ) -> Decimal:
        if days <= 0:
            return Decimal('0.00')
        money = LoanService.money
        formula = getattr(loan, 'formula', None)
        annual_rate = (
            formula.annual_interest_rate
            if formula is not None
            else Decimal('0.00')
        )
        if annual_rate <= 0 or outstanding <= 0:
            return Decimal('0.00')
        daily_rate = annual_rate / Decimal('100') / Decimal('365')
        return money(money(outstanding) * daily_rate * Decimal(days))

    @staticmethod
    @transaction.atomic
    def defer_scheduled_payment(payment: Payment, *, user=None) -> tuple:
        """Defer one open installment to schedule end; add $35 fee + period interest.

        The fee is always created as a normal scheduled Payment on the original
        date; staff can mark that fee paid later (Interac / manual). Daily
        interest for the extra period is added to the deferred installment and
        loan totals so the open schedule stays aligned with ``total_amount``.
        """
        # Avoid select_related on nullable FKs under FOR UPDATE (Postgres rejects outer joins).
        payment = Payment.objects.select_for_update().select_related('loan').get(
            pk=payment.pk
        )
        loan = Loan.objects.select_for_update().get(pk=payment.loan_id)

        if loan.status not in [
            'pending_signature',
            'pending_id',
            'pending',
            'pending_funding',
            'active',
            'defaulted',
        ]:
            raise ValueError(f'Cannot defer payments for loan in status: {loan.status}')

        LoanService._assert_future_scheduled_installment(payment, action='deferred')

        if LoanService.is_deferral_fee_payment(payment):
            raise ValueError('Deferral fee payments cannot be deferred again.')

        if payment.collection_attempts.filter(status__in=['processing', 'completed']).exists():
            raise ValueError(
                'This installment has an active collection and cannot be deferred.'
            )

        previous_date = payment.scheduled_date
        previous_amount = LoanService.money(payment.amount or Decimal('0.00'))
        frequency_days = LoanService._schedule_frequency_days(loan)
        fee_amount = LoanService.money(LoanService.DEFERRAL_FEE_AMOUNT)
        extra_interest = LoanService._deferral_extra_interest(loan, frequency_days)
        total_delta = LoanService.money(fee_amount + extra_interest)

        last_other_date = (
            loan.payments.exclude(pk=payment.pk)
            .order_by('-scheduled_date', '-created_at')
            .values_list('scheduled_date', flat=True)
            .first()
        )
        end_unadjusted = (last_other_date or previous_date) + timedelta(days=frequency_days)
        date_fields = business_calendar.payment_date_fields(end_unadjusted)
        end_date = date_fields['scheduled_date']
        payment.original_date = date_fields['original_date']
        payment.scheduled_date = end_date
        update_fields = ['scheduled_date', 'original_date']
        if extra_interest > 0:
            payment.amount = LoanService.money(previous_amount + extra_interest)
            update_fields.append('amount')
        defer_note = f'Deferred from {previous_date}'
        if extra_interest > 0:
            defer_note = f'{defer_note}; daily interest ${extra_interest}'
        existing_notes = (payment.notes or '').strip()
        payment.notes = (
            f'{existing_notes}\n{defer_note}'.strip() if existing_notes else defer_note
        )
        update_fields.append('notes')
        payment._suppress_payment_activity = True
        payment.save(update_fields=update_fields)

        loan.fee = LoanService.money((loan.fee or Decimal('0.00')) + total_delta)
        loan.total_amount = LoanService.money(
            (loan.total_amount or Decimal('0.00')) + total_delta
        )
        loan.balance = LoanService.money((loan.balance or Decimal('0.00')) + total_delta)
        loan.save(update_fields=['fee', 'total_amount', 'balance', 'updated_at'])

        fee_payment = Payment.objects.create(
            loan=loan,
            amount=fee_amount,
            type='scheduled',
            status='scheduled',
            scheduled_date=previous_date,
            notes=LoanService.DEFERRAL_FEE_NOTE,
            created_by=user if getattr(user, 'is_authenticated', False) else None,
        )

        from activity.services import actor_label, log_staff_action

        actor = actor_label(user)
        if extra_interest > 0:
            detail = (
                f'Payment deferred by {actor}: installment ${previous_amount} moved from '
                f'{previous_date} to {end_date}; daily interest ${extra_interest} applied '
                f'to installment; $35 deferral fee scheduled as payment on {previous_date}.'
            )
        else:
            detail = (
                f'Payment deferred by {actor}: installment ${previous_amount} moved from '
                f'{previous_date} to {end_date}; $35 deferral fee scheduled as payment on '
                f'{previous_date}.'
            )
        # Load customer only for audit (never fail the defer if audit/customer join breaks).
        try:
            customer = Customer.objects.get(pk=loan.customer_id)
        except Exception:
            customer = None
        if customer is not None:
            log_staff_action(
                customer=customer,
                loan=loan,
                user=user,
                type_value='payment_scheduled',
                title='Payment Deferred',
                description=detail,
                metadata={
                    'action': 'defer_scheduled_payment',
                    'payment_id': str(payment.id),
                    'deferral_fee_payment_id': str(fee_payment.id),
                    'previous_date': str(previous_date),
                    'new_date': str(end_date),
                    'fee_amount': str(fee_amount),
                    'extra_interest': str(extra_interest),
                    'frequency_days': frequency_days,
                    'frequency': LoanService._frequency_key_from_days(frequency_days),
                },
            )
        payment.refresh_from_db()
        fee_payment.refresh_from_db()
        return payment, fee_payment

    @staticmethod
    @transaction.atomic
    def apply_collection_failure_fee(
        collection: CollectionPayment,
        *,
        reason: str = '',
    ) -> Payment | None:
        """Apply the schedule changes for a failed Zūm collection.

        The failed installment stays as history and does not pay down the
        balance. Recovery rows are added before collection-failure fee/interest
        rows. The $50 fee plus extension interest first tops up any
        original remainder installment to the normal installment amount,
        then fills capped extra rows before spilling into a new row.
        """
        # Postgres cannot FOR UPDATE a nullable payment outer join.
        collection = CollectionPayment.objects.select_for_update(of=("self",)).select_related(
            'loan',
            'payment',
        ).get(pk=collection.pk)
        loan = Loan.objects.select_for_update().get(pk=collection.loan_id)
        failed_payment = collection.payment
        fee_amount = LoanService.collection_failure_fee_amount(loan)
        collection_id = str(collection.id)

        existing_fee = loan.payments.filter(
            notes__startswith=LoanService.COLLECTION_FAILURE_FEE_NOTE,
            notes__contains=f'Collection failure id: {collection_id}',
        ).order_by('scheduled_date', 'created_at', 'id').first()
        if existing_fee:
            return existing_fee

        recovery_exists = loan.payments.filter(
            notes__startswith=LoanService.COLLECTION_FAILURE_RECOVERY_NOTE,
            notes__contains=f'Collection failure id: {collection_id}',
        ).exists()

        frequency_days = LoanService._schedule_frequency_days(loan)
        last_schedule_date = (
            loan.payments.exclude(status='cancelled')
            .order_by('-scheduled_date', '-created_at', '-id')
            .values_list('scheduled_date', flat=True)
            .first()
        )
        base_date = (
            last_schedule_date
            or (
                failed_payment.scheduled_date
                if failed_payment is not None
                else timezone.localdate(collection.initiated_at)
            )
        )
        existing_fee_payment = loan.payments.filter(
            notes__startswith=LoanService.COLLECTION_FAILURE_FEE_NOTE,
        ).order_by('scheduled_date', 'created_at', 'id').first()

        if existing_fee_payment:
            fee_date = existing_fee_payment.scheduled_date
            missed_date = fee_date - timedelta(days=frequency_days)
        else:
            missed_date = base_date + timedelta(days=frequency_days)
            fee_date = missed_date + timedelta(days=frequency_days)
        missed_amount = LoanService.money(collection.amount or Decimal('0.00'))
        if failed_payment is not None:
            missed_amount = LoanService.money(failed_payment.amount or missed_amount)
        payment_cap = LoanService._collection_failure_payment_cap(
            loan,
            failed_payment,
            missed_amount,
        )
        extension_days = frequency_days * 2
        extra_interest = LoanService._deferral_extra_interest(loan, extension_days)

        recovery_payment = None
        if missed_amount > 0 and not recovery_exists:
            date_fields = business_calendar.payment_date_fields(missed_date)
            recovery_payment = Payment.objects.create(
                loan=loan,
                amount=missed_amount,
                type='scheduled',
                status='scheduled',
                notes=(
                    f'{LoanService.COLLECTION_FAILURE_RECOVERY_NOTE} ${missed_amount}\n'
                    f'Collection failure id: {collection_id}\n'
                    f'Reason: {(reason or collection.failure_reason or "Unknown").strip()}'
                ),
                **date_fields,
            )
        failure_note = (
            f'Collection failure id: {collection_id}\n'
            f'Reason: {(reason or collection.failure_reason or "Unknown").strip()}'
        )
        extra_amount = LoanService.money(fee_amount + extra_interest)
        fee_payment = LoanService._allocate_collection_failure_extra(
            loan,
            amount=extra_amount,
            cap=payment_cap,
            first_bucket_date=fee_date,
            frequency_days=frequency_days,
            failure_note=(
                f'{failure_note}\n'
                f'NSF fee: ${fee_amount}\n'
                f'Extension interest: ${extra_interest}'
            ),
        )

        total_delta = extra_amount
        loan.fee = LoanService.money((loan.fee or Decimal('0.00')) + total_delta)
        loan.total_amount = LoanService.money(
            (loan.total_amount or Decimal('0.00')) + total_delta
        )
        loan.balance = LoanService.money((loan.balance or Decimal('0.00')) + total_delta)
        loan.save(update_fields=['fee', 'total_amount', 'balance', 'updated_at'])

        from .collection_policy import should_enter_collections, should_stop_collections

        failure_reason = reason or collection.failure_reason
        if (loan.collections_recovered_at is not None
                and collection.initiated_at <= loan.collections_recovered_at):
            # Preserve the financial return, without undoing a later agreement.
            return fee_payment
        if loan.status == 'stopped' or should_stop_collections(loan, failure_reason):
            loan.mark_stopped(notes=f'Collections stopped: {failure_reason or "missed collections"}')
        elif loan.status == 'active' and should_enter_collections(loan, failure_reason):
            loan.mark_defaulted(notes=f'In collections: {failure_reason or "missed payment"}')

        return fee_payment

    @staticmethod
    def _applied_collection_failure_ids(loan: Loan) -> set[str]:
        ids = set()
        for payment in LoanService.collection_fee_history_payments(loan):
            ids.update(LoanService._collection_failure_ids_from_payment(payment))
        return ids

    @staticmethod
    def _applied_collection_failure_fee_ids(loan: Loan) -> set[str]:
        """Collection ids that already have an NSF extra row, not just recovery."""
        ids = set()
        for payment in LoanService.collection_fee_history_payments(loan):
            if not LoanService.is_collection_failure_extra_payment(payment):
                continue
            ids.update(LoanService._collection_failure_ids_from_payment(payment))
        return ids

    @staticmethod
    def _unlinked_nsf_extra_count(loan: Loan) -> int:
        """Fee extra rows that have no collection-failure id (already-healed orphans)."""
        count = 0
        for payment in LoanService.collection_fee_history_payments(loan):
            if not LoanService.is_collection_failure_extra_payment(payment):
                continue
            if LoanService._collection_failure_ids_from_payment(payment):
                continue
            nsf = LoanService.collection_failure_nsf_fee_amount(payment)
            if nsf <= 0 and LoanService.is_collection_failure_fee_payment(payment):
                nsf = LoanService.collection_failure_fee_amount(loan)
            if nsf > 0:
                count += 1
        return count

    @staticmethod
    def loan_needs_collection_failure_fee_heal(loan: Loan) -> bool:
        """True when NSF/failed history is missing the $50 extra application."""
        fee_ids = LoanService._applied_collection_failure_fee_ids(loan)
        for collection in loan.collection_payments.all():
            if collection.status == 'cancelled':
                continue
            if str(collection.id) in fee_ids:
                continue
            if collection.status in ('failed', 'returned', 'rejected'):
                return True
            payment = collection.payment
            if payment is not None and payment.status in ('failed', 'nsf'):
                return True
        unlinked_missed = 0
        for payment in loan.payments.exclude(status='cancelled'):
            if payment.status not in ('failed', 'nsf'):
                continue
            if payment.collection_attempts.exists():
                continue
            unlinked_missed += 1
        return unlinked_missed > LoanService._unlinked_nsf_extra_count(loan)

    @staticmethod
    def heal_missing_collection_failure_fees_for_loans(loans) -> int:
        """Apply missing NSF extras for each loan that still needs them."""
        healed = 0
        for loan in loans:
            try:
                if not LoanService.loan_needs_collection_failure_fee_heal(loan):
                    continue
                if LoanService.apply_missing_collection_failure_fees(
                    loan,
                    create_missing_collections=True,
                ):
                    healed += 1
            except Exception:
                logger.exception(
                    "Unable to apply missing NSF extras for loan %s",
                    getattr(loan, 'pk', None),
                )
        return healed

    @staticmethod
    def ensure_failed_collections_for_missed_payments(loan: Loan) -> list:
        """Create local failed collections for NSF/failed rows that have none."""
        created = []
        skipped_covered = 0
        covered = LoanService._unlinked_nsf_extra_count(loan)
        for payment in loan.payments.filter(
            status__in=['failed', 'nsf']
        ).order_by('scheduled_date', 'created_at', 'id'):
            if payment.collection_attempts.exists():
                continue
            if skipped_covered < covered:
                skipped_covered += 1
                continue
            created.append(
                CollectionPayment.objects.create(
                    loan=loan,
                    payment=payment,
                    amount=payment.amount or Decimal('0.00'),
                    status='failed',
                    failure_reason=payment.failure_reason or 'Non-sufficient funds',
                    returned_at=timezone.now(),
                )
            )
        return created

    @staticmethod
    @transaction.atomic
    def apply_missing_collection_failure_fees(
        loan: Loan,
        *,
        create_missing_collections: bool = False,
    ) -> list:
        """Apply $50 NSF extras for returned collections that never received them."""
        loan = Loan.objects.select_for_update().get(pk=loan.pk)
        fee_ids = LoanService._applied_collection_failure_fee_ids(loan)
        applied = []

        from .zumrails import apply_collection_failure

        for payment in loan.payments.filter(
            status__in=['failed', 'nsf']
        ).order_by('scheduled_date', 'created_at', 'id'):
            processing = payment.collection_attempts.filter(
                status='processing',
            ).order_by('initiated_at', 'created_at', 'id').first()
            if processing is None or str(processing.id) in fee_ids:
                continue
            apply_collection_failure(
                processing,
                reason=(
                    processing.failure_reason
                    or payment.failure_reason
                    or 'Non-sufficient funds'
                ),
                status='failed',
            )
            applied.append(processing)
            fee_ids.update(LoanService._applied_collection_failure_fee_ids(loan))

        if create_missing_collections:
            LoanService.ensure_failed_collections_for_missed_payments(loan)

        collections = list(
            loan.collection_payments.filter(
                models.Q(status__in=['failed', 'returned', 'rejected'])
                | models.Q(payment__status__in=['failed', 'nsf'])
            )
            .exclude(status='cancelled')
            .select_related('payment')
            .order_by(
                'payment__scheduled_date',
                'initiated_at',
                'created_at',
                'id',
            )
        )
        for collection in collections:
            if str(collection.id) in fee_ids:
                continue
            LoanService.apply_collection_failure_fee(
                collection,
                reason=collection.failure_reason or '',
            )
            applied.append(collection)
            fee_ids.update(LoanService._applied_collection_failure_fee_ids(loan))
        return applied

    @staticmethod
    @transaction.atomic
    def mark_deferral_fee_paid(
        payment: Payment,
        *,
        method: str = 'etransfer',
        reference: str = '',
        user=None,
    ) -> Payment:
        """Mark a $35 deferral-fee Payment as paid (Interac or manual)."""
        if method not in ('etransfer', 'manual'):
            raise ValueError('Fee payment method must be etransfer or manual.')

        payment = Payment.objects.select_for_update().select_related('loan').get(pk=payment.pk)
        loan = payment.loan

        if not LoanService.is_deferral_fee_payment(payment):
            raise ValueError('Only the $35 deferral fee payment can be marked paid here.')

        if payment.status == 'completed':
            raise ValueError('This deferral fee is already marked paid.')

        if payment.status not in ('scheduled', 'pending', 'failed', 'nsf'):
            raise ValueError('This deferral fee cannot be marked paid in its current status.')

        if payment.collection_attempts.filter(status__in=['processing', 'completed']).exists():
            raise ValueError(
                'This deferral fee has an active collection and cannot be marked paid manually.'
            )

        payment.type = method
        payment.status = 'completed'
        payment.processed_at = timezone.now()
        payment.failure_reason = None
        payment.reference = (reference or '').strip() or (
            'INTERAC-DEFERRAL-FEE' if method == 'etransfer' else 'MANUAL-DEFERRAL-FEE'
        )
        payment.save(update_fields=[
            'type',
            'status',
            'processed_at',
            'failure_reason',
            'reference',
        ])
        loan.apply_payment(payment.amount, user=user)

        from activity.services import actor_label, log_staff_action

        actor = actor_label(user)
        method_label = 'Interac' if method == 'etransfer' else 'manual'
        try:
            customer = Customer.objects.get(pk=loan.customer_id)
        except Exception:
            customer = None
        if customer is not None:
            log_staff_action(
                customer=customer,
                loan=loan,
                user=user,
                type_value='payment_completed',
                title='Deferral Fee Marked Paid',
                description=(
                    f'$35 deferral fee marked paid ({method_label}) by {actor} '
                    f'for {payment.scheduled_date}.'
                ),
                metadata={
                    'action': 'mark_deferral_fee_paid',
                    'payment_id': str(payment.id),
                    'method': method,
                    'amount': str(payment.amount),
                    'reference': payment.reference,
                },
            )
        payment.refresh_from_db()
        return payment
