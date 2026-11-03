from datetime import timedelta
from django.utils import timezone
from rest_framework.test import APITestCase
from loans.tests_account_history import AccountHistoryTests
from loans.models import Payment, CollectionPayment
from loans.accounting import account_payload


class HistoryPresentationDateTests(APITestCase):
    setUp = AccountHistoryTests.setUp

    def test_settlement_and_return_keep_schedule_and_accounting_dates_separate(self):
        now = timezone.now()
        payment = Payment.objects.create(loan=self.loan, amount=100, type='scheduled',
            status='completed', scheduled_date=self.today-timedelta(days=7),
            original_date=self.today-timedelta(days=14))
        collection = CollectionPayment.objects.create(loan=self.loan, payment=payment,
            amount=100, status='completed', initiated_at=now-timedelta(days=8), settled_at=now-timedelta(days=2))
        before = list(self.loan.payments.values())
        data = account_payload(self.loan)
        receipt = next(r for r in data['transactions'] if r['id']==f'collection:{collection.id}')
        self.assertEqual(receipt['display_date'], str(payment.scheduled_date))
        self.assertEqual(receipt['date'], str(timezone.localdate(collection.settled_at)))
        self.assertEqual(receipt['processing_date'], str(timezone.localdate(collection.initiated_at)))
        self.assertEqual(receipt['settled_date'], receipt['date'])
        self.assertEqual(before, list(self.loan.payments.values()))
        collection.status='returned'
        collection.returned_at=now
        collection.save()
        data=account_payload(self.loan)
        receipt=next(r for r in data['transactions'] if r['id']==f'collection:{collection.id}')
        reversal=next(r for r in data['transactions'] if r['id']==f'return:{collection.id}')
        self.assertEqual(receipt['display_date'],str(payment.scheduled_date))
        self.assertEqual(receipt['returned_date'],str(self.today))
        self.assertEqual(reversal['date'],str(self.today))
        self.assertNotIn('display_date',reversal)

    def test_failed_attempt_uses_schedule_without_moving_fee_date(self):
        now=timezone.now()
        payment=Payment.objects.create(loan=self.loan,amount=100,type='scheduled',status='failed',
            scheduled_date=self.today-timedelta(days=5))
        collection=CollectionPayment.objects.create(loan=self.loan,payment=payment,amount=100,
            status='failed',initiated_at=now-timedelta(days=6),returned_at=now)
        data=account_payload(self.loan)
        row=next(r for r in data['transactions'] if r['id']==f'attempt:{collection.id}')
        self.assertEqual(row['display_date'],str(payment.scheduled_date))
        self.assertEqual(row['date'],str(self.today))
        self.assertEqual(row['returned_date'],str(self.today))
        self.assertEqual(row['payment_total'],'0.00')

    def test_unlinked_attempt_falls_back_to_processing_date(self):
        now=timezone.now()
        collection=CollectionPayment.objects.create(loan=self.loan,amount=100,status='failed',
            initiated_at=now-timedelta(days=5),returned_at=now)
        data=account_payload(self.loan)
        row=next(r for r in data['transactions'] if r['id']==f'attempt:{collection.id}')
        self.assertIsNone(row['scheduled_date'])
        self.assertEqual(row['display_date'],str(timezone.localdate(collection.initiated_at)))
        self.assertEqual(row['date'],str(self.today))
