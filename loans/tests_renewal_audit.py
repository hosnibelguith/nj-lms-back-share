"""The renewal audit sorts funded renewals correctly and never writes anything."""
from datetime import timedelta
from decimal import Decimal as D

from django.test import TestCase, override_settings
from django.utils import timezone

from . import tests_flat_interest as fixtures
from .models import CollectionPayment, Loan
from .renewal_audit import audit_all


@override_settings(SANDBOX_MODE=True)
class RenewalAuditTests(TestCase):
    setUp = fixtures.FlatInterestScheduleTests.setUp
    make_loan = fixtures.FlatInterestScheduleTests.make_loan

    def renewal_of(self, previous_status):
        """An old loan and a renewal funded an hour ago."""
        previous = self.make_loan(method=Loan.INTEREST_REMAINING_BALANCE, funded_days_ago=10)
        Loan.objects.filter(pk=previous.pk).update(status=previous_status)
        previous.refresh_from_db()
        funded_at = timezone.now() - timedelta(hours=1)
        renewal = Loan.objects.create(
            customer=self.customer, formula=self.formula, principal=D('300'), fee=D('0'), total_amount=D('300'),
            balance=D('300'), status='active', is_active=True, previous_loan=previous, funded_at=funded_at,
            renewal_payoff_amount=D('100.00'))
        return previous, renewal

    def collection(self, loan, status, **kwargs):
        defaults = {'initiated_at': timezone.now() - timedelta(hours=3)}
        defaults.update(kwargs)
        return CollectionPayment.objects.create(loan=loan, amount=D('69.13'), status=status, **defaults)

    def category(self):
        rows = audit_all()
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_paid_off_old_loan_with_a_payment_still_processing_is_at_risk(self):
        previous, _ = self.renewal_of('paid_off')
        self.collection(previous, 'processing')
        row = self.category()
        self.assertEqual(row['category'], 'AT_RISK_PROCESSING')
        self.assertEqual(row['in_flight_amount'], '69.13')

    def test_paid_off_old_loan_whose_payment_bounced_is_flagged(self):
        previous, _ = self.renewal_of('paid_off')
        self.collection(previous, 'failed', returned_at=timezone.now())
        row = self.category()
        self.assertEqual(row['category'], 'BOUNCED_PAID_OFF')
        self.assertEqual(row['bounced_amount'], '69.13')

    def test_a_refinanced_old_loan_with_a_payment_in_flight_is_only_monitored(self):
        previous, _ = self.renewal_of('refinanced')
        self.collection(previous, 'processing')
        self.assertEqual(self.category()['category'], 'MONITORED')

    def test_an_old_loan_that_is_still_open_means_the_payoff_was_not_recorded(self):
        self.renewal_of('active')
        self.assertEqual(self.category()['category'], 'PAYOFF_NOT_RECORDED')

    def test_a_payment_that_settled_after_funding_is_settled_ok(self):
        previous, _ = self.renewal_of('paid_off')
        self.collection(previous, 'completed', settled_at=timezone.now())
        self.assertEqual(self.category()['category'], 'SETTLED_OK')

    def test_a_paid_off_loan_with_no_payments_in_flight_is_ok(self):
        self.renewal_of('paid_off')
        self.assertEqual(self.category()['category'], 'OK')

    def test_the_audit_changes_nothing(self):
        previous, renewal = self.renewal_of('paid_off')
        self.collection(previous, 'processing')
        before = (list(Loan.objects.values_list('pk', 'status', 'balance', 'updated_at')),
                  list(CollectionPayment.objects.values_list('pk', 'status', 'updated_at')))
        audit_all()
        after = (list(Loan.objects.values_list('pk', 'status', 'balance', 'updated_at')),
                 list(CollectionPayment.objects.values_list('pk', 'status', 'updated_at')))
        self.assertEqual(before, after)
