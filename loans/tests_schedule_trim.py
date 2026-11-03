"""The last payments are lowered to what is owed at 29%, never raised, and always reversibly."""
from decimal import Decimal as D

from django.db import transaction
from django.test import TestCase, override_settings

from . import tests_flat_interest as fixtures
from .models import Loan, Payment
from .schedule_trim import apply_plan, plan

OPEN = ('scheduled', 'pending', 'unscheduled')


@override_settings(SANDBOX_MODE=True)
class ScheduleTrimTests(TestCase):
    setUp = fixtures.FlatInterestScheduleTests.setUp
    make_loan = fixtures.FlatInterestScheduleTests.make_loan

    def over_collecting_loan(self):
        """Priced and scheduled at 35%, now recorded at 29%: the schedule collects too much."""
        loan = self.make_loan(method=Loan.INTEREST_REMAINING_BALANCE, funded_days_ago=10)
        Loan.objects.filter(pk=loan.pk).update(pricing_interest_percent=D('29.00'))
        loan.refresh_from_db()
        return loan

    def rows(self, loan):
        return [(p.pk, p.amount, p.status) for p in loan.payments.order_by('scheduled_date', 'created_at')]

    def apply(self, loan, planned, **kwargs):
        with transaction.atomic():
            return apply_plan(Loan.objects.select_for_update().get(pk=loan.pk), planned, **kwargs)

    def test_preview_finds_the_extra_and_changes_nothing(self):
        loan = self.over_collecting_loan()
        before = self.rows(loan)
        planned = plan(loan)
        self.assertEqual(planned['outcome'], 'ready', planned.get('reason'))
        self.assertGreater(D(planned['summary']['over_collected']), D('0.05'))
        self.assertEqual(before, self.rows(loan))

    def test_apply_lowers_the_last_payments_and_the_totals_follow(self):
        loan = self.over_collecting_loan()
        before = {p.pk: p.amount for p in loan.payments.all()}
        total, balance = loan.total_amount, loan.balance
        planned = plan(loan)
        self.apply(loan, planned)
        loan.refresh_from_db()
        reduction = D(planned['summary']['reduction'])
        self.assertGreater(reduction, 0)
        self.assertEqual(loan.total_amount, total - reduction)
        self.assertEqual(loan.balance, balance - reduction)
        open_sum = sum((p.amount for p in loan.payments.filter(status__in=OPEN)), D('0'))
        self.assertEqual(open_sum, loan.balance)
        for p in loan.payments.all():
            self.assertLessEqual(p.amount, before[p.pk])
        self.assertEqual(plan(loan)['outcome'], 'unchanged')

    def test_only_the_final_payments_change(self):
        loan = self.over_collecting_loan()
        planned = plan(loan)
        changed = {c['payment_id'] for c in planned['changes']}
        last = list(loan.payments.order_by('scheduled_date', 'created_at'))[-1]
        self.assertIn(str(last.pk), changed)
        self.assertLess(len(changed), loan.payments.count())

    def test_restore_returns_the_original_schedule_and_totals(self):
        loan = self.over_collecting_loan()
        original = self.rows(loan)
        total, balance, fee = loan.total_amount, loan.balance, loan.fee
        planned = plan(loan)
        planned['after_fingerprint'] = self.apply(loan, planned)
        self.apply(loan, planned, restore=True)
        loan.refresh_from_db()
        self.assertEqual(original, self.rows(loan))
        self.assertEqual((loan.total_amount, loan.balance, loan.fee), (total, balance, fee))

    def test_an_nsf_row_keeps_its_notes_and_stays_open(self):
        loan = self.over_collecting_loan()
        last = loan.payments.order_by('scheduled_date', 'created_at').last()
        Payment.objects.filter(pk=last.pk).update(notes='Collection failure fee')
        planned = plan(loan)
        self.assertEqual(planned['outcome'], 'ready', planned.get('reason'))
        self.apply(loan, planned)
        last.refresh_from_db()
        self.assertEqual(last.notes, 'Collection failure fee')
        self.assertEqual(last.status, 'scheduled')
        self.assertGreater(last.amount, 0)

    def test_a_payment_in_flight_blocks_the_change(self):
        loan = self.over_collecting_loan()
        last = loan.payments.order_by('scheduled_date', 'created_at').last()
        Payment.objects.filter(pk=last.pk).update(status='pending')
        planned = plan(loan)
        self.assertNotEqual(planned['outcome'], 'ready')
        self.assertEqual(planned['changes'], [])

    def test_a_changed_loan_after_the_preview_is_rejected(self):
        loan = self.over_collecting_loan()
        planned = plan(loan)
        Payment.objects.filter(pk=loan.payments.first().pk).update(amount=D('1.00'))
        with self.assertRaises(ValueError):
            self.apply(loan, planned)

    def test_flat_loans_and_loans_not_recorded_at_29_are_skipped(self):
        flat = self.make_loan(method=Loan.INTEREST_INITIAL_BALANCE)
        self.assertEqual(plan(flat)['outcome'], 'skipped')
        legacy = self.make_loan(method=Loan.INTEREST_REMAINING_BALANCE, funded_days_ago=10)
        self.assertEqual(plan(legacy)['outcome'], 'skipped')
