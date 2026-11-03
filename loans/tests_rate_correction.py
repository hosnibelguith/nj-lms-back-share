"""Older loans labelled 35% record 29%; nothing but the rate changes, and a payoff never goes up."""
from decimal import Decimal as D

from django.db import transaction
from django.test import TestCase, override_settings

from . import tests_flat_interest as fixtures
from .models import Loan, Payment
from .rate_correction import apply_plan, plan
from .services import LoanService


@override_settings(SANDBOX_MODE=True)
class RateCorrectionTests(TestCase):
    setUp = fixtures.FlatInterestScheduleTests.setUp
    make_loan = fixtures.FlatInterestScheduleTests.make_loan

    def legacy_loan(self):
        loan = self.make_loan(method=Loan.INTEREST_REMAINING_BALANCE, funded_days_ago=10)
        self.assertEqual(loan.pricing_interest_percent, D('35.00'))
        return loan

    def apply(self, loan, planned, **kwargs):
        with transaction.atomic():
            return apply_plan(Loan.objects.select_for_update().get(pk=loan.pk), planned, **kwargs)

    def rows(self, loan):
        return [(p.pk, p.amount, p.status) for p in loan.payments.order_by('scheduled_date', 'created_at')]

    def test_apply_changes_only_the_recorded_rate_and_lowers_the_payoff(self):
        loan = self.legacy_loan()
        rows, total, balance = self.rows(loan), loan.total_amount, loan.balance
        planned = plan(loan)
        self.assertEqual(planned['outcome'], 'ready')
        self.assertGreater(D(planned['summary']['payoff_drops_by']), 0)
        self.apply(loan, planned)
        loan.refresh_from_db()
        self.assertEqual(loan.pricing_interest_percent, D('29.00'))
        self.assertEqual((loan.total_amount, loan.balance), (total, balance))
        self.assertEqual(rows, self.rows(loan))
        quote = LoanService.daily_payoff_breakdown(loan, check_stored_balance=False)
        self.assertEqual(quote['annual_rate_percent'], '29.00')
        self.assertEqual(quote['payoff_today'], planned['summary']['payoff_at_29'])

    def test_restore_returns_the_recorded_rate(self):
        loan = self.legacy_loan()
        planned = plan(loan)
        planned['after_fingerprint'] = self.apply(loan, planned)
        self.apply(loan, planned, restore=True)
        loan.refresh_from_db()
        self.assertEqual(loan.pricing_interest_percent, D('35.00'))

    def test_preview_does_not_change_the_loan(self):
        loan = self.legacy_loan()
        plan(loan)
        loan.refresh_from_db()
        self.assertEqual(loan.pricing_interest_percent, D('35.00'))

    def test_flat_and_already_29_loans_are_skipped(self):
        flat = self.make_loan(method=Loan.INTEREST_INITIAL_BALANCE)
        self.assertEqual(plan(flat)['outcome'], 'skipped')
        legacy = self.legacy_loan()
        Loan.objects.filter(pk=legacy.pk).update(pricing_interest_percent=D('29.00'))
        legacy.refresh_from_db()
        self.assertEqual(plan(legacy)['outcome'], 'skipped')

    def test_a_changed_loan_after_the_preview_is_rejected(self):
        loan = self.legacy_loan()
        planned = plan(loan)
        Payment.objects.filter(pk=loan.payments.first().pk).update(amount=D('1.00'))
        with self.assertRaises(ValueError):
            self.apply(loan, planned)
        loan.refresh_from_db()
        self.assertEqual(loan.pricing_interest_percent, D('35.00'))
