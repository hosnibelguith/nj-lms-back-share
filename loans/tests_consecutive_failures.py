from datetime import timedelta
from django.test import TestCase
from django.utils import timezone
from accounts.models import Customer, GlobalSetting
from loans.models import Loan, CollectionPayment, Payment
from loans.collection_policy import (
    consecutive_failure_count, should_stop_collections, should_enter_collections,
    save_settings, COLLECTION_CONSECUTIVE_FAILURES_FROM_KEY,
)
from loans.tasks import check_defaulted_loans


class ConsecutiveFailureTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(first_name='Consecutive', last_name='Test', email='consecutive@example.test', phone='4165550171')
        self.loan = Loan.objects.create(customer=self.customer, principal=500, fee=100, total_amount=600, balance=600, status='active')
        self.base = timezone.now() - timedelta(days=30)
        self.sequence = 0
        save_settings(mode='after_missed', missed_count=3)

    def attempt(self, status='failed', reason='EftFailedInsufficientFunds', **kwargs):
        self.sequence += 1
        return CollectionPayment.objects.create(loan=self.loan, amount=100, status=status, failure_reason=reason,
            initiated_at=kwargs.pop('initiated_at', self.base + timedelta(days=self.sequence)), **kwargs)

    def test_success_breaks_failures_until_third_new_failure(self):
        self.attempt(); self.attempt(); self.attempt('completed', '')
        self.assertEqual(consecutive_failure_count(self.loan), 0)
        self.assertFalse(should_enter_collections(self.loan, ''))
        for expected in (1, 2, 3):
            self.attempt()
            self.assertEqual(consecutive_failure_count(self.loan), expected)
            self.assertEqual(should_stop_collections(self.loan, ''), expected == 3)

    def test_new_arrangement_ignores_old_failures_and_stops_on_third_new_failure(self):
        for _ in range(3): self.attempt()
        self.loan.mark_stopped()
        self.loan.reactivate()
        self.loan.collections_recovered_at = None  # Receipt correction must not erase arrangement boundary.
        self.loan.save(update_fields=['collections_recovered_at'])
        for index in range(3):
            self.attempt(initiated_at=timezone.now()+timedelta(minutes=index+1))
            check_defaulted_loans(loan_ids=[self.loan.pk])
            self.loan.refresh_from_db()
            self.assertEqual(self.loan.status == 'stopped', index == 2)

    def test_manual_repayment_resets_but_fee_payment_does_not(self):
        self.attempt(); self.attempt()
        fee = Payment.objects.create(loan=self.loan, amount=35, type='etransfer', status='completed',
            scheduled_date=timezone.localdate(), processed_at=timezone.now(), notes='Deferral fee')
        self.assertEqual(consecutive_failure_count(self.loan), 2)
        Payment.objects.create(loan=self.loan, amount=100, type='etransfer', status='completed',
            scheduled_date=timezone.localdate(), processed_at=timezone.now())
        self.assertEqual(consecutive_failure_count(self.loan), 0)

    def test_processing_attempt_blocks_proof_of_consecutive_failures(self):
        self.attempt(); pending=self.attempt('processing', '')
        self.attempt(); self.attempt()
        self.assertEqual(consecutive_failure_count(self.loan), 2)
        pending.status='completed'; pending.save(update_fields=['status'])
        self.assertEqual(consecutive_failure_count(self.loan), 2)
        pending.status='returned'; pending.save(update_fields=['status'])
        self.assertEqual(consecutive_failure_count(self.loan), 4)

    def test_future_activation_excludes_old_failures(self):
        for _ in range(3): self.attempt()
        GlobalSetting.objects.create(key=COLLECTION_CONSECUTIVE_FAILURES_FROM_KEY,value=timezone.now().isoformat())
        self.assertFalse(should_stop_collections(self.loan, ''))
        for index in range(3): self.attempt(initiated_at=timezone.now()+timedelta(minutes=index+1))
        self.assertTrue(should_stop_collections(self.loan, ''))

    def test_late_old_closed_return_does_not_stop_new_arrangement_in_daily_check(self):
        self.attempt(reason='EftFailedAccountClosed')
        self.loan.mark_stopped(); self.loan.reactivate()
        self.assertFalse(should_stop_collections(self.loan, ''))
        self.attempt(reason='EftFailedAccountClosed', initiated_at=timezone.now()+timedelta(minutes=1))
        self.assertTrue(should_stop_collections(self.loan, ''))

    def test_fee_attempts_and_cancelled_attempts_do_not_count(self):
        fee=Payment.objects.create(loan=self.loan,amount=35,type='scheduled',status='failed',scheduled_date=timezone.localdate(),notes='Deferral fee')
        for _ in range(3): self.attempt(payment=fee)
        self.attempt('cancelled','')
        self.assertEqual(consecutive_failure_count(self.loan),0)
        self.assertFalse(should_stop_collections(self.loan,''))

    def test_duplicate_callback_does_not_add_failure(self):
        attempt=self.attempt(); self.attempt()
        attempt.status='failed'; attempt.save(update_fields=['status'])
        self.assertEqual(consecutive_failure_count(self.loan),2)
