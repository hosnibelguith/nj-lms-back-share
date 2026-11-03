from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from rest_framework.test import APITestCase
from django.utils import timezone
from .tests_collection_state import CollectionStateTests
from .models import Loan, Payment, CollectionPayment
from .status_reconciliation import reconcile

class HistoricalStatusTests(APITestCase):
    setUp = CollectionStateTests.setUp

    def receipt(self, **extra):
        data=dict(loan=self.loan,amount=50,type='etransfer',status='completed',scheduled_date=timezone.localdate(),processed_at=timezone.now())
        data.update(extra)
        return Payment.objects.create(**data)

    def test_dry_run_preserves_all_records(self):
        self.receipt()
        result=reconcile()
        self.assertEqual(result['loan_change_count'],1)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status,'defaulted')
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.status,'collections')

    def test_recovery_is_idempotent_and_does_not_move_money_or_send(self):
        p=self.receipt()
        before=list(self.loan.payments.values_list('pk','status','amount','scheduled_date'))
        with patch('requests.sessions.Session.request',side_effect=AssertionError('network forbidden')):
            result=reconcile(apply=True)
        self.loan.refresh_from_db();self.customer.refresh_from_db()
        self.assertEqual(self.loan.status,'active')
        self.assertEqual(self.loan.active_status_payment_id,p.pk)
        self.assertEqual(self.loan.balance,Decimal('800'))
        self.assertEqual(self.customer.status,'active')
        self.assertEqual(before,list(self.loan.payments.values_list('pk','status','amount','scheduled_date')))
        self.assertEqual(reconcile(apply=True)['loan_change_count'],0)
        self.assertEqual(reconcile()['customer_change_count'],0)

    def test_stopped_and_paid_off_loans_are_never_restarted(self):
        self.receipt()
        for state in ['stopped','paid_off']:
            Loan.objects.filter(pk=self.loan.pk).update(status=state)
            reconcile(apply=True)
            self.loan.refresh_from_db();self.assertEqual(self.loan.status,state)

    def test_fee_receipt_does_not_recover(self):
        self.receipt(amount=35,notes='Deferral fee')
        reconcile(apply=True);self.loan.refresh_from_db()
        self.assertEqual(self.loan.status,'defaulted')

    def test_first_failure_enters_collections_without_rescheduling(self):
        Loan.objects.filter(pk=self.loan.pk).update(status='active',is_active=True)
        reconcile(apply=True);self.loan.refresh_from_db();self.next.refresh_from_db()
        self.assertEqual(self.loan.status,'defaulted');self.assertFalse(self.loan.is_active)
        self.assertEqual(self.next.status,'scheduled')

    def test_three_failures_stop_only_future_scheduled_rows(self):
        for i in range(2):
            CollectionPayment.objects.create(loan=self.loan,payment=self.failed,amount=200,status='failed',failure_reason='NSF',initiated_at=timezone.now()-timedelta(days=5-i))
        pending=Payment.objects.create(loan=self.loan,amount=100,status='pending',scheduled_date=timezone.localdate())
        reconcile(apply=True);self.loan.refresh_from_db();self.next.refresh_from_db();pending.refresh_from_db()
        self.assertEqual(self.loan.status,'stopped');self.assertEqual(self.next.status,'unscheduled');self.assertEqual(pending.status,'pending')
