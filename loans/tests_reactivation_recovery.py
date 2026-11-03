from datetime import date, timedelta
from decimal import Decimal
from django.test import TestCase
from django.utils import timezone
from accounts.models import Customer
from loans.models import Loan, Payment, CollectionPayment
from loans.collection_policy import loan_failure_counts, should_stop_collections
from loans.collection_state import restart_on_next_pay_date
from loans.services import LoanService
from loans.tasks import check_defaulted_loans


class ReactivationRecoveryTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(first_name='Restart', last_name='Test', email='restart@example.test', phone='4165550101')
        self.loan = Loan.objects.create(customer=self.customer, principal=600, fee=200, total_amount=800,
            balance=800, status='stopped', is_active=False, schedule_frequency='bi-weekly')
        self.payment = Payment.objects.create(loan=self.loan, amount=200, status='unscheduled', scheduled_date=date(2026,10,15))
        self.failure = CollectionPayment.objects.create(loan=self.loan, amount=200, status='failed',
            failure_reason='EftFailedAccountClosed', initiated_at=timezone.now()-timedelta(days=14))

    def test_reactivation_survives_daily_check_and_retains_history(self):
        self.loan.reactivate()
        check_defaulted_loans()
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'active')
        self.assertIsNotNone(self.loan.collections_recovered_at)
        self.assertEqual(loan_failure_counts(self.loan)['account_closed'], 1)
        self.assertFalse(should_stop_collections(self.loan, ''))

    def test_delayed_return_is_not_a_new_agreement_failure(self):
        self.loan.reactivate()
        self.failure.returned_at = timezone.now()
        self.failure.save()
        LoanService.apply_collection_failure_fee(self.failure, reason=self.failure.failure_reason)
        check_defaulted_loans()
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'active')
        self.assertEqual(loan_failure_counts(self.loan, since_recovery=True)['total'], 0)

    def test_new_account_closed_failure_still_stops(self):
        self.loan.reactivate()
        CollectionPayment.objects.create(loan=self.loan, amount=200, status='failed', failure_reason='EftFailedAccountClosed')
        check_defaulted_loans()
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'stopped')

    def test_missed_fifteenth_restarts_twenty_ninth_without_changing_debt(self):
        loan = restart_on_next_pay_date(self.loan, as_of=date(2026,10,19))
        self.assertEqual(loan.balance, Decimal('800'))
        self.assertEqual(loan.fee, Decimal('200'))
        rows = list(loan.payments.filter(status='scheduled').order_by('scheduled_date'))
        self.assertEqual(rows[0].scheduled_date, date(2026,10,29))
        self.assertEqual([p.amount for p in rows], [Decimal('200')]*4)
        self.assertFalse(loan.payments.filter(status='scheduled',scheduled_date__lte=date(2026,10,19)).exists())
        check_defaulted_loans()
        loan.refresh_from_db()
        self.assertEqual(loan.status, 'active')

    def test_processing_collection_prevents_restart(self):
        CollectionPayment.objects.create(loan=self.loan, amount=200, status='processing')
        with self.assertRaisesMessage(ValueError, 'Resolve processing'):
            restart_on_next_pay_date(self.loan, as_of=date(2026,10,19))
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'stopped')

    def test_future_twentieth_is_preserved(self):
        self.payment.scheduled_date = date(2026,10,20)
        self.payment.save()
        loan = restart_on_next_pay_date(self.loan, as_of=date(2026,10,19))
        self.assertEqual(loan.payments.filter(status='scheduled').earliest('scheduled_date').scheduled_date, date(2026,10,20))

    def test_three_new_nsfs_still_stop_after_restart(self):
        self.loan.reactivate()
        for _ in range(2):
            CollectionPayment.objects.create(loan=self.loan, amount=200, status='failed', failure_reason='NSF')
        self.assertFalse(should_stop_collections(self.loan, ''))
        CollectionPayment.objects.create(loan=self.loan, amount=200, status='failed', failure_reason='NSF')
        self.assertTrue(should_stop_collections(self.loan, ''))

    def test_twice_monthly_keeps_agreed_days(self):
        self.loan.schedule_frequency = 'twice-monthly'
        self.loan.twice_monthly_day_1 = 15
        self.loan.twice_monthly_day_2 = 29
        self.loan.save()
        loan = restart_on_next_pay_date(self.loan, as_of=date(2026,10,19))
        rows = list(loan.payments.filter(status='scheduled').order_by('scheduled_date'))
        self.assertEqual([p.original_date for p in rows[:3]], [date(2026,10,29),date(2026,11,15),date(2026,11,29)])

    def test_adjusted_weekend_date_in_past_moves_to_next_cycle(self):
        self.payment.original_date = date(2026,10,18)
        self.payment.scheduled_date = date(2026,10,16)
        self.payment.save()
        loan = restart_on_next_pay_date(self.loan, as_of=date(2026,10,17))
        self.assertEqual(loan.payments.filter(status='scheduled').earliest('scheduled_date').scheduled_date, date(2026,10,30))

    def test_command_preview_does_not_change_loan_or_schedule(self):
        from io import StringIO
        from django.core.management import call_command
        before = list(self.loan.payments.values())
        output = StringIO()
        call_command('restart_stopped_agreements', loan_id=[str(self.loan.pk)], stdout=output)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'stopped')
        self.assertIsNone(self.loan.collections_recovered_at)
        self.assertEqual(list(self.loan.payments.values()), before)
        self.assertIn('"applied": false', output.getvalue())
