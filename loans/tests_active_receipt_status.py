from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.utils import timezone
from rest_framework.test import APITestCase

from loans import tests_collection_state as fixtures
from loans.collection_state import interac_arrangement, recover_after_receipt
from loans.collection_policy import should_stop_collections
from loans.models import Payment, CollectionPayment
from loans.services import LoanService
from loans.tasks import check_defaulted_loans, process_scheduled_payments
from loans.zumrails import SettlementService, CollectionService, apply_collection_failure


class ActiveReceiptStatusTests(APITestCase):
    setUp = fixtures.CollectionStateTests.setUp

    def interac(self, amount='50'):
        payment = LoanService.record_payment(self.loan, Decimal(amount), payment_type='etransfer', user=self.staff)
        self.loan.refresh_from_db()
        return payment

    def settle_eft(self):
        self.next.refresh_from_db()
        collection = CollectionPayment.objects.create(
            loan=self.loan, payment=self.next, amount=self.next.amount, status='processing',
            processor_transaction_id='active-status-test',
            settlement_due_at=timezone.now() - timedelta(days=1),
        )
        with patch.object(SettlementService, 'sync_from_zum', side_effect=lambda row: row):
            self.assertTrue(SettlementService.complete_if_eligible(collection))
        self.loan.refresh_from_db()
        return collection

    def test_first_rejection_enters_collections_and_third_still_stops(self):
        self.failure.delete()
        self.loan.status = 'active'
        self.loan.is_active = True
        self.loan.save(update_fields=['status', 'is_active'])
        for number in range(1, 4):
            payment = Payment.objects.create(loan=self.loan, amount=Decimal('100'), status='pending',
                                             scheduled_date=timezone.localdate())
            collection = CollectionPayment.objects.create(loan=self.loan, payment=payment,
                                                           amount=payment.amount, status='processing')
            apply_collection_failure(collection, reason='EftRejectedInsufficientFunds', status='rejected')
            self.loan.refresh_from_db()
            self.assertEqual(self.loan.status, 'defaulted' if number < 3 else 'stopped')
            self.assertEqual(should_stop_collections(self.loan, ''), number == 3)

    def test_interac_receipt_recovers_to_eft_active_without_changing_agreement(self):
        payment = self.interac()
        self.assertEqual(self.loan.status, 'active')
        self.assertEqual(self.loan.get_status_display(), 'EftActive')
        self.assertEqual(self.loan.collection_mode, 'eft')
        self.assertEqual(self.loan.active_status_payment_id, payment.pk)
        self.assertEqual(self.loan.balance, Decimal('750'))
        self.next.refresh_from_db()
        self.assertEqual(self.next.status, 'scheduled')
        self.assertEqual(self.next.scheduled_date, timezone.localdate() + timedelta(days=7))
        check_defaulted_loans()
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.get_status_display(), 'EftActive')
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.status, 'active')

    def test_successful_eft_after_one_time_interac_returns_to_eft_active(self):
        self.interac()
        # Keep this a partial EFT repayment, so Paid Off doesn't supersede Active.
        self.next.amount = Decimal('100')
        self.next.save(update_fields=['amount'])
        self.settle_eft()
        self.assertEqual(self.loan.get_status_display(), 'EftActive')
        self.assertEqual(self.loan.collection_mode, 'eft')
        self.assertEqual(self.loan.balance, Decimal('650'))

    def test_interac_on_active_eft_loan_preserves_eft_label(self):
        self.loan.status = 'active'
        self.loan.is_active = True
        self.loan.save(update_fields=['status', 'is_active'])
        self.interac()
        self.assertEqual(self.loan.get_status_display(), 'EftActive')
        self.assertEqual(self.loan.collection_mode, 'eft')

    def test_one_time_interac_does_not_block_automatic_eft(self):
        self.interac()
        self.next.refresh_from_db()
        self.next.scheduled_date = timezone.localdate() - timedelta(days=1)
        self.next.save(update_fields=['scheduled_date'])
        with patch.object(CollectionService, 'initiate') as initiate:
            process_scheduled_payments()
            self.assertEqual(initiate.call_count, 1)
            self.assertEqual(initiate.call_args.kwargs['payment'].pk, self.next.pk)

    def test_filters_and_counts_follow_explicit_collection_mode(self):
        self.interac()
        for status, count in [('eft_active', 1), ('interac_active', 0), ('active', 1), ('defaulted', 0)]:
            response = self.client.get('/api/loans/', {'status': status})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data['count'], count)
            if count:
                self.assertEqual(response.data['results'][0]['status_display'], 'EftActive')
        summary = self.client.get('/api/loans/status-summary/').data
        self.assertEqual(summary['interac_active'], 0)
        self.assertEqual(summary['eft_active'], 1)

    def test_reverting_recovery_returns_to_collections(self):
        receipt = self.interac()
        LoanService.revert_recorded_payment(receipt, user=self.staff)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'defaulted')
        self.assertIsNone(self.loan.active_status_payment_id)
        self.assertEqual(self.loan.balance, Decimal('800'))

    def test_reverting_later_interac_preserves_earlier_successful_eft_label(self):
        self.next.amount = Decimal('100')
        self.next.save(update_fields=['amount'])
        self.settle_eft()
        receipt = self.interac()
        LoanService.revert_recorded_payment(receipt, user=self.staff)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.get_status_display(), 'EftActive')
        self.assertEqual(self.loan.active_status_payment_id, self.next.pk)

    def test_fee_receipt_does_not_change_active_label_or_recover_loan(self):
        fee = Payment.objects.create(loan=self.loan, amount=Decimal('35'), status='scheduled',
                                    scheduled_date=timezone.localdate(), notes=LoanService.DEFERRAL_FEE_NOTE)
        LoanService.mark_deferral_fee_paid(fee, user=self.staff)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'defaulted')
        fee.refresh_from_db()
        recover_after_receipt(self.loan, fee)
        self.loan.refresh_from_db()
        self.assertIsNone(self.loan.active_status_payment_id)
        self.assertEqual(self.loan.status, 'defaulted')

    def test_backdated_interac_does_not_override_collections(self):
        self.failure.returned_at = timezone.now()
        self.failure.save(update_fields=['returned_at'])
        LoanService.record_payment(self.loan, Decimal('50'), payment_type='etransfer',
                                   received_date=timezone.localdate() - timedelta(days=1), user=self.staff)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'defaulted')
        self.assertIsNone(self.loan.active_status_payment_id)

    def test_full_interac_stays_paid_off(self):
        self.interac('800')
        self.assertEqual(self.loan.status, 'paid_off')

    def test_interac_does_not_restart_stopped_eft(self):
        self.loan.mark_stopped()
        self.interac()
        self.assertEqual(self.loan.status, 'stopped')
        self.assertEqual(self.loan.collection_mode, 'eft')
        self.assertFalse(self.loan.payments.filter(status='scheduled').exists())

    def test_explicit_arrangement_still_disables_eft(self):
        self.interac()
        interac_arrangement(self.loan, self.staff)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.get_status_display(), 'InteracActive')
        self.assertEqual(self.loan.collection_mode, 'interac')
        self.assertFalse(self.loan.payments.filter(status='scheduled').exists())

    def test_resume_eft_clears_interac_label_and_keeps_existing_resume_rules(self):
        from loans.collection_state import resume_eft
        self.interac()
        interac_arrangement(self.loan, self.staff)
        self.loan.refresh_from_db()
        resumed = resume_eft(self.loan, self.staff, payment_amount=Decimal('200'),
                             frequency='bi-weekly', start_date=timezone.localdate() + timedelta(days=14))
        self.assertEqual(resumed.get_status_display(), 'EftActive')
        self.assertEqual(resumed.collection_mode, 'eft')
        self.assertIsNone(resumed.active_status_payment_id)

    def test_existing_interac_recovery_is_backfilled_without_changing_collections(self):
        from django.apps import apps
        from importlib import import_module
        from types import SimpleNamespace
        receipt = self.interac()
        self.loan.active_status_payment = None
        self.loan.save(update_fields=['active_status_payment'])
        migrate = import_module('loans.migrations.0033_active_status_payment').backfill_recovery_receipts
        migrate(apps, SimpleNamespace(connection=SimpleNamespace(alias='default')))
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.active_status_payment_id, receipt.pk)
        self.assertEqual(self.loan.get_status_display(), 'EftActive')
        self.assertEqual(self.loan.collection_mode, 'eft')
        self.assertEqual(self.loan.balance, Decimal('750'))
