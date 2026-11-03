"""Deferrals preserve loan debt and isolate fee receipts from repayment math."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.utils import timezone
from rest_framework.test import APITestCase

from loans.accounting import account_payload
from loans.business_calendar import payment_date_fields
from loans.models import Payment, CollectionPayment
from loans.serializers import CustomerLoanPaymentSerializer
from loans.services import LoanService
from loans import tests as fixtures
from loans.zumrails import SettlementService, apply_collection_failure


class DeferralTests(APITestCase):
    setUp = fixtures.ScheduleFrequencyAndDeferralInterestTests.setUp

    def schedule(self):
        self.loan.schedule_frequency = 'bi-weekly'
        self.loan.save(update_fields=['schedule_frequency'])
        return [Payment.objects.create(
            loan=self.loan, amount=Decimal('100'), status='scheduled',
            scheduled_date=timezone.localdate() + timedelta(days=offset),
        ) for offset in (0, 14, 28)]

    def defer(self, payment):
        response = self.client.post(f'/api/payments/{payment.id}/defer/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        payment.refresh_from_db()
        self.loan.refresh_from_db()
        return Payment.objects.get(pk=response.data['deferral_fee']['id'])

    def test_deferral_preserves_other_installments_and_full_debt(self):
        first, second, last = self.schedule()
        before = [(p.pk, p.scheduled_date, p.amount) for p in (second, last)]
        balance = self.loan.balance
        total = self.loan.total_amount
        principal = self.loan.principal
        interest = LoanService._deferral_extra_interest(self.loan, 14)
        original_date = first.scheduled_date
        fee = self.defer(first)
        self.assertEqual(first.scheduled_date, payment_date_fields(last.scheduled_date + timedelta(days=14))['scheduled_date'])
        self.assertEqual(first.amount, Decimal('100') + interest)
        self.assertEqual(self.loan.balance, balance + interest)
        self.assertEqual(self.loan.total_amount, total + interest)
        self.assertEqual(self.loan.principal, principal)
        self.assertEqual((fee.scheduled_date, fee.amount), (original_date, Decimal('35')))
        for pk, day, amount in before:
            row = Payment.objects.get(pk=pk)
            self.assertEqual((row.scheduled_date, row.amount), (day, amount))

    def test_last_installment_and_repeated_deferral_extend_dates(self):
        *_, last = self.schedule()
        for _ in range(2):
            previous = last.scheduled_date
            self.defer(last)
            self.assertEqual(last.scheduled_date, payment_date_fields(previous + timedelta(days=14))['scheduled_date'])

    def test_single_installment_moves_forward(self):
        first, second, last = self.schedule()
        second.delete()
        last.delete()
        before = first.scheduled_date
        self.defer(first)
        self.assertGreater(first.scheduled_date, before)

    def test_fee_receipts_do_not_reduce_balances_or_accrual_for_either_allocation_order(self):
        first, *_ = self.schedule()
        fee = self.defer(first)
        balance = self.loan.balance
        before = LoanService.daily_payoff_breakdown(self.loan)
        self.assertTrue(before['daily_payoff_available'], before)
        LoanService.mark_deferral_fee_paid(fee, user=self.staff)
        self.loan.refresh_from_db()
        after = LoanService.daily_payoff_breakdown(self.loan)
        self.assertEqual(self.loan.balance, balance)
        for key in ('payoff_today', 'remaining_cash_principal', 'remaining_financed_brokerage', 'earned_unpaid_interest', 'daily_interest', 'unapplied_credit'):
            self.assertEqual(after[key], before[key], key)
        row = next(r for r in account_payload(self.loan)['transactions'] if r['id'] == f'payment:{fee.pk}')
        self.assertEqual(Decimal(row['principal']), 0)
        self.assertEqual(Decimal(row['interest']), 0)
        self.assertEqual(Decimal(row['fees_paid']), 35)
        with patch.object(LoanService, 'payment_application_order', return_value='principal_first'):
            principal_first = LoanService.daily_payoff_breakdown(self.loan)
            self.assertEqual(principal_first['remaining_cash_principal'], before['remaining_cash_principal'])
            self.assertEqual(principal_first['remaining_financed_brokerage'], before['remaining_financed_brokerage'])

    def test_fee_schedule_projection_does_not_pay_principal_or_interest(self):
        first, *_ = self.schedule()
        fee = self.defer(first)
        data = CustomerLoanPaymentSerializer(fee).data
        self.assertEqual(Decimal(data['projected_principal']), 0)
        self.assertEqual(Decimal(data['projected_interest']), 0)
        self.assertEqual(Decimal(data['projected_fees']), 35)
        self.assertEqual(Decimal(data['balance_after']), self.loan.balance)
        self.assertFalse(data['can_defer'])

    def test_processing_completed_and_fee_rows_cannot_be_deferred(self):
        first, *_ = self.schedule()
        for status in ('pending', 'processing', 'completed', 'failed', 'nsf', 'cancelled', 'unscheduled'):
            first.status = status
            first.save(update_fields=['status'])
            self.assertFalse(CustomerLoanPaymentSerializer(first).data['can_defer'])
            response = self.client.post(f'/api/payments/{first.pk}/defer/', {}, format='json')
            self.assertEqual(response.status_code, 400, response.data)
        first.status = 'scheduled'
        first.save(update_fields=['status'])
        fee = self.defer(first)
        self.assertEqual(self.client.post(f'/api/payments/{fee.pk}/defer/', {}, format='json').status_code, 400)

    def test_processing_collection_blocks_even_if_payment_status_is_stale(self):
        first, *_ = self.schedule()
        for status in ('processing', 'completed'):
            collection = CollectionPayment.objects.create(loan=self.loan, payment=first, amount=first.amount, status=status)
            self.assertFalse(CustomerLoanPaymentSerializer(first).data['can_defer'])
            response = self.client.post(f'/api/payments/{first.pk}/defer/', {}, format='json')
            self.assertEqual(response.status_code, 400)
            collection.delete()

    def test_fee_settlement_does_not_trim_schedule_and_return_does_not_restore_loan_debt(self):
        first, *_ = self.schedule()
        fee = self.defer(first)
        balance = self.loan.balance
        snapshot = list(self.loan.payments.exclude(pk=fee.pk).values_list('id', 'scheduled_date', 'amount'))
        collection = CollectionPayment.objects.create(
            loan=self.loan, payment=fee, amount=fee.amount, status='processing', processor='zumrails',
            processor_transaction_id='deferral-test', settlement_due_at=timezone.now() - timedelta(days=1),
        )
        with patch.object(SettlementService, 'sync_from_zum', side_effect=lambda row: row):
            self.assertTrue(SettlementService.complete_if_eligible(collection))
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.balance, balance)
        self.assertEqual(list(self.loan.payments.exclude(pk=fee.pk).values_list('id', 'scheduled_date', 'amount')), snapshot)
        collection.refresh_from_db()
        apply_collection_failure(collection, reason='Returned')
        self.assertFalse(LoanService.loan_needs_collection_failure_fee_heal(self.loan))
        self.assertEqual(LoanService.apply_missing_collection_failure_fees(self.loan), [])
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.balance, balance)

    def test_schedule_rebalance_ignores_fee_and_retains_full_installments(self):
        first, second, last = self.schedule()
        self.loan.total_amount = self.loan.balance = Decimal('300')
        self.loan.save(update_fields=['total_amount', 'balance'])
        fee = self.defer(first)
        before = list(self.loan.payments.values_list('id', 'amount', 'scheduled_date'))
        LoanService.rebalance_open_schedule_to_total(self.loan)
        LoanService._trim_scheduled_payments_to_balance(self.loan)
        self.assertEqual(list(self.loan.payments.values_list('id', 'amount', 'scheduled_date')), before)
        self.assertTrue(Payment.objects.filter(pk=fee.pk).exists())

    def test_fee_cannot_be_edited_or_deleted_as_an_installment(self):
        first, *_ = self.schedule()
        fee = self.defer(first)
        response = self.client.patch(f'/api/payments/{fee.pk}/', {'amount': '25'}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.delete(f'/api/payments/{fee.pk}/').status_code, 400)
        LoanService.mark_deferral_fee_paid(fee, user=self.staff)
        fee.refresh_from_db()
        with self.assertRaisesMessage(ValueError, 'Deferral fee receipts'):
            LoanService.revert_recorded_payment(fee, user=self.staff)

    def test_paid_fee_is_not_a_loan_repayment_for_renewal(self):
        from loans.renewal import successfully_collected_amount, completed_payment_count
        first, *_ = self.schedule()
        fee = self.defer(first)
        LoanService.mark_deferral_fee_paid(fee, user=self.staff)
        self.assertEqual(successfully_collected_amount(self.loan), Decimal('0'))
        self.assertEqual(completed_payment_count(self.loan), 0)

    def test_heal_schedule_keeps_fee_separate_before_and_after_receipt(self):
        first, *_ = self.schedule()
        fee = self.defer(first)
        for paid in (False, True):
            if paid:
                LoanService.mark_deferral_fee_paid(fee, user=self.staff)
            plan = LoanService.heal_upcoming_schedule_keeping_pending(
                self.loan, payment_amount=Decimal('100'), frequency='bi-weekly',
                start_date=timezone.localdate() + timedelta(days=14), dry_run=False,
            )
            self.loan.refresh_from_db()
            fee.refresh_from_db()
            self.assertEqual(plan['completed_sum'], Decimal('0'))
            self.assertEqual(plan['open_sum_after'], self.loan.balance)
            self.assertEqual(fee.amount, Decimal('35'))
            self.assertEqual(fee.status, 'completed' if paid else 'scheduled')

    def test_migration_separates_paid_and_unpaid_legacy_fees_once(self):
        from django.apps import apps
        from importlib import import_module
        from types import SimpleNamespace
        migrate = import_module('loans.migrations.0032_separate_deferral_fees').separate_deferral_fees
        for status in ('scheduled', 'completed'):
            Payment.objects.create(loan=self.loan, amount=Decimal('35'), status=status,
                                   notes=LoanService.DEFERRAL_FEE_NOTE, scheduled_date=timezone.localdate())
        before = (self.loan.fee, self.loan.total_amount, self.loan.balance)
        schema = SimpleNamespace(connection=SimpleNamespace(alias='default'))
        for _ in range(2):
            migrate(apps, schema)
            self.loan.refresh_from_db()
            self.assertEqual((self.loan.fee, self.loan.total_amount, self.loan.balance),
                             (before[0] - 70, before[1] - 70, before[2] - 35))

    def test_failed_fee_collection_stays_separate_and_can_be_paid_manually(self):
        first, *_ = self.schedule()
        fee = self.defer(first)
        balance = self.loan.balance
        collection = CollectionPayment.objects.create(loan=self.loan, payment=fee, amount=fee.amount, status='processing')
        apply_collection_failure(collection, reason='NSF')
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.balance, balance)
        self.assertEqual(LoanService.apply_missing_collection_failure_fees(self.loan, create_missing_collections=True), [])
        self.assertFalse(self.loan.payments.filter(notes__startswith=LoanService.COLLECTION_FAILURE_RECOVERY_NOTE).exists())
        history = account_payload(self.loan)
        attempt = next(row for row in history['transactions'] if row['id'] == f'attempt:{collection.pk}')
        self.assertEqual(attempt['balance_before'], history['payoff_today'])
        self.assertIsNone(attempt['balance_after'])
        LoanService.mark_deferral_fee_paid(fee, method='manual', user=self.staff)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.balance, balance)
        receipt = next(row for row in account_payload(self.loan)['transactions'] if row['id'] == f'payment:{fee.pk}')
        self.assertEqual(Decimal(receipt['fees_paid']), 35)
        self.assertEqual(Decimal(receipt['principal']), 0)

    def test_migration_stops_on_inconsistent_balance_without_changing_totals(self):
        from django.apps import apps
        from importlib import import_module
        from types import SimpleNamespace
        migrate = import_module('loans.migrations.0032_separate_deferral_fees').separate_deferral_fees
        Payment.objects.create(loan=self.loan, amount=Decimal('35'), status='scheduled',
                               notes=LoanService.DEFERRAL_FEE_NOTE, scheduled_date=timezone.localdate())
        self.loan.balance = Decimal('0')
        self.loan.save(update_fields=['balance'])
        before = self.loan.total_amount
        with self.assertRaisesMessage(RuntimeError, 'needs deferral fee reconciliation'):
            migrate(apps, SimpleNamespace(connection=SimpleNamespace(alias='default')))
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.total_amount, before)
