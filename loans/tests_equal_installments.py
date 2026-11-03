"""Equal allocation of date-adjusted totals, without changing collected money."""
from datetime import date, datetime, timezone as datetime_timezone
from decimal import Decimal as D
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from . import tests_flat_interest as fixtures
from .models import CollectionPayment, Loan, Payment
from .services import LoanService


class EqualAmountTests(SimpleTestCase):
    def test_exact_total_and_cent_distribution(self):
        self.assertEqual(LoanService.equal_installment_amounts(D('534.46'), 4),
                         [D('133.62'), D('133.62'), D('133.61'), D('133.61')])
        for cents in range(101):
            for count in range(1, 12):
                amounts = LoanService.equal_installment_amounts(D(cents) / 100, count)
                self.assertEqual(sum(amounts), D(cents) / 100)
                self.assertLessEqual(max(amounts) - min(amounts), D('0.01'))

    def test_invalid_inputs(self):
        for total, count in [(D('-1'), 4), (D('1'), 0)]:
            with self.assertRaises(ValueError):
                LoanService.equal_installment_amounts(total, count)


@override_settings(SANDBOX_MODE=True)
class EqualScheduleTests(TestCase):
    setUp = fixtures.FlatInterestScheduleTests.setUp

    def make_screenshot_loan(self):
        loan = Loan.objects.create(
            customer=self.customer, formula=self.formula, principal=D('300'),
            fee=D('237.40'), total_amount=D('537.40'), balance=D('537.40'),
            pricing_brokerage_percent=D('70'), pricing_interest_percent=D('35'),
            pricing_number_of_payments=4, pricing_frequency_days=14,
            schedule_frequency='bi-weekly', status='active', is_active=True,
            funded_at=datetime(2026, 10, 28, 12, tzinfo=datetime_timezone.utc),
            interest_method=Loan.INTEREST_INITIAL_BALANCE,
        )
        for day in [date(2026, 11, 5), date(2026, 11, 19), date(2026, 12, 3), date(2026, 12, 17)]:
            Payment.objects.create(loan=loan, scheduled_date=day,
                                   amount=D('134.35'), type='scheduled', status='scheduled')
        return loan

    def rows(self, loan):
        return list(loan.payments.order_by('scheduled_date', 'created_at'))

    @patch('django.utils.timezone.localdate', return_value=date(2026, 10, 28))
    def test_screenshot_rebalanced_with_same_dates_and_ids(self, _today):
        loan = self.make_screenshot_loan()
        before = [(p.pk, p.scheduled_date) for p in self.rows(loan)]
        self.assertTrue(LoanService.true_up_flat_interest_schedule(loan))
        rows = self.rows(loan)
        self.assertEqual([(p.pk, p.scheduled_date) for p in rows], before)
        self.assertEqual([p.amount for p in rows],
                         [D('133.62'), D('133.62'), D('133.61'), D('133.61')])
        self.assertEqual(loan.balance, D('534.46'))
        self.assertEqual(loan.total_amount, D('534.46'))
        projection = LoanService.projected_open_payment_allocations(loan)
        self.assertEqual(projection[str(rows[-1].pk)]['balance_after'], '0.00')
        self.assertTrue(all(D(p['credit']) == 0 for p in projection.values()))
        self.assertFalse(LoanService.true_up_flat_interest_schedule(loan))

    @patch('django.utils.timezone.localdate', return_value=date(2026, 10, 28))
    def test_pending_and_processing_installments_are_protected(self, _today):
        for status in ['pending', 'scheduled']:
            with self.subTest(status=status):
                loan = self.make_screenshot_loan()
                first = self.rows(loan)[0]
                first.status = status
                first.save(update_fields=['status'])
                if status == 'scheduled':
                    CollectionPayment.objects.create(loan=loan, payment=first,
                                                     amount=first.amount, status='processing')
                LoanService.true_up_flat_interest_schedule(loan)
                first.refresh_from_db()
                self.assertEqual(first.amount, D('134.35'))
                self.assertEqual(first.status, status)
                amounts = [p.amount for p in self.rows(loan)[1:]]
                self.assertEqual(amounts, [D('133.37')] * 3)
                self.assertEqual(loan.balance, D('534.46'))

    @patch('django.utils.timezone.localdate', return_value=date(2026, 10, 28))
    def test_existing_tail_adjustment_is_redistributed_even_when_total_is_correct(self, _today):
        loan = self.make_screenshot_loan()
        last = self.rows(loan)[-1]
        Payment.objects.filter(pk=last.pk).update(amount=D('131.41'))
        Loan.objects.filter(pk=loan.pk).update(total_amount=D('534.46'), balance=D('534.46'))
        loan.refresh_from_db()
        self.assertTrue(LoanService.true_up_flat_interest_schedule(loan))
        self.assertEqual([p.amount for p in self.rows(loan)],
                         [D('133.62'), D('133.62'), D('133.61'), D('133.61')])
        self.assertEqual(loan.total_amount, D('534.46'))

    @patch('django.utils.timezone.localdate', return_value=date(2026, 10, 28))
    def test_longer_term_spreads_increase_without_adding_a_payment(self, _today):
        loan = self.make_screenshot_loan()
        last = self.rows(loan)[-1]
        Payment.objects.filter(pk=last.pk).update(scheduled_date=date(2026, 12, 31))
        before = [(p.pk, p.scheduled_date) for p in self.rows(loan)]
        LoanService.true_up_flat_interest_schedule(loan)
        rows = self.rows(loan)
        self.assertEqual([(p.pk, p.scheduled_date) for p in rows], before)
        self.assertGreater(loan.total_amount, D('537.40'))
        self.assertEqual(sum(p.amount for p in rows), loan.balance)
        self.assertLessEqual(max(p.amount for p in rows) - min(p.amount for p in rows), D('0.01'))
        projection = LoanService.projected_open_payment_allocations(loan)
        self.assertEqual(projection[str(rows[-1].pk)]['balance_after'], '0.00')
        self.assertFalse(LoanService.true_up_flat_interest_schedule(loan))

    @patch('django.utils.timezone.localdate', return_value=date(2026, 10, 28))
    def test_completed_and_separate_fee_rows_unchanged(self, _today):
        loan = self.make_screenshot_loan()
        paid = Payment.objects.create(loan=loan, scheduled_date=date(2026, 10, 28),
                                      amount=D('10'), status='completed', type='manual',
                                      processed_at=loan.funded_at)
        fee = Payment.objects.create(loan=loan, scheduled_date=date(2026, 11, 5),
                                     amount=D('35'), status='scheduled', type='scheduled',
                                     notes=LoanService.DEFERRAL_FEE_NOTE)
        self.assertTrue(LoanService.is_deferral_fee_payment(fee))
        LoanService.true_up_flat_interest_schedule(loan)
        paid.refresh_from_db()
        fee.refresh_from_db()
        self.assertEqual((paid.amount, paid.status), (D('10'), 'completed'))
        self.assertEqual(fee.amount, D('35'))
        amounts = list(loan.payments.filter(type='scheduled').exclude(pk=fee.pk).order_by('scheduled_date').values_list('amount', flat=True))
        self.assertLessEqual(max(amounts) - min(amounts), D('0.01'))
        self.assertEqual(sum(amounts), loan.balance)


@override_settings(SANDBOX_MODE=True)
class GuardedEqualizationTests(TestCase):
    setUp = fixtures.FlatInterestScheduleTests.setUp
    make_screenshot_loan = EqualScheduleTests.make_screenshot_loan
    rows = EqualScheduleTests.rows

    @patch('django.utils.timezone.localdate', return_value=date(2026, 10, 28))
    def test_preview_apply_and_exact_restore(self, _today):
        from django.db import transaction
        from .equal_installments import plan, apply_plan, snapshot
        loan = self.make_screenshot_loan()
        last = self.rows(loan)[-1]
        Payment.objects.filter(pk=last.pk).update(amount=D('131.41'))
        Loan.objects.filter(pk=loan.pk).update(balance=D('534.46'), total_amount=D('534.46'))
        loan.refresh_from_db()
        original = snapshot(loan)
        proposal = plan(loan)
        self.assertEqual(proposal['outcome'], 'ready')
        self.assertEqual(snapshot(loan), original)
        with transaction.atomic():
            proposal['after_fingerprint'] = apply_plan(loan, proposal)
        self.assertEqual([p.amount for p in self.rows(loan)], [D('133.62'), D('133.62'), D('133.61'), D('133.61')])
        self.assertEqual(snapshot(loan)['loan'], original['loan'])
        with transaction.atomic():
            apply_plan(loan, proposal, restore=True)
        self.assertEqual(snapshot(loan), original)

    @patch('django.utils.timezone.localdate', return_value=date(2026, 10, 28))
    def test_stale_preview_and_restore_are_refused(self, _today):
        from django.db import transaction
        from .equal_installments import plan, apply_plan
        loan = self.make_screenshot_loan()
        last = self.rows(loan)[-1]
        Payment.objects.filter(pk=last.pk).update(amount=D('134.30'))
        Loan.objects.filter(pk=loan.pk).update(balance=D('537.35'), total_amount=D('537.35'))
        loan.refresh_from_db()
        proposal = plan(loan)
        with transaction.atomic():
            proposal['after_fingerprint'] = apply_plan(loan, proposal)
        first = self.rows(loan)[0]
        CollectionPayment.objects.create(loan=loan, payment=first, amount=first.amount, status='processing')
        with transaction.atomic(), self.assertRaisesMessage(ValueError, 'Financial state changed'):
            apply_plan(loan, proposal, restore=True)
        with transaction.atomic(), self.assertRaisesMessage(ValueError, 'Financial state changed'):
            apply_plan(loan, proposal)

    @patch('django.utils.timezone.localdate', return_value=date(2026, 11, 5))
    def test_due_today_and_processing_rows_are_reserved(self, _today):
        from .equal_installments import plan
        loan = self.make_screenshot_loan()
        rows = self.rows(loan)
        CollectionPayment.objects.create(loan=loan, payment=rows[1], amount=rows[1].amount, status='processing')
        Payment.objects.filter(pk=rows[-1].pk).update(amount=D('131.41'))
        Loan.objects.filter(pk=loan.pk).update(balance=D('534.46'), total_amount=D('534.46'))
        loan.refresh_from_db()
        proposal = plan(loan)
        self.assertEqual(proposal['outcome'], 'ready')
        self.assertEqual({x['payment_id'] for x in proposal['changes']}, {str(p.pk) for p in rows[2:]})
        self.assertEqual([x['after'] for x in proposal['changes']], ['132.88', '132.88'])

    @patch('django.utils.timezone.localdate', return_value=date(2026, 10, 28))
    def test_mismatched_balance_and_legacy_loans_are_skipped(self, _today):
        from .equal_installments import plan
        loan = self.make_screenshot_loan()
        loan.balance = D('500')
        self.assertEqual(plan(loan)['outcome'], 'skipped')
        loan.balance = D('537.40')
        loan.interest_method = Loan.INTEREST_REMAINING_BALANCE
        self.assertEqual(plan(loan)['outcome'], 'skipped')

    @patch('django.utils.timezone.localdate', return_value=date(2026, 10, 28))
    def test_management_command_defaults_to_read_only(self, _today):
        import json
        from io import StringIO
        from django.core.management import call_command
        from .equal_installments import snapshot
        loan = self.make_screenshot_loan()
        original = snapshot(loan)
        out = StringIO()
        call_command('equalize_payment_schedules', loan_id=[str(loan.pk)], stdout=out)
        self.assertEqual(len(json.loads(out.getvalue())['loans']), 1)
        self.assertEqual(snapshot(loan), original)
