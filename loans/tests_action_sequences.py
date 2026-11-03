"""Regression tests for staff actions combined on one loan (found by stress testing)."""
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import Customer, Lender
from banking.models import BankAccount, BankConnection
from loans.models import CollectionPayment, Loan, LoanFormula
from loans.services import LoanService

OPEN = ('scheduled', 'pending', 'unscheduled')


@override_settings(SANDBOX_MODE=True)
class ActionSequenceTests(TestCase):
    def setUp(self):
        self.lender = Lender.objects.create(name='Seq', slug='seq')
        customer = Customer.objects.create(lender=self.lender, first_name='Seq', last_name='Test',
                                           email='seq@example.test', phone='4165550123', province='ON',
                                           status='active')
        connection = BankConnection.objects.create(customer=customer)
        account = BankAccount.objects.create(connection=connection, customer=customer, external_id='a1',
                                             name='Chq', transit_number='00011', institution_number='001',
                                             account_number='1234567', use_for_eft_collections=True)
        self.formula = LoanFormula.objects.create(lender=self.lender, name='F', principal_amount=Decimal('500'),
                                                  brokerage_percent=Decimal('70'), repayment_percent=Decimal('35'),
                                                  default_number_of_payments=6, default_frequency_days=14)
        self.loan = self.make_loan(customer, account, rate=Decimal('35'))

    def make_loan(self, customer, account, *, rate, formula='default'):
        principal = Decimal('500')
        amounts = LoanService.calculate_from_pricing(principal, Decimal('70'))
        first = timezone.localdate() + timedelta(days=14)
        total = LoanService.calculate_schedule_total(principal_balance=amounts['total_amount'],
                                                     annual_rate_percent=rate, start_date=first,
                                                     num_payments=6, frequency_days=14)
        loan = Loan.objects.create(customer=customer, formula=self.formula if formula == 'default' else formula,
                                   principal=principal, fee=total - principal, total_amount=total, balance=total,
                                   pricing_brokerage_percent=Decimal('70'), pricing_interest_percent=rate,
                                   pricing_number_of_payments=6, pricing_frequency_days=14,
                                   schedule_frequency='bi-weekly', status='pending_funding', is_active=True,
                                   bank_account=account, collections_account=account)
        LoanService.generate_payment_schedule(loan=loan, num_payments=6,
                                              payment_amount=LoanService.money(total / 6),
                                              start_date=first, frequency_days=14)
        loan.fund('eft', 'TEST')
        loan.refresh_from_db()
        return loan

    @staticmethod
    def legacy(loan):
        """Loans priced before the flat-interest rule (interest on the remaining balance)."""
        Loan.objects.filter(pk=loan.pk).update(interest_method=Loan.INTEREST_REMAINING_BALANCE)
        loan.refresh_from_db()
        return loan

    def open_sum(self):
        return sum((p.amount for p in self.loan.payments.filter(status__in=OPEN)
                    if not LoanService.is_deferral_fee_payment(p)), Decimal('0'))

    def put_first_installment_in_flight(self):
        payment = self.loan.payments.filter(status='scheduled').order_by('scheduled_date').first()
        payment.status = 'pending'
        payment.save(update_fields=['status'])
        CollectionPayment.objects.create(loan=self.loan, payment=payment, amount=payment.amount,
                                         status='processing', initiated_at=timezone.now())
        return payment

    def test_interac_payment_during_in_flight_eft_does_not_add_an_installment(self):
        self.put_first_installment_in_flight()
        LoanService.record_payment(self.loan, Decimal('50.00'), 'etransfer')
        self.loan.refresh_from_db()
        self.assertEqual(self.open_sum(), self.loan.balance)

    def test_rebate_is_refused_while_eft_is_in_flight(self):
        self.put_first_installment_in_flight()
        with self.assertRaisesMessage(ValueError, 'collection is processing'):
            LoanService.apply_rebate(self.loan, Decimal('50.00'), reason='nsf_discount')

    def test_interac_payment_cannot_overpay_todays_payoff(self):
        payoff = LoanService.daily_payoff_breakdown(self.loan)['payoff_today']
        with self.assertRaisesMessage(ValueError, 'would be overpaid'):
            LoanService.record_payment(self.loan, self.loan.balance, 'etransfer')
        LoanService.record_payment(self.loan, Decimal(payoff), 'etransfer')
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'paid_off')
        from loans.accounting import account_payload
        self.assertEqual(account_payload(self.loan)['breakdown']['unapplied_credit'], '0.00')

    def test_payoff_while_eft_in_flight_waits_for_confirmation(self):
        in_flight = self.put_first_installment_in_flight()
        payoff = Decimal(LoanService.daily_payoff_breakdown(self.loan)['payoff_today'])
        with self.assertRaisesMessage(ValueError, 'still processing'):
            LoanService.record_payment(self.loan, payoff, 'etransfer')
        with self.assertRaisesMessage(ValueError, 'still processing'):
            LoanService.record_payment(self.loan, payoff - in_flight.amount, 'etransfer')

    def test_nsf_and_complete_are_refused_on_a_paid_off_loan(self):
        from accounts.models import User
        from rest_framework.test import APIClient
        staff = User.objects.create_user(lender=self.lender, email='st@example.test', password='x', full_name='S',
                                         user_type='staff', is_staff=True, permission_level=5)
        row = self.loan.payments.filter(status='scheduled').first()
        Loan.objects.filter(pk=self.loan.pk).update(status='paid_off')
        api = APIClient()
        api.force_authenticate(staff)
        for action in ('nsf', 'complete', 'fail'):
            response = api.post(f'/api/payments/{row.id}/{action}/', {}, format='json')
            self.assertEqual(response.status_code, 400, action)
        self.assertFalse(self.loan.charges.exists())

    def test_legacy_deferral_interest_uses_loan_rate_on_interest_bearing_balance(self):
        loan = self.legacy(self.make_loan(self.loan.customer, self.loan.bank_account, rate=Decimal('29')))
        bearing = LoanService.interest_bearing_balance(loan)
        expected = LoanService.money(bearing * Decimal('29') / Decimal('36500') * 14)
        self.assertEqual(LoanService._deferral_extra_interest(loan, 14), expected)

    def test_legacy_deferral_interest_never_counts_brokerage_as_interest_without_formula(self):
        loan = self.legacy(self.make_loan(self.loan.customer, self.loan.bank_account, rate=Decimal('35'), formula=None))
        bearing = LoanService.interest_bearing_balance(loan)
        expected = LoanService.money(bearing * Decimal('35') / Decimal('36500') * 14)
        self.assertEqual(LoanService._deferral_extra_interest(loan, 14), expected)
        self.assertLess(LoanService._deferral_extra_interest(loan, 14), Decimal('20'))

    def test_failed_in_flight_eft_after_interac_charges_once_and_matches_balance(self):
        from loans.zumrails import apply_collection_failure
        in_flight = self.put_first_installment_in_flight()
        collection = in_flight.collection_attempts.get()
        LoanService.record_payment(self.loan, Decimal('50.00'), 'etransfer')
        self.loan.refresh_from_db()
        before = self.loan.balance
        apply_collection_failure(collection, reason='EftFailedInsufficientFunds')
        self.loan.refresh_from_db()
        fee_and_interest = self.loan.balance - before
        self.assertGreaterEqual(fee_and_interest, Decimal('50.00'))
        self.assertLess(fee_and_interest, Decimal('100.00'))
        self.assertEqual(self.open_sum(), self.loan.balance)

    def test_nsf_on_remainder_installment_fills_once_even_when_rebuilt_again(self):
        from loans.zumrails import apply_collection_failure
        rows = list(self.loan.payments.filter(status='scheduled').order_by('scheduled_date'))
        last = rows[-1]
        shortfall = last.amount - Decimal('40.00')
        last.amount = Decimal('40.00')  # a typical remainder installment below the cap
        last.save(update_fields=['amount'])
        Loan.objects.filter(pk=self.loan.pk).update(balance=self.loan.balance - shortfall)
        self.loan.refresh_from_db()
        in_flight = self.put_first_installment_in_flight()
        before = self.loan.balance
        apply_collection_failure(in_flight.collection_attempts.get(), reason='EftFailedInsufficientFunds')
        self.loan.refresh_from_db()
        added = self.loan.balance - before
        self.assertEqual(self.open_sum(), self.loan.balance)
        LoanService.rebuild_collection_failure_schedule(self.loan, dry_run=False)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.balance - before, added)  # fee + interest counted once
        self.assertEqual(self.open_sum(), self.loan.balance)
