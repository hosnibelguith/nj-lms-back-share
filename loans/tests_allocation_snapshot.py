from datetime import date
from decimal import Decimal
from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.test import TestCase
from django.utils import timezone

from accounts.models import Customer, Lender
from loans.daily_interest import Event, calculate
from loans.models import CollectionPayment, Loan, Payment
from loans.services import LoanService


class ReceiptAllocationSnapshotTests(TestCase):
    def setUp(self):
        self.lender = Lender.objects.create(name='Snapshot', slug='snapshot')
        customer = Customer.objects.create(
            lender=self.lender, first_name='Test', last_name='Receipt',
            email='receipt@example.com', phone='4165550140', province='ON',
        )
        self.loan = Loan.objects.create(
            customer=customer, principal=Decimal('500'), fee=Decimal('350'),
            total_amount=Decimal('850'), balance=Decimal('850'),
            funded_at=timezone.now(), status='active',
            pricing_brokerage_percent=Decimal('70'), pricing_interest_percent=Decimal('0'),
        )

    def payment(self, status='scheduled'):
        return Payment.objects.create(
            loan=self.loan, amount=Decimal('40'), type='etransfer',
            scheduled_date=timezone.localdate(), status=status,
        )

    def switch(self):
        self.lender.payment_application_order = 'principal_first'
        self.lender.save(update_fields=['payment_application_order'])

    def test_new_receipts_use_new_setting_and_old_receipts_keep_theirs(self):
        earlier = self.payment('completed')
        pending = self.payment()
        self.assertEqual(pending.payment_application_order, '')
        self.switch()
        pending.status = 'completed'
        pending.save(update_fields=['status'])
        earlier.notes = 'Updated after setting change'
        earlier.save()
        earlier.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(earlier.payment_application_order, 'fees_interest_first')
        self.assertEqual(pending.payment_application_order, 'principal_first')
        self.loan.balance = Decimal('770')
        self.loan.save(update_fields=['balance'])
        before = LoanService.daily_payoff_breakdown(self.loan)
        self.lender.payment_application_order = 'fees_interest_first'
        self.lender.save(update_fields=['payment_application_order'])
        self.loan.refresh_from_db()
        after = LoanService.daily_payoff_breakdown(self.loan)
        self.assertTrue(before['daily_payoff_available'])
        self.assertEqual(before['account_history'], after['account_history'])

    def test_settled_collection_keeps_order_after_return(self):
        collection = CollectionPayment.objects.create(
            loan=self.loan, amount=Decimal('40'), status='processing',
        )
        self.assertEqual(collection.payment_application_order, '')
        self.switch()
        collection.status = 'completed'
        collection.settled_at = timezone.now()
        collection.save(update_fields=['status', 'settled_at'])
        self.lender.payment_application_order = 'fees_interest_first'
        self.lender.save(update_fields=['payment_application_order'])
        collection.status = 'returned'
        collection.returned_at = timezone.now()
        collection.save(update_fields=['status', 'returned_at'])
        collection.refresh_from_db()
        self.assertEqual(collection.payment_application_order, 'principal_first')

    def test_replay_uses_each_receipt_order_and_reverses_original_allocation(self):
        today = date(2026, 1, 1)
        events = [
            Event(today, 'fee', 'fee', Decimal('50')),
            Event(today, 'a', 'receipt', Decimal('40'), application_order='fees_interest_first'),
            Event(today, 'b', 'receipt', Decimal('40'), application_order='principal_first'),
            Event(today, 'return', 'reversal', Decimal('40'), reverses='a'),
        ]
        args = dict(principal=Decimal('500'), brokerage=Decimal('350'),
                    annual_rate=Decimal('0'), funded_date=today, as_of=today, events=events)
        result = calculate(**args, application_order='principal_first')
        other = calculate(**args, application_order='fees_interest_first')
        self.assertEqual(result['account_history'], other['account_history'])
        self.assertEqual(result['unpaid_nsf_fees'], '50.00')
        self.assertEqual(result['remaining_financed_brokerage'], '310.00')
        self.assertEqual(result['account_history'][1]['allocations']['fees'], '40.00')
        self.assertEqual(result['account_history'][2]['allocations']['brokerage'], '40.00')

    def test_backfill_freezes_current_policy_without_freezing_future_payments(self):
        old = self.payment('completed')
        pending = self.payment()
        returned = CollectionPayment.objects.create(
            loan=self.loan, amount=Decimal('40'), status='returned', settled_at=timezone.now(),
        )
        # Simulate rows created before the snapshot columns existed.
        Payment.objects.update(payment_application_order='')
        CollectionPayment.objects.update(payment_application_order='')
        self.switch()
        migration = import_module('loans.migrations.0028_receipt_allocation_snapshot')
        migration.preserve_existing_orders(apps, SimpleNamespace(connection=SimpleNamespace(alias='default')))
        old.refresh_from_db()
        pending.refresh_from_db()
        returned.refresh_from_db()
        self.assertEqual(old.payment_application_order, 'principal_first')
        self.assertEqual(returned.payment_application_order, 'principal_first')
        self.assertEqual(pending.payment_application_order, '')
