# loans/services.py
"""
Business logic services for loan operations.
Called by views and celery tasks.
"""
import logging
import re
import threading
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
from datetime import timedelta
from django.db import models, transaction
from django.utils import timezone
from config.tenant_context import get_current_tenant_database
from accounts.models import Customer, Lender
from . import business_calendar
from .models import CollectionPayment, FundedPayment, Loan, LoanFormula, Payment

logger = logging.getLogger(__name__)


_true_up_state = threading.local()


class LoanService:
    """Service class for loan operations."""

    RECEIVED_PAYMENT_MAX_AGE_DAYS = 3
    DEFAULT_NSF_FEE_AMOUNT = Decimal('50.00')
    DEFAULT_BROKERAGE_PERCENT = Decimal('70.00')
    DEFAULT_INTEREST_PERCENT = Decimal('29.00')
    # Stopped loans still accept Interac/manual credits when PAD cannot run
    # (account closed / inactive). Do not reactivate; only reduce balance.
    STAFF_CREDIT_LOAN_STATUSES = ('active', 'defaulted', 'stopped')

    @staticmethod
    def money(value):
        return value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    @staticmethod
    def equal_installment_amounts(total: Decimal, count: int) -> list[Decimal]:
        """Split a monetary total exactly, assigning spare cents earliest first."""
        total = LoanService.money(total)
        if count <= 0 or total < 0:
            raise ValueError("A nonnegative total and positive payment count are required.")
        cents, extra = divmod(int(total * 100), count)
        return [
            Decimal(cents + (index < extra)) / Decimal("100")
            for index in range(count)
        ]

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
        from loans.renewal import normalize_rule_operators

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
            'payment_application_order': LoanService.payment_application_order_for_lender(lender),
            'applications_ibv_policy': lender.applications_ibv_policy,
            'renewal_ibv_policy': lender.renewal_ibv_policy,
            'renewals_enabled': bool(getattr(lender, 'renewals_enabled', True)),
            'renewal_max_remaining_payments': int(
                getattr(lender, 'renewal_max_remaining_payments', 1) or 1
            ),
            'renewal_min_repayment_percent': LoanService.money(
                getattr(lender, 'renewal_min_repayment_percent', None) or Decimal('1.00')
            ),
            'renewal_min_cash_brokerage_repayment_percent': LoanService.money(
                getattr(lender, 'renewal_min_cash_brokerage_repayment_percent', None)
                or Decimal('0.00')
            ),
            'renewal_percentage_basis': 'cash_principal',
            'renewal_stop_payment_policy': (
                lender.renewal_stop_payment_policy
                if getattr(lender, 'renewal_stop_payment_policy', None) in ('allow', 'block')
                else 'block'
            ),
            'renewal_history_scope': (
                lender.renewal_history_scope
                if getattr(lender, 'renewal_history_scope', None) in ('current_loan', 'all_loans')
                else 'current_loan'
            ),
            'renewal_processing_policy': (
                lender.renewal_processing_policy
                if getattr(lender, 'renewal_processing_policy', None) in ('allow', 'block')
                else 'block'
            ),
            'renewal_min_completed_payments': 1,
            'renewal_rule_operators': normalize_rule_operators(
                getattr(lender, 'renewal_rule_operators', None)
            ),
        }

    @staticmethod
    def payment_application_order_for_lender(lender: Lender | None = None) -> str:
        order = getattr(lender, 'payment_application_order', None) or 'fees_interest_first'
        if order not in ('fees_interest_first', 'principal_first'):
            return 'fees_interest_first'
        return order

    @staticmethod
    def payment_application_order(loan: Loan | None = None) -> str:
        lender = LoanService._lender_for_customer(
            getattr(loan, 'customer', None) if loan is not None else None
        )
        return LoanService.payment_application_order_for_lender(lender)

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
        interest_base: Decimal = None,
    ) -> Decimal:
        """
        Interest is annualized and calculated by days outstanding.

        interest_base (flat-interest loans): every day of the term earns
        interest_base * annual_daily_rate, however much has been repaid.
        Otherwise (legacy estimate):
        interest for each period = remaining_balance * annual_daily_rate * days
        """
        daily_rate = annual_rate_percent / Decimal('100') / Decimal('365')
        if interest_base is not None:
            days = Decimal(num_payments) * Decimal(frequency_days)
            return LoanService.money(principal_balance + interest_base * daily_rate * days)

        remaining = principal_balance
        total_interest = Decimal('0.00')

        for _ in range(num_payments):
            interest = remaining * daily_rate * Decimal(frequency_days)
            total_interest += interest

            principal_portion = principal_balance / Decimal(num_payments)
            remaining = max(Decimal('0.00'), remaining - principal_portion)

        return LoanService.money(principal_balance + total_interest)

    @staticmethod
    def daily_payoff_breakdown(
        loan: Loan,
        as_of_date=None,
        *,
        check_stored_balance=True,
        include_timeline=False,
    ) -> dict:
        from .daily_interest import Event, calculate

        as_of = as_of_date or timezone.localdate()
        if not loan.funded_at:
            return {}
        funded_date = timezone.localtime(loan.funded_at).date()
        formula = loan.formula
        rate = loan.pricing_interest_percent
        if rate is None:
            rate = getattr(formula, 'repayment_percent', Decimal('0.00'))
        brokerage_rate = loan.pricing_brokerage_percent
        if brokerage_rate is None:
            brokerage_rate = getattr(formula, 'brokerage_percent', Decimal('0.00'))
        brokerage = LoanService.money(loan.principal * brokerage_rate / Decimal('100'))
        events = []
        warnings = []
        if as_of < funded_date:
            warnings.append('Quote date precedes funding.')
        if loan.pricing_interest_percent is None and formula is None:
            warnings.append('Historical annual interest rate is unavailable.')
        payments = list(loan.payments.all())
        received_total = sum((payment.amount for payment in payments
                              if payment.status == 'completed' and not LoanService.is_deferral_fee_payment(payment)), Decimal('0.00'))
        if check_stored_balance and LoanService.money(loan.total_amount - received_total) != LoanService.money(loan.balance):
            warnings.append('Stored balance does not reconcile with recorded payments and credits.')
        collections = list(loan.collection_payments.all())
        by_id = {str(item.id): item for item in collections}
        represented = set()
        charges = list(loan.charges.all())
        charged_collections = {str(charge.collection_id) for charge in charges if charge.collection_id}
        fee_payment_ids = {p.id for p in payments if LoanService.is_deferral_fee_payment(p)}
        for item in collections:
            if item.payment_id in fee_payment_ids:
                continue
            if not item.settled_at:
                continue
            key = f'collection:{item.id}'
            receipt_on = timezone.localtime(item.settled_at).date()
            events.append(Event(receipt_on, key, 'receipt', item.amount,
                                application_order=item.payment_application_order or 'fees_interest_first',
                                sequence=item.settled_at.isoformat()))
            represented.add(item.payment_id)
            if item.status in ('failed', 'returned', 'rejected'):
                if item.returned_at:
                    returned_on = timezone.localtime(item.returned_at).date()
                    # A return cannot predate the receipt it undoes.
                    if returned_on < receipt_on:
                        returned_on = receipt_on
                    events.append(Event(returned_on, f'return:{item.id}', 'reversal', item.amount, key,
                                        sequence=item.returned_at.isoformat()))
                else:
                    warnings.append(f'Returned collection {item.id} has no return timestamp.')
        for payment in payments:
            if LoanService.is_deferral_fee_payment(payment):
                continue
            if (payment.status != 'cancelled'
                    and LoanService.collection_failure_nsf_fee_amount(payment) > 0
                    and not LoanService._collection_failure_ids_from_payment(payment)):
                warnings.append(f'NSF fee on payment {payment.id} has no collection link.')
            if payment.status != 'completed' or payment.id in represented:
                continue
            if payment.type in ('manual', 'etransfer', 'rebate'):
                effective_date = payment.original_date or payment.scheduled_date
            elif payment.processed_at:
                effective_date = timezone.localtime(payment.processed_at).date()
            else:
                effective_date = payment.scheduled_date
                warnings.append(f'Payment {payment.id} has no settlement timestamp.')
            events.append(Event(effective_date, f'payment:{payment.id}', 'receipt', payment.amount,
                                application_order=payment.payment_application_order or 'fees_interest_first',
                                sequence=(payment.processed_at or payment.created_at).isoformat()))
        for charge in LoanService.recorded_collection_failure_charges(loan):
            if charge['collection_id'] in charged_collections:
                continue
            collection = by_id.get(charge['collection_id'])
            if collection is None or collection.returned_at is None:
                warnings.append(f"NSF charge {charge['collection_id']} has no failure timestamp.")
                continue
            events.append(Event(timezone.localtime(collection.returned_at).date(),
                                f"fee:{charge['collection_id']}", 'fee', charge['nsf_fee'],
                                sequence=collection.returned_at.isoformat()))
        for charge in charges:
            if charge.payment_id in fee_payment_ids:
                continue
            charged_at = charge.collection.returned_at if charge.collection_id else charge.created_at
            events.append(Event(charge.effective_date, charge.source_key, 'fee', charge.amount,
                                sequence=charged_at.isoformat() if charged_at else ''))
        if any(event.date < funded_date for event in events):
            warnings.append('Financial events predate the recorded funding date.')
        if warnings:
            return {'daily_payoff_available': False, 'calculation_warnings': warnings}
        interest_base = (
            LoanService.money(loan.principal + brokerage)
            if LoanService.uses_initial_balance_interest(loan) else None
        )
        result = calculate(
            principal=loan.principal, brokerage=brokerage, annual_rate=rate,
            funded_date=funded_date, as_of=as_of, events=events,
            application_order=LoanService.payment_application_order(loan),
            interest_base=interest_base,
            include_timeline=include_timeline,
        )
        # Fee receipts are visible in history but never enter the loan calculator.
        fee_events = []
        represented_fees = set()
        for item in collections:
            if item.payment_id not in fee_payment_ids or not item.settled_at:
                continue
            if item.status not in ('failed', 'returned', 'rejected'):
                represented_fees.add(item.payment_id)
            key = f'collection:{item.id}'
            fee_events.append(Event(timezone.localtime(item.settled_at).date(), key, 'receipt', item.amount,
                                    sequence=item.settled_at.isoformat()))
            if item.status in ('failed', 'returned', 'rejected') and item.returned_at:
                fee_events.append(Event(max(timezone.localtime(item.returned_at).date(), timezone.localtime(item.settled_at).date()),
                                        f'return:{item.id}', 'reversal', item.amount, key,
                                        sequence=item.returned_at.isoformat()))
        for payment in payments:
            if payment.id not in fee_payment_ids or payment.id in represented_fees or payment.status != 'completed':
                continue
            received_at = payment.processed_at or payment.created_at
            fee_events.append(Event(timezone.localtime(received_at).date(), f'payment:{payment.id}',
                                    'receipt', payment.amount, sequence=received_at.isoformat()))
        for event in fee_events:
            if event.date > as_of or event.date < funded_date:
                continue
            before_fee = [item for item in events if (item.date, item.sequence) <= (event.date, event.sequence)]
            unchanged = calculate(principal=loan.principal, brokerage=brokerage, annual_rate=rate,
                                  funded_date=funded_date, as_of=event.date, events=before_fee,
                                  application_order=LoanService.payment_application_order(loan),
                                  interest_base=interest_base)
            result['account_history'].append({
                'date': event.date.isoformat(), 'event_id': event.key, 'kind': event.kind,
                'amount': str(LoanService.money(event.amount)), 'reverses': event.reverses,
                'application_order': '', 'balance_before': unchanged['payoff_today'],
                'balance_after': unchanged['payoff_today'],
                'allocations': {'principal': '0.00', 'brokerage': '0.00', 'interest': '0.00',
                                'credit': '0.00', 'fees': str(LoanService.money(event.amount if event.kind == 'receipt' else -event.amount))},
            })
        result['account_history'].sort(key=lambda item: item['date'])
        result['daily_payoff_available'] = True
        result['calculation_warnings'] = []
        return result

    @staticmethod
    def projected_open_payment_allocations(loan: Loan) -> dict:
        """Project the fee, interest, and financed-principal split of open rows.

        This starts from today's reconciled accounting buckets. Future interest
        follows the loan's interest method; accrued interest and later charges
        never earn interest. balance_after is what that debit would leave owing,
        so the Balance column is one running total from today's payoff.
        """
        quote = LoanService.daily_payoff_breakdown(loan)
        if not quote.get('daily_payoff_available'):
            return {}
        rows = [
            (str(p.pk), p.scheduled_date, p.amount, LoanService.is_deferral_fee_payment(p))
            for p in loan.payments.filter(
                status__in=('scheduled', 'pending', 'unscheduled')
            ).order_by('scheduled_date', 'created_at', 'id')
        ]
        projected, _remaining = LoanService._project_open_rows(loan, rows, quote)
        return projected

    @staticmethod
    def _project_open_rows(loan: Loan, rows, quote: dict):
        """Simulate rows [(key, date, amount, is_deferral_fee)] from today's quote.

        Returns ({key: allocation}, amount still owed after the last row).
        Deferral fees are separate from the loan balance and are passed through.
        """
        money = LoanService.money
        buckets = {
            'fees': Decimal(quote['unpaid_nsf_fees']),
            'interest': Decimal(quote['earned_unpaid_interest']),
            'brokerage': Decimal(quote['remaining_financed_brokerage']),
            'principal': Decimal(quote['remaining_cash_principal']),
        }
        order = (
            ('brokerage', 'principal', 'fees', 'interest')
            if LoanService.payment_application_order(loan) == 'principal_first'
            else ('fees', 'interest', 'brokerage', 'principal')
        )

        # A credit already belongs to the customer, so consume it before
        # projecting additional receipts.
        credit = Decimal(quote.get('unapplied_credit') or '0.00')
        for name in order:
            applied = min(credit, buckets[name])
            buckets[name] -= applied
            credit -= applied

        annual_rate = Decimal(quote['annual_rate_percent'])
        flat_base = (
            LoanService.initial_interest_base(loan)
            if LoanService.uses_initial_balance_interest(loan) else None
        )
        cursor = timezone.localdate()
        projections = {}

        for key, scheduled_date, amount, is_deferral_fee in rows:
            if is_deferral_fee:
                projections[key] = {
                    'interest': '0.00', 'principal': '0.00', 'cash_principal': '0.00',
                    'financed_brokerage': '0.00', 'fees': str(money(amount)), 'credit': '0.00',
                    'balance_after': str(money(max(sum(buckets.values()), Decimal('0.00')))),
                }
                continue
            effective_date = max(scheduled_date or cursor, cursor)
            days = max((effective_date - cursor).days, 0)
            outstanding = buckets['principal'] + buckets['brokerage']
            if flat_base is None:
                interest_bearing = outstanding
            else:
                interest_bearing = flat_base if outstanding > 0 else Decimal('0.00')
            future_interest = (
                interest_bearing * annual_rate / Decimal('36500') * Decimal(days)
            )
            buckets['interest'] = money(buckets['interest'] + future_interest)
            cursor = effective_date

            remaining = money(amount or Decimal('0.00'))
            allocation = {name: Decimal('0.00') for name in buckets}
            for name in order:
                applied = min(remaining, buckets[name])
                buckets[name] -= applied
                remaining -= applied
                allocation[name] = applied

            projections[key] = {
                'interest': str(money(allocation['interest'])),
                'principal': str(money(allocation['principal'] + allocation['brokerage'])),
                'cash_principal': str(money(allocation['principal'])),
                'financed_brokerage': str(money(allocation['brokerage'])),
                'fees': str(money(allocation['fees'])),
                'credit': str(money(remaining)),
                'balance_after': str(money(sum(buckets.values()))),
            }

        return projections, money(sum(buckets.values()))

    @staticmethod
    def get_interest_breakdown(loan: Loan, as_of_date=None, *, include_timeline: bool = True) -> dict:
        """Return scheduled pricing alongside a dated daily-simple payoff.

        Historical gaps leave the scheduled comparison visible, but suppress
        a payoff quote until the missing financial events are reconciled.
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

        nsf_charges = LoanService.recorded_collection_failure_charges(loan)
        nsf_total = sum((item['nsf_fee'] for item in nsf_charges), Decimal('0.00'))
        planned_interest = (loan.fee or Decimal('0.00')) - brokerage_fee - nsf_total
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
            loan, planned_interest + nsf_total
        )
        daily_breakdown = LoanService.daily_payoff_breakdown(
            loan,
            as_of_date=as_of,
            include_timeline=include_timeline,
        )
        if daily_breakdown.get('daily_payoff_available'):
            payoff_today = Decimal(daily_breakdown['payoff_today'])
            actual_interest = Decimal(daily_breakdown['earned_interest_total'])
            interest_adjustment = money(actual_interest - planned_interest)
            unused_daily_interest = money(max(remaining_balance - payoff_today, Decimal('0.00')))
            rounded_daily = Decimal(daily_breakdown['daily_interest'])
            timeline = daily_breakdown.pop('interest_timeline', [])

        scheduled_outstanding = money(loan.balance or Decimal('0.00'))
        future_interest_saved = money(
            max(scheduled_outstanding - payoff_today, Decimal('0.00'))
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
            'payoff_today': (
                None if daily_breakdown.get('daily_payoff_available') is False
                else str(payoff_today)
            ),
            'scheduled_outstanding': str(scheduled_outstanding),
            'future_interest_saved': str(future_interest_saved),
            'nsf_charges': [
                {**item, 'nsf_fee': str(item['nsf_fee']),
                 'extension_interest': str(item['extension_interest'])}
                for item in nsf_charges
            ],
            'timeline': timeline,
            **failed_section,
            **daily_breakdown,
        }

    @staticmethod
    def payoff_today_amount(loan: Loan, as_of_date=None):
        """Remaining balance if the client pays today (unearned daily interest removed)."""
        money = LoanService.money
        breakdown = LoanService.get_interest_breakdown(
            loan, as_of_date=as_of_date, include_timeline=False
        )
        if breakdown['payoff_today'] is None:
            return None, None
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
        Customer.objects.select_for_update().get(pk=customer.pk)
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
                interest_base=None,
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
            interest_method=Loan.INTEREST_REMAINING_BALANCE,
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
        'defaulted',
        'stopped',
    )
    APPROVAL_STAGE_STATUSES = (
        'ibv_pending',
        'pending',
        'pending_signature',
        'pending_id',
        'pending_funding',
    )

    @staticmethod
    def open_installment_status(loan: Loan) -> str:
        """Hold the schedule until funding so collections are not sent early.

        Renewals and other loans still in approval use unscheduled. A funded
        loan, including right after Fund, uses scheduled.
        """
        if getattr(loan, 'funded_at', None):
            return 'scheduled'
        if loan.status in LoanService.APPROVAL_STAGE_STATUSES:
            return 'unscheduled'
        return 'scheduled'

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
        Customer.objects.select_for_update().get(pk=customer.pk)
        if customer.loans.filter(
            status__in=LoanService.BLOCKING_APPLICATION_STATUSES
        ).exists():
            raise ValueError(
                'A new application cannot be started while another '
                'application or loan is in progress.'
            )
        if not customer.loans.filter(status__in=['human_declined', 'expired']).exists():
            raise ValueError('Only declined or expired applicants can start a new application.')

        from banking.ibv_request import FRESH_FLINKS_LOGIN_ERROR
        from banking.models import BankConnection
        from activity.services import log_staff_action

        BankConnection.objects.filter(customer=customer, is_active=True).update(
            is_active=False
        )
        BankConnection.objects.filter(customer=customer, provider='flinks').update(
            is_active=False,
            sync_status='failed',
            sync_error=FRESH_FLINKS_LOGIN_ERROR,
        )

        customer.banking_verified = False
        customer.ibv_refill_requested = True
        customer.contract_completed = False
        customer.onboarding_stage = 'banking_verification'
        customer.save(
            update_fields=[
                'banking_verified',
                'ibv_refill_requested',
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

        Customer.objects.select_for_update().get(pk=customer.pk)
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

        from banking.ibv_request import FRESH_FLINKS_LOGIN_ERROR
        from banking.models import BankConnection

        BankConnection.objects.filter(customer=customer, provider='flinks').update(
            is_active=False,
            sync_status='failed',
            sync_error=FRESH_FLINKS_LOGIN_ERROR,
        )
        customer.banking_verified = False
        customer.ibv_refill_requested = True
        customer.ibv_source = ''
        customer.contract_completed = False
        customer.onboarding_stage = 'banking_verification'
        customer.save(
            update_fields=[
                'banking_verified',
                'ibv_refill_requested',
                'ibv_source',
                'contract_completed',
                'onboarding_stage',
                'updated_at',
            ]
        )

        principal = customer.requested_loan_amount or Decimal('0.00')
        if not isinstance(principal, Decimal):
            principal = Decimal(str(principal))
        if principal <= 0:
            principal = LoanService.money(old_loan.principal or Decimal('0.00'))
        from loans.renewal import settlement_amount
        old_balance = settlement_amount(old_loan)
        if principal <= old_balance:
            raise ValueError(
                'New loan amount must be greater than the old loan balance.'
            )

        status = 'ibv_pending'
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
                f'pay off remaining ${old_balance} on the '
                'current loan at funding. The client receives the difference.'
            ),
            metadata={
                'action': 'start_early_renewal',
                'previous_loan_id': str(old_loan.id),
                'old_balance': str(old_balance),
                'new_principal': str(loan.principal),
            },
        )
        from loans.collection_state import sync_customer_status
        sync_customer_status(loan)
        return loan

    @staticmethod
    @transaction.atomic
    def start_paid_off_renewal(customer: Customer, *, user=None, requested_amount=None) -> Loan:
        """Open a new loan after payoff. Nothing is withheld from the new advance."""
        from activity.services import actor_label, log_staff_action
        from banking.ibv_request import FRESH_FLINKS_LOGIN_ERROR
        from banking.models import BankConnection

        Customer.objects.select_for_update().get(pk=customer.pk)
        paid_off = (
            customer.loans.filter(status='paid_off').order_by('-created_at').first()
        )
        if paid_off is None:
            raise ValueError('A renewal without a balance transfer requires a paid-off loan.')
        if customer.loans.filter(status__in=LoanService.BLOCKING_APPLICATION_STATUSES).exists():
            raise ValueError(
                'A renewal cannot be started while another application or loan is open.'
            )
        if requested_amount is None:
            raise ValueError('Choose the new loan amount.')
        principal = LoanService.money(requested_amount)
        if principal <= 0:
            raise ValueError('Enter a valid loan amount.')

        customer.requested_loan_amount = principal
        BankConnection.objects.filter(customer=customer, provider='flinks').update(
            is_active=False,
            sync_status='failed',
            sync_error=FRESH_FLINKS_LOGIN_ERROR,
        )
        customer.banking_verified = False
        customer.ibv_refill_requested = True
        customer.ibv_source = ''
        customer.contract_completed = False
        customer.onboarding_stage = 'banking_verification'
        customer.save(
            update_fields=[
                'requested_loan_amount',
                'banking_verified',
                'ibv_refill_requested',
                'ibv_source',
                'contract_completed',
                'onboarding_stage',
                'updated_at',
            ]
        )
        loan = LoanService._create_priced_application(
            customer,
            status='ibv_pending',
            previous_loan=None,
            notes=f'Renewal after paid-off loan {paid_off.id}. No balance transfer.',
        )
        loan.renewal_source_loan = paid_off
        loan.save(update_fields=['renewal_source_loan', 'updated_at'])
        actor = actor_label(user) if user else 'Staff'
        log_staff_action(
            customer=customer,
            loan=loan,
            user=user if getattr(user, 'is_authenticated', False) else None,
            type_value='loan_renewed',
            title='Renewal Started',
            description=(
                f'{actor} started a renewal for ${loan.principal}. '
                'The paid-off loan stays closed and the full new amount is sent.'
            ),
            metadata={
                'action': 'start_paid_off_renewal',
                'paid_off_loan_id': str(paid_off.id),
                'new_principal': str(loan.principal),
            },
        )
        from loans.collection_state import sync_customer_status
        sync_customer_status(loan)
        return loan

    @staticmethod
    def finalize_early_renewal_funding(loan: Loan, *, user=None) -> Decimal:
        from loans.collection_state import sync_customer_status

        if not getattr(loan, 'previous_loan_id', None):
            sync_customer_status(loan)
            return Decimal('0.00')
        return LoanService.complete_early_renewal_payoff(loan, user=user)

    @staticmethod
    def assert_renewal_ready_to_fund(loan: Loan) -> None:
        previous = getattr(loan, 'previous_loan', None)
        if previous is None:
            return
        from loans.renewal import early_renewal_ineligible_reason

        reason = early_renewal_ineligible_reason(previous)
        if reason:
            raise ValueError(reason)
        LoanService.disbursement_amount(loan)
        LoanService.assert_early_renewal_payoff_recordable(loan)

    class _PayoffDryRun(Exception):
        pass

    @staticmethod
    def assert_early_renewal_payoff_recordable(loan: Loan) -> None:
        """Run the payoff step in a rolled-back savepoint so funding is refused before money moves.

        Recording the old loan's payoff happens after the payout. If it fails then,
        the customer has the net money but the old loan stays open and keeps debiting.
        """
        try:
            with transaction.atomic():
                LoanService.complete_early_renewal_payoff(Loan.objects.select_related('previous_loan').get(pk=loan.pk))
                raise LoanService._PayoffDryRun()
        except LoanService._PayoffDryRun:
            return
        except ValueError as exc:
            raise ValueError(f"The previous loan's payoff cannot be recorded, so funding was not sent: {exc}") from exc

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
        existing = previous.payments.filter(type='manual', notes__startswith=note).first()
        if existing:
            stored = LoanService.money(loan.renewal_payoff_amount or existing.amount)
            return stored

        from loans.renewal import processing_collection_summary, settlement_amount
        payoff = settlement_amount(previous)
        processing = processing_collection_summary(previous)
        if processing['count']:
            raise ValueError(
                f'{processing["count"]} payment(s) totaling ${processing["amount"]} '
                'are still processing. Wait for confirmation before completing the payoff.'
            )
        if payoff <= 0:
            if processing['count']:
                previous.status = 'refinanced'
                previous.is_active = False
                previous.save(update_fields=['status', 'is_active', 'updated_at'])
            if loan.renewal_payoff_amount is None:
                loan.renewal_payoff_amount = Decimal('0.00')
                loan.save(update_fields=['renewal_payoff_amount', 'updated_at'])
            return Decimal('0.00')

        LoanService.record_payment(
            previous,
            payoff,
            payment_type='manual',
            notes=note,
            user=user,
        )
        loan.renewal_payoff_amount = payoff
        loan.save(update_fields=['renewal_payoff_amount', 'updated_at'])
        from loans.collection_state import sync_customer_status
        sync_customer_status(loan)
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
                'processing_payments_excluded': str(processing['amount']),
                'processing_payment_count': processing['count'],
            },
        )
        return payoff

    @staticmethod
    @transaction.atomic
    def approve_loan(loan: Loan, approved_by=None, notes: str = None, source='human') -> Loan:
        if source != 'human':
            raise ValueError('AI decisions must be recorded with set_ai_decision.')
        if loan.status not in ['ibv_pending', 'pending', 'pending_signature', 'pending_id']:
            raise ValueError(f"Cannot approve loan in status: {loan.status}")

        from loans.ibv_policy import can_skip_ibv, skip_ibv, require_ibv
        if can_skip_ibv(loan):
            loan = skip_ibv(loan, user=approved_by)
        require_ibv(loan)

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
            extra_context = {'portal_url': f'{frontend_url}/login'}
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
            from loans.renewal import settlement_amount
            old_balance = settlement_amount(loan.previous_loan) if loan.previous_loan else Decimal('0.00')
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
        from loans.ibv_policy import require_ibv
        require_ibv(loan)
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

        from loans.ibv_policy import require_ibv
        require_ibv(loan)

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
        received_date = LoanService.normalize_received_payment_date(received_date)
        LoanService.assert_receipt_within_payoff(loan, amount, as_of_date=received_date)
        recognized_interest = LoanService._recognize_daily_interest(loan, as_of_date=received_date)
        balance = LoanService.money(loan.balance or Decimal('0.00'))
        if amount > balance:
            raise ValueError(
                f'Amount cannot exceed the remaining balance of ${balance}.'
            )

        forgive = LoanService._unused_interest_to_forgive(loan, amount, as_of_date=received_date)
        payment_notes = notes or ''
        if recognized_interest:
            payment_notes = f'{payment_notes}\nEarned daily interest recognized: ${recognized_interest}'.strip()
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
        from .collection_state import recover_after_receipt
        loan = recover_after_receipt(loan, payment, user=user)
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
                    'earned_interest_recognized': str(recognized_interest),
                },
            )
        from .collection_state import sync_customer_status
        sync_customer_status(loan)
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
    def _recognize_daily_interest(loan: Loan, as_of_date=None) -> Decimal:
        """Recognize earned interest beyond the existing scheduled balance at receipt."""
        payoff, _unused = LoanService.payoff_today_amount(loan, as_of_date=as_of_date)
        if payoff is None:
            return Decimal('0.00')
        addition = LoanService.money(payoff - loan.balance)
        if addition <= 0:
            return Decimal('0.00')
        loan.balance += addition
        loan.total_amount += addition
        loan.fee += addition
        loan.save(update_fields=['balance', 'total_amount', 'fee', 'updated_at'])
        return addition

    @staticmethod
    def _unused_interest_to_forgive(loan: Loan, amount: Decimal, as_of_date=None) -> Decimal:
        """Forgive leftover unearned interest when the payment pays the loan off today."""
        money = LoanService.money
        amount = money(amount)
        payoff, _unused = LoanService.payoff_today_amount(loan, as_of_date=as_of_date)
        if payoff is None:
            return Decimal('0.00')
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
        if LoanService.is_deferral_fee_payment(payment):
            raise ValueError('Deferral fee receipts cannot be edited as loan repayments.')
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
        from .collection_state import undo_receipt_recovery
        undo_receipt_recovery(loan, payment, user=user)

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

        # Exclude the old receipt from payoff replay while correcting it.
        payment.status = 'cancelled'
        payment._suppress_payment_activity = True
        payment.save(update_fields=['status'])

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
        if payment.type != 'rebate':
            # Same limit as a new receipt: the corrected amount cannot overpay.
            LoanService.assert_receipt_within_payoff(loan, next_amount, as_of_date=next_date)

        forgive = (
            Decimal('0.00')
            if payment.type == 'rebate'
            else LoanService._unused_interest_to_forgive(loan, next_amount, as_of_date=next_date)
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
        from .collection_state import recover_after_receipt
        loan = recover_after_receipt(loan, payment, user=user)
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

    OPEN_INSTALLMENT_STATUSES = ('scheduled', 'pending', 'unscheduled')
    TRUE_UP_MAX_STEPS = 120

    @staticmethod
    def close_if_fully_paid(loan: Loan, *, user=None) -> bool:
        """Close a collecting loan whose daily payoff has reached zero.

        Unearned future interest is dropped (early payoff), remaining loan
        installments are cancelled so nothing more is debited, and the loan is
        marked paid off. Separate deferral-fee rows stay open and keep the loan
        collecting until they are paid. A debit already in flight cannot be
        recalled; if it settles it shows as customer credit.
        """
        money = LoanService.money
        if loan.status not in ('active', 'defaulted', 'stopped', 'refinanced') or not loan.funded_at:
            return False
        quote = LoanService.daily_payoff_breakdown(loan, check_stored_balance=False)
        if not quote.get('daily_payoff_available') or money(Decimal(quote['payoff_today'])) > 0:
            return False
        cancelled = (
            loan.payments.filter(status__in=('scheduled', 'unscheduled'))
            .exclude(LoanService.deferral_fee_filter())
            .update(status='cancelled')
        )
        completed = LoanService._installment_sum(loan, ('completed',))
        in_flight = LoanService._installment_sum(loan, ('pending',))
        loan.balance = in_flight
        loan.total_amount = money(completed + in_flight)
        loan.fee = money(max(loan.total_amount - (loan.principal or Decimal('0.00')), Decimal('0.00')))
        loan.save(update_fields=['balance', 'total_amount', 'fee', 'updated_at'])
        has_open_fee = loan.payments.filter(
            LoanService.deferral_fee_filter(), status__in=LoanService.OPEN_INSTALLMENT_STATUSES,
        ).exists()
        if not has_open_fee and loan.status != 'paid_off':
            previous_status = loan.status
            loan.status = 'paid_off'
            loan.is_active = False
            loan._activity_actor = user
            loan.save(update_fields=['status', 'is_active', 'updated_at'])
            loan.log_state_event(
                event_type='paid_off', previous_status=previous_status, new_status='paid_off',
                user=user, notes='Daily payoff reached $0; remaining installments cancelled.',
            )
        if cancelled:
            logger.info('Loan %s fully paid: %s open installments cancelled', loan.pk, cancelled)
        return True

    @staticmethod
    def _installment_sum(loan: Loan, statuses) -> Decimal:
        """Sum of loan installments (deferral fees excluded) in the given statuses."""
        money = LoanService.money
        return money(sum(
            (money(p.amount or Decimal('0.00')) for p in loan.payments.filter(status__in=statuses)
             if not LoanService.is_deferral_fee_payment(p)),
            Decimal('0.00'),
        ))

    @staticmethod
    def true_up_flat_interest_schedule(loan: Loan) -> bool:
        """Flat-interest loans: make the open schedule collect exactly what is owed.

        Every day until the last installment earns flat interest on X, so a
        longer term (NSF recovery, deferral, adjusted schedule) automatically
        includes the interest for its extra days. Divide the revised amount
        across editable installments on their existing dates, with at most a
        cent between amounts. Pending/processing rows and separate fee rows
        are never redistributed. Returns True on change.
        """
        money = LoanService.money
        if not LoanService.uses_initial_balance_interest(loan) or not loan.funded_at:
            return False
        if loan.status not in ("active", "defaulted", "stopped"):
            return False
        quote = LoanService.daily_payoff_breakdown(loan, check_stored_balance=False)
        if not quote.get("daily_payoff_available"):
            return False  # Missing evidence is not guessed.
        if money(Decimal(quote["payoff_today"])) <= 0:
            return False

        open_rows = list(
            loan.payments.filter(
                status__in=LoanService.OPEN_INSTALLMENT_STATUSES
            ).order_by("scheduled_date", "created_at", "id")
        )
        cap = LoanService.regular_installment_amount(loan)
        if cap <= 0:
            cap = max(
                (money(r.amount or Decimal("0.00")) for r in open_rows),
                default=Decimal("0.00"),
            )
        if cap <= 0:
            return False
        frequency_days = LoanService._schedule_frequency_days(loan)
        new_status = (
            "unscheduled"
            if loan.status == "stopped" or loan.collection_mode == "interac"
            else "scheduled"
        )
        protected_ids = set(
            LoanService._protected_in_flight_payments(loan).values_list("pk", flat=True)
        )
        plan = [
            {
                "row": r,
                "key": str(r.pk),
                "date": r.scheduled_date,
                "original": r.original_date or r.scheduled_date,
                "amount": money(r.amount or Decimal("0.00")),
                "fee_only": LoanService.is_deferral_fee_payment(r),
                "fixed": r.pk in protected_ids
                or r.collection_attempts.filter(status="completed").exists()
                or not r.scheduled_date or r.scheduled_date <= timezone.localdate()
                or r.type != "scheduled"
                or LoanService.is_non_installment_fee_payment(r),
            }
            for r in open_rows
        ]

        def editable():
            return [
                item
                for item in plan
                if not item["fee_only"]
                and not item["fixed"]
                and not item.get("removed")
            ]

        def simulate():
            rows = [
                (item["key"], item["date"], item["amount"], item["fee_only"])
                for item in plan
                if not item.get("removed")
            ]
            return LoanService._project_open_rows(loan, rows, quote)

        new_index = 0
        for _step in range(LoanService.TRUE_UP_MAX_STEPS):
            projected, remaining = simulate()
            over = money(
                sum(
                    (
                        Decimal(projected[item["key"]]["credit"])
                        for item in plan
                        if not item.get("removed") and not item["fee_only"]
                    ),
                    Decimal("0.00"),
                )
            )
            rows = editable()
            if rows:
                # Correct the projected total, then spread it over the same
                # dates/count. Re-project because paying principal earlier can
                # change when flat interest stops accruing.
                target = max(
                    money(sum((item["amount"] for item in rows), Decimal("0.00"))
                          + remaining - over),
                    Decimal("0.00"),
                )
                amounts = LoanService.equal_installment_amounts(target, len(rows))
                if amounts != [item["amount"] for item in rows]:
                    for item, amount in zip(rows, amounts):
                        item["amount"] = amount
                    continue
            if remaining <= 0 and over <= 0:
                break
            if over > 0:
                if not rows:
                    break  # Only in-flight rows left; any credit is shown, not hidden.
                last = rows[-1]
                if last["amount"] > over:
                    last["amount"] = money(last["amount"] - over)
                else:
                    last["removed"] = True
                continue
            if rows and rows[-1]["amount"] < cap:
                last = rows[-1]
                last["amount"] = money(min(cap, last["amount"] + remaining))
                continue
            anchor = next(
                (item for item in reversed(plan) if not item.get("removed")), None
            )
            original = (
                anchor["original"] if anchor else timezone.localdate()
            ) + timedelta(days=frequency_days)
            if original <= timezone.localdate():
                original = timezone.localdate() + timedelta(days=frequency_days)
            fields = business_calendar.payment_date_fields(original)
            new_index += 1
            plan.append(
                {
                    "row": None,
                    "key": f"new-{new_index}",
                    "date": fields["scheduled_date"],
                    "original": fields["original_date"],
                    "fields": fields,
                    "amount": money(min(cap, remaining)),
                    "fee_only": False,
                    "fixed": False,
                }
            )
        else:
            logger.warning(
                "Flat-interest true-up did not settle for loan %s; schedule left unchanged",
                loan.pk,
            )
            return False

        changed = False
        for item in plan:
            row = item["row"]
            if item["fixed"] or item["fee_only"]:
                continue
            if row is None:
                if not item.get("removed") and item["amount"] > 0:
                    Payment.objects.create(
                        loan=loan,
                        amount=item["amount"],
                        type="scheduled",
                        status=new_status,
                        **item["fields"],
                    )
                    changed = True
                continue
            if item.get("removed") or item["amount"] <= 0:
                row.delete()
                changed = True
            elif money(row.amount or Decimal("0.00")) != item["amount"]:
                row.amount = item["amount"]
                row._suppress_payment_activity = True
                row.save(update_fields=["amount"])
                changed = True

        # The contract follows the schedule: total = paid + still to collect.
        completed = LoanService._installment_sum(loan, ("completed",))
        open_total = LoanService._installment_sum(
            loan, LoanService.OPEN_INSTALLMENT_STATUSES
        )
        total = money(completed + open_total)
        if (
            money(loan.balance or Decimal("0.00")),
            money(loan.total_amount or Decimal("0.00")),
        ) != (open_total, total):
            loan.balance = open_total
            loan.total_amount = total
            loan.fee = money(
                max(total - (loan.principal or Decimal("0.00")), Decimal("0.00"))
            )
            loan.save(update_fields=["balance", "total_amount", "fee", "updated_at"])
            changed = True
        return changed

    @staticmethod
    def schedule_loan_true_up(loan_id, using='default') -> None:
        """Run the paid-off check and flat-interest true-up once, after commit."""
        if loan_id is None or getattr(_true_up_state, 'running', False):
            return
        connection = transaction.get_connection(using)
        # One run per loan per transaction. Django drops queued callbacks on
        # rollback, so checking its queue never leaves a stale marker behind.
        if connection.in_atomic_block and any(
            getattr(entry[1], 'loan_true_up_id', None) == loan_id and not getattr(entry[1], 'executed', False)
            for entry in connection.run_on_commit
        ):
            return

        def run():
            run.executed = True
            _true_up_state.running = True
            try:
                with transaction.atomic(using=using):
                    loan = Loan.objects.using(using).select_for_update().filter(pk=loan_id).first()
                    if loan is not None and not LoanService.close_if_fully_paid(loan):
                        LoanService.true_up_flat_interest_schedule(loan)
            except Exception:
                logger.exception('Loan true-up failed for %s', loan_id)
            finally:
                _true_up_state.running = False

        run.loan_true_up_id = loan_id
        transaction.on_commit(run, using=using)

    @staticmethod
    def assert_receipt_within_payoff(loan: Loan, amount: Decimal, *, as_of_date=None) -> None:
        """Refuse payoff receipts until in-flight collections are confirmed."""
        money = LoanService.money
        quote = LoanService.daily_payoff_breakdown(loan, as_of_date=as_of_date, check_stored_balance=False)
        if not quote.get('daily_payoff_available'):
            return
        payoff = money(Decimal(quote['payoff_today']))
        in_flight = money(sum(
            (c.amount or Decimal('0.00') for c in loan.collection_payments.filter(status='processing')
             if not (c.payment_id and LoanService.is_deferral_fee_payment(c.payment))),
            Decimal('0.00'),
        ))
        limit = money(max(payoff - in_flight, Decimal("0.00")))
        if in_flight > 0 and money(amount) >= limit:
            raise ValueError(
                f'A ${in_flight} collection is still processing. '
                'Wait for it to settle or return before recording a payoff receipt.'
            )
        if money(amount) <= limit:
            return
        raise ValueError(f'Amount exceeds the payoff of ${payoff}; the customer would be overpaid.')

    @staticmethod
    def _trim_scheduled_payments_to_balance(loan: Loan, *, statuses=('scheduled',), target=None) -> None:
        """Drop or shrink remaining installment rows so they match remaining balance."""
        money = LoanService.money
        target = money(loan.balance or Decimal('0.00')) if target is None else money(target)
        scheduled = list(
            loan.payments.filter(status__in=statuses).exclude(LoanService.deferral_fee_filter()).order_by(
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
            loan.payments.filter(status=status).exclude(LoanService.deferral_fee_filter())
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
        if target == 0:
            # Keep charge evidence instead of deleting its schedule rows.
            # Do not cancel processor attempts already in flight.
            loan.payments.filter(status__in=('scheduled', 'unscheduled')).exclude(LoanService.deferral_fee_filter()).update(status='cancelled')
            return
        if loan.status == 'stopped' or loan.collection_mode == 'interac':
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
                        ).exclude(LoanService.deferral_fee_filter())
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
            LoanService.repack_open_installments(loan)
            return
        # Pending rows (collection in flight) still count toward the balance;
        # ignoring them re-added that installment to the end of the schedule.
        current = money(
            sum(
                (
                    money(row.amount or Decimal('0.00'))
                    for row in loan.payments.filter(status__in=('scheduled', 'pending')).exclude(LoanService.deferral_fee_filter())
                ),
                Decimal('0.00'),
            )
        )
        extra = money(current - target)
        if extra > 0:
            pending = money(
                sum(
                    (
                        money(row.amount or Decimal('0.00'))
                        for row in loan.payments.filter(status='pending').exclude(LoanService.deferral_fee_filter())
                    ),
                    Decimal('0.00'),
                )
            )
            LoanService._trim_scheduled_payments_to_balance(loan, target=money(target - pending))
        elif extra < 0:
            LoanService._expand_scheduled_payments_by_amount(loan, money(-extra))
        LoanService.repack_open_installments(loan)

    @staticmethod
    def interest_bearing_balance(loan: Loan, as_of_date=None) -> Decimal:
        """Cash principal plus financed brokerage still allowed to earn interest.

        Accrued interest and NSF or other added fees are payable, but they are
        not part of this balance.
        """
        money = LoanService.money
        breakdown = LoanService.daily_payoff_breakdown(loan, as_of_date=as_of_date)
        if breakdown.get('daily_payoff_available'):
            return money(
                Decimal(breakdown['remaining_cash_principal'])
                + Decimal(breakdown['remaining_financed_brokerage'])
            )
        principal = money(loan.principal or Decimal('0.00'))
        brokerage_rate = loan.pricing_brokerage_percent
        if brokerage_rate is None:
            brokerage_rate = getattr(loan.formula, 'brokerage_percent', Decimal('0.00'))
        brokerage = money(principal * (brokerage_rate or Decimal('0.00')) / Decimal('100'))
        return money(principal + brokerage)

    @staticmethod
    def regular_installment_amount(loan: Loan) -> Decimal:
        """Most common real installment, ignoring fee buckets and tiny one-off rows."""
        money = LoanService.money
        amounts = []
        for payment in loan.payments.exclude(status='cancelled'):
            if LoanService.is_deferral_fee_payment(payment):
                continue
            if LoanService.is_non_installment_fee_payment(payment):
                continue
            amount = money(payment.amount or Decimal('0.00'))
            if amount > 0:
                amounts.append(amount)
        if not amounts:
            return Decimal('0.00')
        counts = Counter(amounts)
        return max(counts, key=lambda amount: (counts[amount], amount))

    @staticmethod
    def repack_open_installments(loan: Loan) -> None:
        """Make open rows the regular installment, with only the last one different.

        NSF fee and extension-interest rows stay in the total, but they are not
        left as a small stub followed by separate fee buckets. Deferral fees and
        installments already above the regular amount are left alone.
        """
        money = LoanService.money
        if not loan.payments.exclude(status='cancelled').filter(
            models.Q(notes__startswith=LoanService.COLLECTION_FAILURE_FEE_NOTE)
            | models.Q(notes__startswith=LoanService.COLLECTION_FAILURE_RECOVERY_NOTE)
            | models.Q(notes__startswith=LoanService.COLLECTION_FAILURE_INTEREST_NOTE)
        ).exists():
            return
        cap = LoanService.regular_installment_amount(loan)
        if cap <= 0:
            return
        rows = list(
            loan.payments.filter(status__in=('scheduled', 'unscheduled'))
            .order_by('scheduled_date', 'created_at', 'id')
        )
        pool = []
        for row in rows:
            if LoanService.is_deferral_fee_payment(row):
                continue
            amount = money(row.amount or Decimal('0.00'))
            failure_row = LoanService.is_non_installment_fee_payment(row)
            if not failure_row and amount > cap:
                continue
            pool.append(row)
        if len(pool) <= 1:
            return
        total = money(sum((money(row.amount or Decimal('0.00')) for row in pool), Decimal('0.00')))
        if total <= 0:
            return
        amounts = []
        remaining = total
        while remaining > cap:
            amounts.append(cap)
            remaining = money(remaining - cap)
        amounts.append(remaining)
        current = [money(row.amount or Decimal('0.00')) for row in pool]
        if current == amounts:
            return

        def failure_note(row):
            return (row.notes or '').strip()

        while len(pool) > len(amounts):
            drop_at = None
            for index, row in enumerate(pool):
                if not failure_note(row):
                    drop_at = index
            if drop_at is None:
                drop_at = len(pool) - 1
            dropped = pool.pop(drop_at)
            note = failure_note(dropped)
            if note:
                host = pool[-1]
                for candidate in reversed(pool):
                    if failure_note(candidate):
                        host = candidate
                        break
                existing = failure_note(host)
                if note not in existing:
                    host.notes = f'{existing}\n{note}'.strip() if existing else note
                    host.save(update_fields=['notes'])
            dropped.delete()

        frequency_days = LoanService._schedule_frequency_days(loan)
        open_status = (
            'unscheduled'
            if loan.status == 'stopped' or loan.collection_mode == 'interac'
            else 'scheduled'
        )
        while len(pool) < len(amounts):
            last_date = pool[-1].scheduled_date or timezone.localdate()
            date_fields = business_calendar.payment_date_fields(
                last_date + timedelta(days=frequency_days)
            )
            created = Payment.objects.create(
                loan=loan,
                amount=amounts[len(pool)],
                type='scheduled',
                status=open_status,
                **date_fields,
            )
            pool.append(created)

        for row, amount in zip(pool, amounts):
            if money(row.amount or Decimal('0.00')) != amount:
                row.amount = amount
                row.save(update_fields=['amount'])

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
        replace_statuses = ['scheduled']
        if LoanService.open_installment_status(loan) == 'unscheduled':
            replace_statuses.append('unscheduled')
        Payment.objects.filter(loan=loan, status__in=replace_statuses).delete()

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
                interest_base=(
                    amounts['total_amount'] if LoanService.uses_initial_balance_interest(loan) else None
                ),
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
        replace_open_extras: bool = False,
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
        funded_reprice = False
        paid_total = Decimal('0.00')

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
            paid_total = loan.payments.filter(status='completed').exclude(LoanService.deferral_fee_filter()).aggregate(
                total=models.Sum('amount')
            )['total'] or Decimal('0.00')
            account = (
                LoanService.daily_payoff_breakdown(loan)
                if loan.funded_at else {}
            )
            if loan.funded_at and account.get('daily_payoff_available'):
                funded_reprice = True
                payoff_today = LoanService.money(Decimal(account['payoff_today']))
                financed_balance = LoanService.money(
                    Decimal(account['remaining_cash_principal'])
                    + Decimal(account['remaining_financed_brokerage'])
                )
                financed_balance = min(financed_balance, payoff_today)
                fixed_balance = LoanService.money(
                    max(payoff_today - financed_balance, Decimal('0.00'))
                )
                annual_rate = Decimal(account['annual_rate_percent'])

                def projected_balance(payment_count):
                    financed_total = LoanService.calculate_schedule_total(
                        principal_balance=financed_balance,
                        annual_rate_percent=annual_rate,
                        start_date=start_date,
                        num_payments=payment_count,
                        frequency_days=frequency_days,
                        interest_base=LoanService.flat_interest_base(loan),
                    )
                    return LoanService.money(financed_total + fixed_balance)

                if calculation_mode == 'number_of_payments':
                    if number_of_payments is None:
                        raise ValueError('Number of payments is required.')
                    num_payments = int(number_of_payments)
                    if num_payments < 1 or num_payments > max_payments:
                        raise ValueError(
                            f'Number of payments must be between 1 and {max_payments}.'
                        )
                    balance_due = projected_balance(num_payments)
                    payment_amount = LoanService.money(balance_due / Decimal(num_payments))
                else:
                    if payment_amount is None:
                        raise ValueError('Payment amount is required.')
                    payment_amount = LoanService.money(payment_amount)
                    if payment_amount <= 0:
                        raise ValueError('Payment amount must be greater than zero.')
                    for candidate_count in range(1, max_payments + 1):
                        candidate_balance = projected_balance(candidate_count)
                        if payment_amount * Decimal(candidate_count) >= candidate_balance:
                            num_payments = candidate_count
                            balance_due = candidate_balance
                            break
                    if num_payments is None or balance_due is None:
                        minimum_payment = LoanService.money(
                            projected_balance(max_payments) / Decimal(max_payments)
                        )
                        raise ValueError(
                            f'Payment amount is too low for this schedule. '
                            f'Use at least ${minimum_payment}.'
                        )
                total_amount = LoanService.money(paid_total + balance_due)
            else:
                formula = LoanService.get_formula_for_amount(principal) or loan.formula
                if formula:
                    # Reprice at the loan's own terms, as the daily calculator does.
                    amounts = LoanService.calculate_from_pricing(
                        principal, LoanService.loan_brokerage_percent(loan, formula)
                    )
                    priced_principal = amounts['total_amount']
                    annual_rate = LoanService.loan_annual_rate(loan, formula)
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
                    total_amount = LoanService.calculate_schedule_total(
                        principal_balance=priced_principal,
                        annual_rate_percent=annual_rate,
                        start_date=start_date,
                        num_payments=num_payments,
                        frequency_days=frequency_days,
                        interest_base=LoanService.flat_interest_base(loan),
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
                            interest_base=LoanService.flat_interest_base(loan),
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
                                    interest_base=LoanService.flat_interest_base(loan),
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
        if replace_open_extras:
            # Resume EFT replaces every open row, including an NSF fee row,
            # with the amount the agent just chose. The fee stays in the balance.
            LoanService._remember_open_collection_failure_charges(loan)
        else:
            for payment in loan.payments.filter(status__in=['scheduled', 'unscheduled']):
                if LoanService.is_collection_failure_extra_payment(payment):
                    locked_extra_sum += money(payment.amount or Decimal('0.00'))
        locked_extra_sum = money(locked_extra_sum)
        keep_ids = LoanService._permanent_schedule_keep_ids(
            loan,
            include_open_extras=not replace_open_extras,
        )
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
            if funded_reprice:
                loan.fee = money(max(total_amount - principal, Decimal('0.00')))
                loan.total_amount = money(total_amount)
                loan.balance = money(balance_due)
            else:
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

        if user is not None and loan.funded_at and loan.status in ('active', 'defaulted'):
            loan.collections_arrangement_started_at = timezone.now()
            loan.save(update_fields=['collections_arrangement_started_at', 'updated_at'])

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
            loan.payments.filter(status='completed').exclude(LoanService.deferral_fee_filter()).order_by(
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
            (money(p.amount or Decimal('0.00')) for p in protected if not LoanService.is_deferral_fee_payment(p)),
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
                amounts = LoanService.calculate_from_pricing(
                    principal, LoanService.loan_brokerage_percent(loan, formula)
                )
                priced_principal = amounts['total_amount']
                annual_rate = LoanService.loan_annual_rate(loan, formula)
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
                    interest_base=LoanService.flat_interest_base(loan),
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
                        interest_base=LoanService.flat_interest_base(loan),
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
                status=LoanService.open_installment_status(loan),
                **date_fields,
            )
            payments.append(payment)

        return payments

    @staticmethod
    def rebalance_open_schedule_to_total(loan: Loan, *, protect_payment_id=None) -> str | None:
        """Keep open installments aligned with loan.total_amount after a manual edit.

        Raising one payment shrinks later scheduled installments so the schedule
        does not run past the balance. Lowering one payment puts the difference
        on the last later installment. If that payment is already the last one,
        the difference is scheduled as a new installment. Pending collections
        and fee rows are left as they are.
        """
        money = LoanService.money
        payments = list(
            loan.payments.exclude(status='cancelled').order_by(
                'scheduled_date', 'created_at', 'id'
            )
        )
        completed_sum = sum(
            (money(p.amount or Decimal('0.00')) for p in payments if p.status == 'completed' and not LoanService.is_deferral_fee_payment(p)),
            Decimal('0.00'),
        )
        target_open = money((loan.total_amount or Decimal('0.00')) - completed_sum)
        if target_open < 0:
            target_open = Decimal('0.00')

        open_statuses = ['scheduled', 'pending']
        if LoanService.open_installment_status(loan) == 'unscheduled':
            open_statuses.append('unscheduled')
        open_payments = [
            p for p in payments if p.status in open_statuses and not LoanService.is_deferral_fee_payment(p)
        ]
        open_sum = sum(
            (money(p.amount or Decimal('0.00')) for p in open_payments),
            Decimal('0.00'),
        )
        delta = money(open_sum - target_open)
        if delta == 0:
            return None

        if delta > 0:
            for payment in reversed(open_payments):
                if delta <= 0:
                    break
                if protect_payment_id and payment.id == protect_payment_id:
                    continue
                if payment.status not in ('scheduled', 'unscheduled'):
                    continue
                if payment.status == 'unscheduled' and 'unscheduled' not in open_statuses:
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
            return None

        shortfall = money(-delta)
        edited_index = None
        if protect_payment_id:
            for index, payment in enumerate(open_payments):
                if payment.id == protect_payment_id:
                    edited_index = index
                    break
        host = None
        for index, payment in reversed(list(enumerate(open_payments))):
            if edited_index is not None and index <= edited_index:
                continue
            if payment.status not in ('scheduled', 'unscheduled'):
                continue
            if payment.status == 'unscheduled' and 'unscheduled' not in open_statuses:
                continue
            if LoanService.is_non_installment_fee_payment(payment):
                continue
            host = payment
            break
        if host is not None:
            host.amount = money((host.amount or Decimal('0.00')) + shortfall)
            host.save(update_fields=['amount'])
            return f'remaining ${shortfall} added to the last installment'

        anchor = None
        for payment in reversed(payments):
            if payment.scheduled_date:
                anchor = payment.scheduled_date
                break
        frequency_days = LoanService._schedule_frequency_days(loan)
        start = timezone.localdate()
        if anchor is not None:
            start = anchor + timedelta(days=frequency_days)
            if start < timezone.localdate():
                start = timezone.localdate()
        Payment.objects.create(
            loan=loan,
            amount=shortfall,
            type='scheduled',
            status=LoanService.open_installment_status(loan),
            **business_calendar.payment_date_fields(start),
        )
        return f'remaining ${shortfall} scheduled as a new installment'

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
        editable_statuses = ['scheduled']
        if LoanService.open_installment_status(payment.loan) == 'unscheduled':
            editable_statuses.append('unscheduled')
        if payment.status not in editable_statuses:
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

        if LoanService.is_deferral_fee_payment(payment):
            raise ValueError('Deferral fees cannot be edited as loan installments.')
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
            # Saving the amount again still has to place a remainder left by
            # an earlier edit. A date-only save does not send an amount.
            amount_changed = True

        if update_fields:
            payment._suppress_payment_activity = True
            payment.save(update_fields=list(dict.fromkeys(update_fields)))

        placed = None
        if amount_changed:
            placed = LoanService.rebalance_open_schedule_to_total(
                loan,
                protect_payment_id=payment.id,
            )
            payment.refresh_from_db()

        if not update_fields and not placed:
            return payment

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
        if placed:
            changes.append(placed)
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
    # Part of an original installment that carries NSF fee + extension interest.
    # Recorded so a rebuild can take it back out instead of filling it twice.
    NSF_FILL_NOTE = 'NSF fill: $'
    NSF_FILL_RE = re.compile(r'^NSF fill: \$(\d+(?:\.\d+)?) for collection \S+$')

    @staticmethod
    def recorded_nsf_fill(payment: Payment) -> Decimal:
        total = Decimal('0.00')
        for line in (payment.notes or '').splitlines():
            match = LoanService.NSF_FILL_RE.match(line.strip())
            if match:
                total += Decimal(match.group(1))
        return LoanService.money(total)

    @staticmethod
    def _without_nsf_fill_notes(notes: str) -> str:
        return '\n'.join(
            line for line in (notes or '').splitlines()
            if not LoanService.NSF_FILL_RE.match(line.strip())
        ).strip()

    @staticmethod
    def _record_nsf_fill(payment: Payment, addition: Decimal, collection_id: str) -> None:
        line = f'{LoanService.NSF_FILL_NOTE}{LoanService.money(addition)} for collection {collection_id}'
        payment.notes = f'{(payment.notes or "").strip()}\n{line}'.strip()

    @staticmethod
    def deferral_fee_filter():
        return models.Q(amount=LoanService.DEFERRAL_FEE_AMOUNT, notes__startswith='Deferral fee')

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
    def _permanent_schedule_keep_ids(loan: Loan, *, include_open_extras: bool = True) -> set:
        keep = set()
        for payment in loan.payments.exclude(status='cancelled'):
            if LoanService.is_deferral_fee_payment(payment) or payment.status in ('failed', 'nsf'):
                keep.add(payment.id)
            elif include_open_extras and LoanService.is_collection_failure_extra_payment(payment):
                keep.add(payment.id)
        return keep

    @staticmethod
    def _remember_open_collection_failure_charges(loan: Loan) -> None:
        """Keep an already-applied NSF fee on the loan when its schedule row is replaced.

        The fee is already inside the balance. Recording the charge stops a later
        heal from adding that $50 again after Resume EFT deletes the open row.
        """
        from .models import LoanCharge

        open_rows = loan.payments.filter(status__in=('scheduled', 'unscheduled'))
        for payment in open_rows:
            if not LoanService.is_collection_failure_extra_payment(payment):
                continue
            fee = LoanService.collection_failure_nsf_fee_amount(payment)
            if fee <= 0 and LoanService.is_collection_failure_fee_payment(payment):
                fee = LoanService.money(LoanService.collection_failure_fee_amount(loan))
            if fee <= 0:
                continue
            for collection_id in LoanService._collection_failure_ids_from_payment(payment):
                collection = loan.collection_payments.filter(pk=collection_id).first()
                if collection is None:
                    continue
                if collection.returned_at:
                    effective_date = timezone.localtime(collection.returned_at).date()
                else:
                    effective_date = payment.scheduled_date or timezone.localdate()
                LoanCharge.objects.get_or_create(
                    loan=loan,
                    source_key=f'fee:{collection_id}',
                    defaults={
                        'kind': 'nsf',
                        'amount': fee,
                        'effective_date': effective_date,
                        'collection': collection,
                        'description': collection.failure_reason or 'NSF fee',
                    },
                )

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
    def recorded_collection_failure_charges(loan: Loan) -> list[dict]:
        """Read posted charge metadata once per failure, even across split buckets.

        Recovery installments repeat these notes; their amounts are collection
        instructions and must not be counted as new charges.
        """
        charges = {}
        for payment in loan.payments.exclude(status='cancelled').order_by('created_at', 'id'):
            current_id = None
            for line in (payment.notes or '').splitlines():
                match = LoanService.COLLECTION_FAILURE_ID_RE.fullmatch(line.strip())
                if match:
                    current_id = match.group(1)
                    charges.setdefault(current_id, {
                        'collection_id': current_id, 'payment_id': None,
                        'nsf_fee': Decimal('0.00'), 'extension_interest': Decimal('0.00'),
                    })
                elif current_id:
                    for prefix, field in (('NSF fee: $', 'nsf_fee'),
                                          ('Extension interest: $', 'extension_interest')):
                        if line.startswith(prefix):
                            try:
                                value = Decimal(line[len(prefix):])
                                if value.is_finite() and value >= 0:
                                    charges[current_id][field] = LoanService.money(value)
                            except ArithmeticError:
                                pass
        for charge in loan.charges.filter(kind='nsf', collection__isnull=False):
            key = str(charge.collection_id)
            item = charges.setdefault(key, {
                'collection_id': key, 'payment_id': None,
                'nsf_fee': charge.amount, 'extension_interest': Decimal('0.00'),
            })
            item['nsf_fee'] = charge.amount
        for collection in loan.collection_payments.filter(id__in=charges):
            charges[str(collection.id)]['payment_id'] = (
                str(collection.payment_id) if collection.payment_id else None
            )
        return list(charges.values())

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
            if payment.status in ('scheduled', 'unscheduled')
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
            if payment.status not in ('scheduled', 'unscheduled'):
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
        fill_collection = (LoanService.COLLECTION_FAILURE_ID_RE.search(failure_note or '') or [None, 'unknown'])[1]
        for payment, new_amount, addition in original_updates:
            payment.amount = new_amount
            LoanService._record_nsf_fill(payment, addition, fill_collection)
            payment.save(update_fields=['amount', 'notes'])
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
        recovery_payments = [
            payment
            for payment in generated_payments
            if LoanService.is_collection_failure_recovery_payment(payment)
        ]
        has_duplicate_recovery_dates = len(
            {payment.scheduled_date for payment in recovery_payments}
        ) < len(recovery_payments)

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
            if collection.payment and LoanService.is_deferral_fee_payment(collection.payment):
                continue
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
            and not has_duplicate_recovery_dates
            and not has_over_cap_fee_bucket
            and not has_missing_generated_rows
            and not has_underfilled_original
        ):
            if not dry_run:
                LoanService.repack_open_installments(loan)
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
        extra_entries = []
        bucket_amount = Decimal('0.00')
        current_bucket_date = bucket_date
        bucket_notes: list[str] = []
        bearing = LoanService.interest_bearing_balance(loan)
        original_amounts_before = {
            payment.id: payment.amount
            for payment in non_generated_payments
        }
        original_notes_before = {
            payment.id: payment.notes
            for payment in non_generated_payments
        }
        original_amount_updates = {}
        # Re-plan earlier NSF fills from each installment's own amount; filling
        # an already-filled amount again collected the fee twice.
        for payment in non_generated_payments:
            filled = LoanService.recorded_nsf_fill(payment)
            if filled > 0:
                payment.amount = money(max((payment.amount or Decimal('0.00')) - filled, Decimal('0.00')))
                payment.notes = LoanService._without_nsf_fill_notes(payment.notes)
                original_amount_updates[payment.id] = payment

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
            if collection.payment and LoanService.is_deferral_fee_payment(collection.payment):
                continue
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
                recovery_date = recovery_date + timedelta(days=frequency_days)

            stored_interest = collection_id in interest_by_collection_id
            if stored_interest:
                interest = money(interest_by_collection_id[collection_id])
            else:
                interest = LoanService._period_interest_for_balance(
                    loan,
                    outstanding=bearing,
                    days=frequency_days * 2,
                )
            nsf_fee_amount = LoanService.collection_failure_fee_amount(loan)
            extra = money(nsf_fee_amount + interest)
            remaining, fill_updates = LoanService._collection_failure_original_fill_plan(
                non_generated_payments,
                amount=extra,
                cap=cap,
            )
            for payment, new_amount, addition in fill_updates:
                payment.amount = new_amount
                LoanService._record_nsf_fill(payment, addition, collection_id)
                original_amount_updates[payment.id] = payment
            note = (
                f'Collection failure id: {collection_id}\n'
                f'Reason: {reason}\n'
                f'NSF fee: ${nsf_fee_amount}\n'
                f'Extension interest: ${interest}'
            )
            extra_entries.append((remaining, note))

        current_bucket_date = recovery_date
        for remaining, note in extra_entries:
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
                if payment.status == 'completed' and not LoanService.is_deferral_fee_payment(payment)
            ),
            Decimal('0.00'),
        )
        open_original_sum = sum(
            (
                money(payment.amount or Decimal('0.00'))
                for payment in non_generated_payments
                if payment.status not in ('completed', 'cancelled', 'failed', 'nsf') and not LoanService.is_deferral_fee_payment(payment)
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
                payment.notes = original_notes_before[payment.id]
            if not dry_run:
                LoanService.repack_open_installments(loan)
            return plan

        for payment in original_amount_updates.values():
            payment.save(update_fields=['amount', 'notes'])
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
        if loan.status == 'stopped' or loan.collection_mode == 'interac':
            loan.unschedule_remaining_payments()
        LoanService.repack_open_installments(loan)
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
        if LoanService.uses_initial_balance_interest(loan):
            # Flat-interest loans: the true-up adds X-based interest for the
            # days the schedule actually grows by, so nothing is estimated here.
            return Decimal('0.00')

        money = LoanService.money
        formula = getattr(loan, 'formula', None)
        # Same rate and base as the daily-interest calculator: the loan's own
        # pricing (falling back to its formula) on cash principal + brokerage.
        annual_rate = LoanService.loan_annual_rate(loan)
        if annual_rate > 0:
            outstanding = LoanService.interest_bearing_balance(loan)
            if outstanding <= 0:
                return Decimal('0.00')
            daily_rate = annual_rate / Decimal('100') / Decimal('365')
            return money(outstanding * daily_rate * Decimal(frequency_days))

        principal = loan.principal or Decimal('0.00')
        brokerage_percent = loan.pricing_brokerage_percent
        if brokerage_percent is None:
            brokerage_percent = getattr(formula, 'brokerage_percent', None) or Decimal('0.00')
        # Brokerage is a financed fee, never interest.
        brokerage = money(principal * brokerage_percent / Decimal('100')) if principal else Decimal('0.00')

        deferral_fee_total = Decimal('0.00')
        for payment in loan.payments.all():
            if LoanService.is_non_installment_fee_payment(payment) and not LoanService.is_deferral_fee_payment(payment):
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
    def flat_interest_base(loan: Loan):
        """X for flat-interest loans; None keeps the legacy remaining-balance estimate."""
        return LoanService.initial_interest_base(loan) if LoanService.uses_initial_balance_interest(loan) else None

    @staticmethod
    def uses_initial_balance_interest(loan: Loan) -> bool:
        return getattr(loan, 'interest_method', None) == Loan.INTEREST_INITIAL_BALANCE

    @staticmethod
    def initial_interest_base(loan: Loan) -> Decimal:
        """X: principal plus the financed brokerage it was priced with."""
        money = LoanService.money
        principal = loan.principal or Decimal('0.00')
        return money(principal + money(principal * LoanService.loan_brokerage_percent(loan) / Decimal('100')))

    @staticmethod
    def loan_annual_rate(loan: Loan, formula=None) -> Decimal:
        """Annual interest % the loan was priced at (formula rate only as fallback)."""
        if loan.pricing_interest_percent is not None:
            return loan.pricing_interest_percent
        formula = formula or getattr(loan, 'formula', None)
        return (getattr(formula, 'annual_interest_rate', None) or Decimal('0.00')) if formula else Decimal('0.00')

    @staticmethod
    def loan_brokerage_percent(loan: Loan, formula=None) -> Decimal:
        if loan.pricing_brokerage_percent is not None:
            return loan.pricing_brokerage_percent
        formula = formula or getattr(loan, 'formula', None)
        return getattr(formula, 'brokerage_percent', None) or Decimal('0.00')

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
        annual_rate = LoanService.loan_annual_rate(loan)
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
        loan totals; the separate fee never enters the loan balance.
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
        if payment.status != 'scheduled':
            raise ValueError('Only scheduled installments can be deferred.')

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
        total_delta = extra_interest

        # Include the selected installment: deferring the last row must also extend it.
        last_date = max(
            (row.scheduled_date for row in loan.payments.exclude(status='cancelled')
             if not LoanService.is_non_installment_fee_payment(row)),
            default=previous_date,
        )
        end_unadjusted = max(last_date, previous_date) + timedelta(days=frequency_days)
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
        from .models import LoanCharge
        LoanCharge.objects.get_or_create(
            loan=loan, source_key=f'deferral:{fee_payment.id}',
            defaults={'kind': 'administrative', 'amount': fee_amount,
                      'effective_date': timezone.localdate(), 'payment': fee_payment,
                      'description': 'Payment deferral fee'},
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
        if failed_payment and LoanService.is_deferral_fee_payment(failed_payment):
            return None
        fee_amount = LoanService.collection_failure_fee_amount(loan)
        collection_id = str(collection.id)

        existing_fee = loan.payments.filter(
            notes__startswith=LoanService.COLLECTION_FAILURE_FEE_NOTE,
            notes__contains=f'Collection failure id: {collection_id}',
        ).order_by('scheduled_date', 'created_at', 'id').first()
        from .models import LoanCharge
        if collection.returned_at:
            historical_fee = next((charge['nsf_fee'] for charge in
                                   LoanService.recorded_collection_failure_charges(loan)
                                   if charge['collection_id'] == collection_id), fee_amount)
            LoanCharge.objects.get_or_create(
                loan=loan, source_key=f'fee:{collection.id}',
                defaults={
                    'kind': 'nsf', 'amount': historical_fee,
                    'effective_date': timezone.localtime(collection.returned_at).date(),
                    'collection': collection,
                    'description': reason or collection.failure_reason or 'NSF fee',
                },
            )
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

        from .collection_policy import arrangement_cutoff, should_enter_collections, should_stop_collections

        failure_reason = reason or collection.failure_reason
        cutoff = arrangement_cutoff(loan)
        historical_attempt = cutoff is not None and collection.initiated_at <= cutoff
        if historical_attempt:
            # Keep the returned funds/fees, but do not undo a later agreement.
            return fee_payment
        if loan.status == 'stopped' or should_stop_collections(loan, failure_reason):
            loan.mark_stopped(notes=f'Collections stopped: {failure_reason or "missed collections"}')
        elif loan.status == 'active' and should_enter_collections(loan, failure_reason):
            loan.mark_defaulted(notes=f'In collections: {failure_reason or "missed payment"}')

        # Rebuild all generated NSF recovery/fee rows together so multiple
        # missed payments append sequentially instead of sharing the same date.
        LoanService.rebuild_collection_failure_schedule(loan, dry_run=False)
        return (
            loan.payments.filter(
                notes__startswith=LoanService.COLLECTION_FAILURE_FEE_NOTE,
                notes__contains=f'Collection failure id: {collection_id}',
            )
            .order_by('scheduled_date', 'created_at', 'id')
            .last()
            or fee_payment
        )

    @staticmethod
    def _applied_collection_failure_ids(loan: Loan) -> set[str]:
        ids = set()
        for payment in LoanService.collection_fee_history_payments(loan):
            ids.update(LoanService._collection_failure_ids_from_payment(payment))
        return ids

    @staticmethod
    def _applied_collection_failure_fee_ids(loan: Loan) -> set[str]:
        """Collection ids that already have an NSF extra row, not just recovery."""
        ids = {str(value) for value in loan.charges.filter(kind='nsf', collection__isnull=False)
               .values_list('collection_id', flat=True)}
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
        if loan.status == 'paid_off':
            return False
        fee_ids = LoanService._applied_collection_failure_fee_ids(loan)
        for collection in loan.collection_payments.all():
            if collection.payment and LoanService.is_deferral_fee_payment(collection.payment):
                continue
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
            if LoanService.is_deferral_fee_payment(payment):
                continue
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
            if loan.status == 'paid_off':
                continue
            try:
                if not LoanService.loan_needs_collection_failure_fee_heal(loan):
                    LoanService.repack_open_installments(loan)
                    continue
                if LoanService.apply_missing_collection_failure_fees(
                    loan,
                    create_missing_collections=True,
                ):
                    healed += 1
                else:
                    LoanService.repack_open_installments(loan)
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
        ).exclude(LoanService.deferral_fee_filter()).order_by('scheduled_date', 'created_at', 'id'):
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
        ).exclude(LoanService.deferral_fee_filter()).order_by('scheduled_date', 'created_at', 'id'):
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
            if collection.payment and LoanService.is_deferral_fee_payment(collection.payment):
                continue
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
        # A deferral fee is a separate receipt, never a loan repayment.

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
