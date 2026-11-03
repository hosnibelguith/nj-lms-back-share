"""Flat 35% loans move to decreasing 29% interest, reversibly, and never cost the customer more."""
from decimal import Decimal as D

from django.db import transaction
from django.test import TestCase, override_settings

from . import tests_flat_interest as fixtures
from .equal_installments import split_amounts
from .interest_correction import apply_plan, plan
from .models import Loan, Payment

DECREASING_TOTAL = D('883.09')  # 850 + 850 * 3.5 * 29% / 365 * 14 days


@override_settings(SANDBOX_MODE=True)
class InterestCorrectionTests(TestCase):
    setUp = fixtures.FlatInterestScheduleTests.setUp
    make_loan = fixtures.FlatInterestScheduleTests.make_loan

    def rows(self, loan):
        return list(loan.payments.order_by('scheduled_date', 'created_at'))

    def apply(self, loan, planned, **kwargs):
        with transaction.atomic():
            locked = Loan.objects.select_for_update().get(pk=loan.pk)
            return apply_plan(locked, planned, **kwargs)

    def test_preview_changes_nothing_and_reports_the_new_total(self):
        loan = self.make_loan()
        before = [(p.pk, p.amount) for p in self.rows(loan)]
        planned = plan(loan)
        self.assertEqual(planned['outcome'], 'ready')
        self.assertEqual(planned['summary']['total_before'], '918.47')
        self.assertEqual(planned['summary']['total_after'], str(DECREASING_TOTAL))
        self.assertEqual(before, [(p.pk, p.amount) for p in self.rows(loan)])

    def test_apply_switches_method_rate_total_and_divides_equally(self):
        loan = self.make_loan()
        dates = [p.scheduled_date for p in self.rows(loan)]
        self.apply(loan, plan(loan))
        loan.refresh_from_db()
        rows = self.rows(loan)
        self.assertEqual(loan.interest_method, Loan.INTEREST_REMAINING_BALANCE)
        self.assertEqual(loan.pricing_interest_percent, D('29.00'))
        self.assertEqual(loan.total_amount, DECREASING_TOTAL)
        self.assertEqual(loan.balance, DECREASING_TOTAL)
        self.assertEqual(loan.fee, DECREASING_TOTAL - D('500'))
        self.assertEqual(sum(p.amount for p in rows), DECREASING_TOTAL)
        self.assertLessEqual(max(p.amount for p in rows) - min(p.amount for p in rows), D('0.01'))
        self.assertEqual(dates, [p.scheduled_date for p in rows])
        self.assertEqual(plan(loan)['outcome'], 'skipped')

    def test_restore_returns_the_original_loan_and_schedule(self):
        loan = self.make_loan()
        original = [(p.pk, p.amount) for p in self.rows(loan)]
        planned = plan(loan)
        planned['after_fingerprint'] = self.apply(loan, planned)
        self.apply(loan, planned, restore=True)
        loan.refresh_from_db()
        self.assertEqual(loan.interest_method, Loan.INTEREST_INITIAL_BALANCE)
        self.assertEqual(loan.pricing_interest_percent, D('35.00'))
        self.assertEqual(loan.total_amount, D('918.47'))
        self.assertEqual(original, [(p.pk, p.amount) for p in self.rows(loan)])

    def test_a_customer_never_pays_more_than_before(self):
        loan = self.make_loan()
        for row, amount in zip(self.rows(loan), split_amounts(D('850.00'), 6)):
            Payment.objects.filter(pk=row.pk).update(amount=amount)
        Loan.objects.filter(pk=loan.pk).update(total_amount=D('850.00'), balance=D('850.00'), fee=D('350.00'))
        loan.refresh_from_db()
        planned = plan(loan)
        self.assertEqual(planned['summary']['total_after'], '850.00')
        self.assertEqual(planned['summary']['rebate'], str(DECREASING_TOTAL - D('850.00')))
        self.apply(loan, planned)
        loan.refresh_from_db()
        self.assertEqual(loan.total_amount, D('850.00'))
        self.assertEqual(sum(p.amount for p in self.rows(loan)), D('850.00'))

    def test_a_row_already_in_flight_is_not_changed(self):
        loan = self.make_loan()
        first = self.rows(loan)[0]
        Payment.objects.filter(pk=first.pk).update(status='pending')
        planned = plan(loan)
        self.assertNotIn(str(first.pk), [c['payment_id'] for c in planned['changes']])
        self.apply(loan, planned)
        first.refresh_from_db()
        loan.refresh_from_db()
        self.assertEqual(first.status, 'pending')
        self.assertEqual(first.amount, split_amounts(D('918.47'), 6)[0])
        self.assertEqual(sum(p.amount for p in self.rows(loan)), DECREASING_TOTAL)

    def test_a_customer_who_already_paid_more_goes_to_refund_review(self):
        loan = self.make_loan()
        Payment.objects.filter(pk=self.rows(loan)[0].pk).update(amount=D('900.00'), status='completed')
        planned = plan(loan)
        self.assertEqual(planned['outcome'], 'refund_review')
        self.assertEqual(planned['changes'], [])

    def test_a_changed_loan_after_the_preview_is_rejected(self):
        loan = self.make_loan()
        planned = plan(loan)
        Payment.objects.filter(pk=self.rows(loan)[0].pk).update(amount=D('1.00'))
        with self.assertRaises(ValueError):
            self.apply(loan, planned)
        loan.refresh_from_db()
        self.assertEqual(loan.interest_method, Loan.INTEREST_INITIAL_BALANCE)

    def test_legacy_loans_are_not_touched(self):
        loan = self.make_loan(method=Loan.INTEREST_REMAINING_BALANCE)
        self.assertEqual(plan(loan)['outcome'], 'skipped')
