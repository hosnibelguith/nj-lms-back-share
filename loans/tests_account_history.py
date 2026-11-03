from datetime import timedelta
from decimal import Decimal
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import Customer, Lender, User
from loans.accounting import account_payload, sync_account_entries
from loans.models import Loan, LoanCharge, LoanAccountEntry, Payment, CollectionPayment
from loans.serializers import (
    CustomerLoanDetailSerializer,
    CustomerLoanPaymentSerializer,
    LoanSerializer,
    LoanListSerializer,
)
from loans.services import LoanService
from loans.webhooks import _find_collection
from loans.zumrails import SettlementService


class AccountHistoryTests(APITestCase):
    def setUp(self):
        self.lender = Lender.objects.create(name='History lender', slug='history')
        self.staff = User.objects.create_user(
            lender=self.lender, email='history@example.com', password='testpass',
            full_name='Staff', user_type='staff', is_staff=True, permission_level=4,
        )
        self.client.force_authenticate(self.staff)
        self.customer = Customer.objects.create(
            lender=self.lender, first_name='History', last_name='Test',
            email='history-client@example.com', phone='4165550123', province='ON', status='active',
        )
        self.loan = Loan.objects.create(
            customer=self.customer, principal=Decimal('500'), fee=Decimal('500'),
            total_amount=Decimal('1000'), balance=Decimal('1000'), status='active',
            funded_at=timezone.now() - timedelta(days=30),
            pricing_brokerage_percent=Decimal('70'), pricing_interest_percent=Decimal('36.5'),
        )
        self.today = timezone.localdate()

    def charge(self):
        return LoanCharge.objects.create(
            loan=self.loan, source_key='test-fee', amount=Decimal('50'),
            effective_date=self.today, kind='administrative', description='Administrative fee',
        )

    def receipt(self, amount):
        payment = Payment.objects.create(
            loan=self.loan, amount=Decimal(amount), type='etransfer', status='completed',
            scheduled_date=self.today, original_date=self.today,
        )
        self.loan.apply_payment(payment.amount)
        self.loan.refresh_from_db()
        return payment

    def test_contractual_balance_and_payoff_are_separate(self):
        self.charge()
        for serializer in (CustomerLoanDetailSerializer, LoanSerializer, LoanListSerializer):
            data = serializer(self.loan).data
            self.assertEqual(Decimal(data['balance']), Decimal('1000.00'))
        self.assertEqual(
            Decimal(CustomerLoanDetailSerializer(self.loan).data['payoff_today']),
            Decimal('925.50'),
        )
        payload = account_payload(self.loan)
        self.assertEqual(payload['balance'], '925.50')
        self.assertEqual(payload['payoff_today'], '925.50')
        self.assertEqual(payload['scheduled_balance'], '1000.00')

        breakdown = LoanService.get_interest_breakdown(self.loan)
        self.assertEqual(breakdown['scheduled_outstanding'], '1000.00')
        self.assertEqual(breakdown['payoff_today'], '925.50')
        self.assertEqual(breakdown['future_interest_saved'], '74.50')
        self.assertEqual(len(breakdown['timeline']), 30)
        self.assertEqual(breakdown['timeline'][0]['date'], str(self.today - timedelta(days=30)))
        self.assertEqual(breakdown['timeline'][-1]['date'], str(self.today - timedelta(days=1)))

    def test_partial_receipt_records_actual_allocations_and_balance(self):
        self.charge()
        payment = self.receipt('100')
        entry = LoanAccountEntry.objects.get(event_key=f'payment:{payment.pk}')
        self.assertEqual(entry.allocations['fees'], '50.00')
        self.assertEqual(entry.allocations['interest'], '25.50')
        self.assertEqual(entry.allocations['brokerage'], '24.50')
        row = account_payload(self.loan)['transactions'][-1]
        self.assertEqual(row['principal'], '24.50')
        self.assertEqual(row['payment_total'], '100.00')
        self.assertEqual(row['balance_before'], '925.50')
        self.assertEqual(row['balance_after'], '825.50')

    def test_payment_below_fees_does_not_reduce_financed_principal(self):
        self.charge()
        self.receipt('40')
        data = account_payload(self.loan)
        self.assertEqual(data['balance'], '885.50')
        self.assertEqual(data['breakdown']['remaining_financed_brokerage'], '350.00')
        self.assertEqual(data['breakdown']['remaining_cash_principal'], '500.00')
        self.assertEqual(data['transactions'][-1]['principal'], '0.00')

    def test_setting_changes_do_not_rewrite_persisted_allocations(self):
        self.charge()
        previous = self.receipt('40')
        entry = LoanAccountEntry.objects.get(event_key=f'payment:{previous.pk}')
        original = entry.allocations
        self.lender.payment_application_order = 'principal_first'
        self.lender.save()
        new = self.receipt('40')
        entry.refresh_from_db()
        self.assertEqual(entry.allocations, original)
        self.assertEqual(entry.revisions, [])
        newer = LoanAccountEntry.objects.get(event_key=f'payment:{new.pk}')
        self.assertEqual(newer.allocations['brokerage'], '40.00')
        self.assertEqual(newer.allocations['fees'], '0.00')

    def test_return_restores_original_buckets_and_persists_reversal(self):
        self.charge()
        collection = CollectionPayment.objects.create(
            loan=self.loan, amount=Decimal('100'), status='completed', settled_at=timezone.now(),
        )
        collection.status = 'returned'
        collection.returned_at = timezone.now()
        collection.save()
        reversal = LoanAccountEntry.objects.get(event_key=f'return:{collection.pk}')
        self.assertEqual(reversal.allocations['fees'], '-50.00')
        self.assertEqual(reversal.allocations['brokerage'], '-24.50')
        self.assertEqual(reversal.reverses, f'collection:{collection.pk}')
        data = account_payload(self.loan)
        self.assertEqual(data['balance'], '925.50')
        self.assertEqual(data['transactions'][-1]['payment_total'], '-100.00')
        self.assertEqual(data['transactions'][-1]['balance_before'], '825.50')
        self.assertEqual(data['transactions'][-1]['balance_after'], '925.50')

    def test_failed_attempt_deducts_nothing_and_shows_destination(self):
        CollectionPayment.objects.create(
            loan=self.loan, amount=Decimal('150'), status='failed',
            processor='second-provider', returned_at=timezone.now(), failure_reason='NSF',
        )
        data = account_payload(self.loan)
        self.assertEqual(data['balance'], '875.50')
        row = data['transactions'][-1]
        self.assertEqual(row['payment_total'], '0.00')
        self.assertEqual(row['principal'], '0.00')
        self.assertEqual(row['destination'], 'second-provider')
        self.assertEqual(row['balance_before'], '875.50')
        self.assertIsNone(row['balance_after'])

    def test_processing_attempt_exposes_linked_payment_id_for_ui_deduplication(self):
        payment = Payment.objects.create(
            loan=self.loan, amount=Decimal('109.19'), status='pending',
            scheduled_date=self.today + timedelta(days=1),
        )
        collection = CollectionPayment.objects.create(
            loan=self.loan, payment=payment, amount=payment.amount,
            status='processing', initiated_at=timezone.now(),
        )

        row = next(
            item for item in account_payload(self.loan)['transactions']
            if item['id'] == f'attempt:{collection.pk}'
        )

        self.assertEqual(row['payment_id'], str(payment.pk))

    def test_open_schedule_exposes_projected_interest_and_principal(self):
        payment = Payment.objects.create(
            loan=self.loan, amount=Decimal('100'), status='scheduled',
            scheduled_date=self.today, original_date=self.today,
        )
        data = CustomerLoanPaymentSerializer(payment).data
        self.assertEqual(Decimal(data['balance_before']), Decimal('1000.00'))
        self.assertEqual(Decimal(data['balance_after']), Decimal('900.00'))
        self.assertEqual(Decimal(data['projected_interest']), Decimal('25.50'))
        self.assertEqual(Decimal(data['projected_principal']), Decimal('74.50'))
        self.assertEqual(Decimal(data['projected_financed_brokerage']), Decimal('74.50'))
        self.assertEqual(Decimal(data['projected_cash_principal']), Decimal('0.00'))
        self.assertEqual(Decimal(data['projected_fees']), Decimal('0.00'))

    def test_failed_attempt_preserves_balance_before_separate_fee(self):
        collection = CollectionPayment.objects.create(
            loan=self.loan, amount=Decimal('150'), status='failed',
            processor='zumrails', returned_at=timezone.now(), failure_reason='NSF',
        )
        LoanCharge.objects.create(
            loan=self.loan, collection=collection, source_key=f'fee:{collection.pk}',
            amount=Decimal('50'), effective_date=self.today, kind='nsf', description='NSF fee',
        )
        rows = account_payload(self.loan)['transactions']
        attempt_index = next(index for index, row in enumerate(rows) if row['id'] == f'attempt:{collection.pk}')
        fee_index = next(index for index, row in enumerate(rows) if row['id'] == f'fee:{collection.pk}')
        self.assertEqual(fee_index, attempt_index + 1)
        self.assertEqual(rows[attempt_index]['balance_before'], '875.50')
        self.assertIsNone(rows[attempt_index]['balance_after'])
        self.assertEqual(rows[fee_index]['balance_before'], '875.50')
        self.assertEqual(rows[fee_index]['balance_after'], '925.50')

    def test_processor_ids_are_unique_per_provider_and_webhooks_are_isolated(self):
        first = CollectionPayment.objects.create(
            loan=self.loan, amount=10, processor='zumrails', processor_transaction_id='same',
        )
        second = CollectionPayment.objects.create(
            loan=self.loan, amount=10, processor='second-provider', processor_transaction_id='same',
        )
        self.assertEqual(_find_collection('same', {}).pk, first.pk)
        self.assertIsNone(_find_collection(None, {'ClientTransactionId': str(second.pk)}))
        with transaction.atomic(), self.assertRaises(IntegrityError):
            CollectionPayment.objects.create(
                loan=self.loan, amount=10, processor='zumrails', processor_transaction_id='same',
            )

    def test_zum_worker_never_polls_or_completes_other_processors(self):
        other = CollectionPayment.objects.create(
            loan=self.loan, amount=10, processor='second-provider', processor_transaction_id='second',
            settlement_due_at=timezone.now() - timedelta(days=1),
        )
        with patch.object(SettlementService, 'sync_from_zum') as sync:
            self.assertFalse(SettlementService.complete_if_eligible(other))
            sync.assert_not_called()

    def test_revert_retains_auditable_allocations(self):
        payment = self.receipt('40')
        payment.status = 'cancelled'
        payment.save(update_fields=['status'])
        entry = LoanAccountEntry.objects.get(event_key=f'payment:{payment.pk}')
        self.assertTrue(entry.voided)
        self.assertEqual(entry.allocations['interest'], '25.50')

    def test_account_api_is_read_only_and_tenant_scoped(self):
        self.charge()
        url = f'/api/loans/{self.loan.pk}/account-history/'
        before = LoanAccountEntry.objects.count()
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['balance'], '925.50')
        self.assertEqual(LoanAccountEntry.objects.count(), before)
        self.customer.lender = Lender.objects.create(name='Other', slug='other-history')
        self.customer.save()
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_missing_evidence_is_not_displayed_as_zero_balance(self):
        self.loan.balance = Decimal('1')
        self.loan.save()
        data = account_payload(self.loan)
        self.assertIsNone(data['balance'])
        self.assertFalse(data['available'])
        self.assertTrue(data['warnings'])

    def test_payoff_and_repeated_page_reads_never_recreate_nsf_schedule(self):
        failed = Payment.objects.create(loan=self.loan, amount=150, status='nsf', scheduled_date=self.today)
        collection = CollectionPayment.objects.create(loan=self.loan, payment=failed, amount=150,
                                                      status='failed', returned_at=timezone.now())
        LoanCharge.objects.create(loan=self.loan, source_key=f'fee:{collection.pk}',
                                 kind='nsf', amount=50, effective_date=self.today, collection=collection)
        scheduled = Payment.objects.create(loan=self.loan, amount=1000, scheduled_date=self.today,
            notes=f'{LoanService.COLLECTION_FAILURE_FEE_NOTE}\nCollection failure id: {collection.pk}\nNSF fee: $50.00')
        LoanService.record_payment(self.loan, Decimal('925.50'), payment_type='etransfer', user=self.staff)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'paid_off')
        scheduled.refresh_from_db()
        self.assertEqual(scheduled.status, 'cancelled')
        for _ in range(2):
            response = self.client.get(f'/api/customers/{self.customer.pk}/loans/')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(Decimal(response.data[0]['balance']), Decimal('0'))
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.balance, Decimal('0'))
        self.assertEqual(self.loan.total_amount, Decimal('925.50'))
        self.assertFalse(self.loan.payments.filter(status__in=['scheduled', 'unscheduled']).exists())
        self.assertEqual(LoanService.recorded_collection_failure_charges(self.loan)[0]['nsf_fee'], Decimal('50'))

    def test_missing_evidence_still_shows_settlement_and_return(self):
        collection = CollectionPayment.objects.create(
            loan=self.loan, amount=100, status='returned', settled_at=timezone.now(), returned_at=timezone.now(),
        )
        self.loan.balance = Decimal('1')
        self.loan.save()
        rows = account_payload(self.loan)['transactions']
        self.assertEqual([row['id'] for row in rows], [f'collection:{collection.pk}', f'return:{collection.pk}'])
        self.assertIsNone(rows[0]['principal'])
        self.assertEqual(rows[1]['payment_total'], '-100.00')

    def test_reconciliation_uses_posted_nsf_amount_after_fee_setting_changes(self):
        collection = CollectionPayment.objects.create(
            loan=self.loan, amount=100, status='failed', returned_at=timezone.now(),
        )
        Payment.objects.create(
            loan=self.loan, amount=50, scheduled_date=self.today,
            notes=f'{LoanService.COLLECTION_FAILURE_FEE_NOTE}\nCollection failure id: {collection.pk}\nNSF fee: $50.00',
        )
        self.lender.nsf_fee_amount = Decimal('75')
        self.lender.save()
        LoanService.apply_collection_failure_fee(collection)
        self.assertEqual(LoanCharge.objects.get(collection=collection).amount, Decimal('50'))

    def test_migration_reconciles_legacy_nsf_once(self):
        collection = CollectionPayment.objects.create(
            loan=self.loan, amount=100, status='failed', returned_at=timezone.now(),
        )
        Payment.objects.create(
            loan=self.loan, amount=50, scheduled_date=self.today, status='scheduled',
            notes=f'Collection failure id: {collection.pk}\nNSF fee: $50.00',
        )
        migration = import_module('loans.migrations.0030_reconcile_account_history')
        schema = SimpleNamespace(connection=SimpleNamespace(alias='default'))
        migration.reconcile(apps, schema)
        migration.reconcile(apps, schema)
        self.assertEqual(LoanCharge.objects.filter(collection=collection).count(), 1)
        sync_account_entries(self.loan.pk)
        self.assertEqual(LoanAccountEntry.objects.filter(event_key=f'fee:{collection.pk}').count(), 1)
        self.assertEqual(account_payload(self.loan)['balance'], '925.50')

    def test_summary_and_combined_filters_count_loans_not_failed_attempts(self):
        self.loan.status = 'defaulted'
        self.loan.save()
        for _ in range(2):
            CollectionPayment.objects.create(loan=self.loan, amount=10, status='failed', returned_at=timezone.now())
        other_customer = Customer.objects.create(
            lender=self.lender, first_name='Other', last_name='Province', email='qc@example.com',
            phone='5145550123', province='QC',
        )
        Loan.objects.create(customer=other_customer, principal=100, fee=0, total_amount=100,
                            balance=100, status='active', collection_mode='interac')
        response = self.client.get('/api/loans/status-summary/', {'province': 'ON'})
        self.assertEqual(response.data['defaulted'], 1)
        self.assertEqual(response.data['interac_active'], 0)
        response = self.client.get('/api/loans/', {'status': 'defaulted', 'province': 'ON', 'page_size': 1})
        self.assertEqual(response.data['count'], 1)
        response = self.client.get('/api/loans/', {'status': 'interac_active', 'province': 'QC'})
        self.assertEqual(response.data['count'], 1)
        response = self.client.get('/api/loans/status-summary/', {'province': 'QC'})
        self.assertEqual(response.data['interac_active'], 1)
        self.assertEqual(response.data['eft_active'], 0)
