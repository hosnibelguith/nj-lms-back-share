"""A renewal blocked by a payment in flight says the day it becomes eligible again."""
from datetime import timedelta
from decimal import Decimal as D

from django.test import TestCase, override_settings
from django.utils import timezone

from . import tests_flat_interest as fixtures
from .models import CollectionPayment, Loan
from .renewal import _processing_failure


@override_settings(SANDBOX_MODE=True)
class EligibleAgainDateTests(TestCase):
    setUp = fixtures.FlatInterestScheduleTests.setUp
    make_loan = fixtures.FlatInterestScheduleTests.make_loan

    def collection(self, loan, due):
        return CollectionPayment.objects.create(loan=loan, amount=D('69.13'), status='processing', settlement_due_at=due)

    def test_the_reason_names_the_day_the_last_collection_settles(self):
        loan = self.make_loan(method=Loan.INTEREST_REMAINING_BALANCE, funded_days_ago=10)
        due = timezone.now() + timedelta(days=3)
        self.collection(loan, timezone.now() + timedelta(days=1))
        self.collection(loan, due)
        day = timezone.localtime(due).date()
        reason = _processing_failure(loan, {})
        self.assertIn('unavailable while a collection is processing', reason)
        self.assertTrue(reason.endswith(f'Eligible again on {day:%B} {day.day}, {day.year}.'))

    def test_a_pending_payment_with_no_settlement_date_gives_no_date(self):
        loan = self.make_loan(method=Loan.INTEREST_REMAINING_BALANCE, funded_days_ago=10)
        payment = loan.payments.order_by('scheduled_date').first()
        payment.status = 'pending'
        payment.save(update_fields=['status'])
        self.assertEqual(_processing_failure(loan, {}), 'Early renewal is unavailable while a collection is processing.')
