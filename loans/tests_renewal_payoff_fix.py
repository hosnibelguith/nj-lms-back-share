"""Renewals funded without the old loan's payoff get it recorded once, and it can be undone."""
from datetime import timedelta
from decimal import Decimal as D

from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from . import tests_flat_interest as fixtures
from .models import CollectionPayment, FundedPayment, Loan
from .renewal import settlement_amount
from .renewal_payoff_fix import NOTE_PREFIX, apply_plan, candidates, plan, restore


@override_settings(SANDBOX_MODE=True)
class RenewalPayoffFixTests(TestCase):
    setUp = fixtures.FlatInterestScheduleTests.setUp
    make_loan = fixtures.FlatInterestScheduleTests.make_loan

    def broken_renewal(self, in_flight=True):
        previous = self.make_loan(method=Loan.INTEREST_REMAINING_BALANCE, funded_days_ago=10)
        Loan.objects.filter(pk=previous.pk).update(pricing_interest_percent=D('29.00'))
        previous.refresh_from_db()
        first = previous.payments.order_by('scheduled_date').first()
        if in_flight:
            first.status = 'pending'
            first.save(update_fields=['status'])
            CollectionPayment.objects.create(loan=previous, payment=first, amount=first.amount, status='processing',
                                             initiated_at=timezone.now() - timedelta(hours=2))
        withheld = settlement_amount(previous)
        renewal = Loan.objects.create(
            customer=self.customer, formula=self.formula, principal=withheld + D('300.00'), fee=D('0'), total_amount=withheld + D('300.00'),
            balance=withheld + D('300.00'), status='active', is_active=True, previous_loan=previous, funded_at=timezone.now())
        FundedPayment.objects.create(loan=renewal, amount=D('300.00'), method='eft', status='completed',
                                     reference='T', completed_at=timezone.now())
        return previous, renewal, withheld, first

    def apply(self, renewal, planned):
        with transaction.atomic():
            return apply_plan(renewal, planned)

    def test_preview_changes_nothing_and_reports_the_amounts(self):
        previous, renewal, withheld, first = self.broken_renewal()
        before = (previous.status, previous.balance, previous.payments.count())
        planned = plan(renewal)
        previous.refresh_from_db()
        self.assertEqual(planned['outcome'], 'ready', planned.get('reason'))
        self.assertEqual(planned['summary']['withheld_from_customer'], str(withheld))
        self.assertEqual(planned['summary']['to_record_on_old_loan'], str(withheld - first.amount))
        self.assertEqual(before, (previous.status, previous.balance, previous.payments.count()))

    def test_apply_records_the_payoff_minus_the_payment_in_flight_and_stops_debits(self):
        previous, renewal, withheld, first = self.broken_renewal()
        self.apply(renewal, plan(renewal))
        previous.refresh_from_db()
        renewal.refresh_from_db()
        recorded = previous.payments.get(type='manual', status='completed')
        self.assertEqual(recorded.amount, withheld - first.amount)
        self.assertTrue(recorded.notes.startswith(f'{NOTE_PREFIX} {renewal.id}'))
        self.assertEqual(previous.status, 'refinanced')
        self.assertFalse(previous.is_active)
        self.assertEqual(renewal.renewal_payoff_amount, withheld)
        first.refresh_from_db()
        self.assertEqual(first.status, 'pending')

    def test_the_recorded_amount_never_exceeds_the_payoff_today_minus_the_payment_in_flight(self):
        previous, renewal, withheld, first = self.broken_renewal()
        FundedPayment.objects.filter(loan=renewal).update(amount=D('250.00'))
        planned = plan(renewal)
        self.assertEqual(planned['summary']['to_record_on_old_loan'], str(withheld - first.amount))
        self.assertEqual(planned['summary']['withheld_above_payoff'], str(renewal.principal - D('250.00') - withheld))
        self.apply(renewal, planned)
        previous.refresh_from_db()
        self.assertEqual(previous.status, 'refinanced')

    def test_a_second_run_does_nothing(self):
        previous, renewal, _, _ = self.broken_renewal()
        self.apply(renewal, plan(renewal))
        self.assertEqual(list(candidates()), [])
        self.assertEqual(plan(renewal)['outcome'], 'skipped')

    def test_restore_returns_the_old_loan_to_active_without_the_payment(self):
        previous, renewal, _, _ = self.broken_renewal()
        planned = plan(renewal)
        balance_before = previous.balance
        planned['applied'] = self.apply(renewal, planned)
        with transaction.atomic():
            restore(renewal, planned)
        previous.refresh_from_db()
        renewal.refresh_from_db()
        self.assertEqual(previous.balance, balance_before)
        self.assertEqual(previous.status, 'active')
        self.assertTrue(previous.is_active)
        self.assertIsNone(renewal.renewal_payoff_amount)
        self.assertFalse(previous.payments.filter(type='manual', status='completed').exists())

    def test_a_changed_old_loan_after_the_preview_is_rejected(self):
        previous, renewal, _, first = self.broken_renewal()
        planned = plan(renewal)
        previous.payments.exclude(pk=first.pk).update(amount=D('1.00'))
        with self.assertRaises(ValueError):
            self.apply(renewal, planned)

    def test_old_loans_that_are_not_active_are_not_candidates(self):
        previous, renewal, _, _ = self.broken_renewal()
        Loan.objects.filter(pk=previous.pk).update(status='paid_off')
        self.assertEqual(list(candidates()), [])


@override_settings(SANDBOX_MODE=True)
class RenewalFundingPreflightTests(TestCase):
    setUp = fixtures.FlatInterestScheduleTests.setUp
    make_loan = fixtures.FlatInterestScheduleTests.make_loan

    def unfunded_renewal(self):
        from .services import LoanService
        previous = self.make_loan(method=Loan.INTEREST_REMAINING_BALANCE, funded_days_ago=10)
        Loan.objects.filter(pk=previous.pk).update(pricing_interest_percent=D('29.00'))
        previous.refresh_from_db()
        renewal = Loan.objects.create(
            customer=self.customer, formula=self.formula, principal=settlement_amount(previous) + D('300.00'), fee=D('0'),
            total_amount=D('900.00'), balance=D('900.00'), status='pending_funding', is_active=False, previous_loan=previous)
        return LoanService, previous, renewal

    def test_the_check_passes_without_changing_either_loan(self):
        service, previous, renewal = self.unfunded_renewal()
        before = (previous.status, previous.balance, previous.payments.count())
        service.assert_early_renewal_payoff_recordable(renewal)
        previous.refresh_from_db()
        renewal.refresh_from_db()
        self.assertEqual(before, (previous.status, previous.balance, previous.payments.count()))
        self.assertIsNone(renewal.renewal_payoff_amount)

    def test_funding_is_refused_when_the_payoff_cannot_be_recorded(self):
        from unittest import mock
        service, previous, renewal = self.unfunded_renewal()
        with mock.patch.object(service, 'record_payment', side_effect=ValueError('payoff mismatch')):
            with self.assertRaisesMessage(ValueError, 'funding was not sent'):
                service.assert_early_renewal_payoff_recordable(renewal)
