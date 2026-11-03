from datetime import timedelta
from decimal import Decimal

from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import Customer, Lender, User
from loans.models import Loan, Payment, CollectionPayment


class FundedLoanRescheduleTests(APITestCase):
    def setUp(self):
        self.lender = Lender.default()
        self.user = User.objects.create_user(
            email='funded-reschedule@example.test', password='password123',
            full_name='Schedule Agent', user_type='staff', is_staff=True,
            permission_level=4, lender=self.lender,
        )
        self.customer = Customer.objects.create(
            lender=self.lender, first_name='Funded', last_name='Borrower',
            email='funded-borrower@example.test', phone='4165550100', province='ON',
        )
        received = Decimal('505.60')
        self.loan = Loan.objects.create(
            customer=self.customer, principal=Decimal('500.00'),
            fee=Decimal('488.55'), total_amount=Decimal('988.55'),
            balance=Decimal('482.95'), status='defaulted', is_active=True,
            funded_at=timezone.now() - timedelta(days=56),
            pricing_brokerage_percent=Decimal('70.00'),
            pricing_interest_percent=Decimal('29.00'),
            pricing_number_of_payments=6, pricing_frequency_days=14,
        )
        payment_date = timezone.localdate() - timedelta(days=42)
        receipts = [Decimal('87.60')] * 5 + [Decimal('67.60')]
        Payment.objects.bulk_create([
            Payment(
                loan=self.loan, amount=amount, type='scheduled', status='completed',
                scheduled_date=payment_date + timedelta(days=index * 7),
                original_date=payment_date + timedelta(days=index * 7),
                processed_at=timezone.now() - timedelta(days=42 - index * 7),
                payment_application_order='fees_interest_first',
            )
            for index, amount in enumerate(receipts)
        ])
        self.assertEqual(sum(receipts, Decimal('0.00')), received)
        Payment.objects.create(
            loan=self.loan, amount=Decimal('482.95'), type='scheduled',
            status='scheduled', scheduled_date=timezone.localdate() + timedelta(days=7),
        )
        self.client.force_authenticate(self.user)

    def test_funded_schedule_uses_reconciled_balance_when_receipts_exceed_cash_principal(self):
        from loans.collection_policy import consecutive_failure_count
        for _ in range(3):
            CollectionPayment.objects.create(loan=self.loan, amount=50, status='failed', failure_reason='NSF')
        self.assertEqual(consecutive_failure_count(self.loan), 3)
        response = self.client.patch(
            f'/api/loans/{self.loan.id}/adjust-schedule/',
            {
                'payment_amount': '50.00', 'frequency': 'bi-weekly',
                'start_date': (timezone.localdate() + timedelta(days=14)).isoformat(),
            },
            format='json',
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.loan.refresh_from_db()
        scheduled = list(self.loan.payments.filter(status='scheduled').order_by('scheduled_date'))
        self.assertGreater(len(scheduled), 0)
        self.assertTrue(all(row.amount <= Decimal('50.00') for row in scheduled))
        self.assertEqual(sum((row.amount for row in scheduled), Decimal('0.00')), self.loan.balance)
        self.assertIsNotNone(self.loan.collections_arrangement_started_at)
        self.assertEqual(consecutive_failure_count(self.loan), 0)
        received = self.loan.payments.filter(status='completed').count()
        self.assertEqual(received, 6)
        self.assertGreater(self.loan.balance, Decimal('0.00'))
        self.assertEqual(self.loan.total_amount - Decimal('505.60'), self.loan.balance)

    def test_adjust_schedule_rejects_past_start_date(self):
        response = self.client.patch(
            f'/api/loans/{self.loan.id}/adjust-schedule/',
            {
                'payment_amount': '50.00', 'frequency': 'bi-weekly',
                'start_date': (timezone.localdate() - timedelta(days=1)).isoformat(),
            },
            format='json',
        )

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('earlier than today', str(response.data))
