"""Flat daily interest on the initial balance X (principal + financed brokerage).

Rules: every day earns X * rate / 365 until the financed balance is repaid; a
longer term adds that interest for its extra days plus the fee; installments
stay equal (capped) and the last one ends at $0; an early payoff owes only the
interest earned so far; nothing is debited or charged once nothing is owed.
"""
from datetime import date, timedelta
from decimal import Decimal as D

from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import Customer, Lender
from banking.models import BankAccount, BankConnection
from loans.daily_interest import Event, calculate
from loans.models import CollectionPayment, Loan, LoanFormula
from loans.serializers import CustomerLoanPaymentSerializer
from loans.services import LoanService

X = D('850.00')  # $500 principal + $350 brokerage (70%)
DAILY = X * D('35') / D('36500')
OPEN = ('scheduled', 'pending', 'unscheduled')


class FlatInterestCalculatorTests(TestCase):
    start = date(2026, 1, 1)

    def quote(self, days, events=(), interest_base=X):
        return calculate(principal=D('500'), brokerage=D('350'), annual_rate=D('35'),
                         funded_date=self.start, as_of=self.start + timedelta(days=days),
                         events=list(events), interest_base=interest_base)

    def test_interest_stays_on_x_after_payments(self):
        receipt = Event(self.start + timedelta(days=10), 'r1', 'receipt', D('200'))
        flat = self.quote(30, [receipt])
        legacy = self.quote(30, [receipt], interest_base=None)
        # 10 days on 850 = 8.15 paid; 20 more days still on 850 = 16.30.
        self.assertEqual(flat['earned_unpaid_interest'], '16.30')
        self.assertEqual(flat['payoff_today'], str(LoanService.money(X - (D('200') - D('8.15')) + D('16.30'))))
        self.assertLess(D(legacy['earned_unpaid_interest']), D(flat['earned_unpaid_interest']))
        self.assertEqual(flat['interest_method'], 'initial_balance')

    def test_no_interest_after_financed_balance_is_repaid(self):
        payoff_day = self.start + timedelta(days=14)
        owed = LoanService.money(X + DAILY * 14)
        result = self.quote(60, [Event(payoff_day, 'r1', 'receipt', owed)])
        self.assertEqual(result['payoff_today'], '0.00')
        self.assertEqual(result['earned_unpaid_interest'], '0.00')

    def test_schedule_total_is_flat_on_x_for_the_term(self):
        total = LoanService.calculate_schedule_total(principal_balance=X, annual_rate_percent=D('35'),
                                                     start_date=None, num_payments=6, frequency_days=14,
                                                     interest_base=X)
        self.assertEqual(total, D('918.47'))  # 850 + 0.8150/day * 84 days


@override_settings(SANDBOX_MODE=True)
class FlatInterestScheduleTests(TestCase):
    def setUp(self):
        self.lender = Lender.objects.create(name='Flat', slug='flat')
        self.customer = Customer.objects.create(lender=self.lender, first_name='Flat', last_name='Rate',
                                                email='flat@example.test', phone='4165550123', province='ON',
                                                status='active')
        connection = BankConnection.objects.create(customer=self.customer)
        self.account = BankAccount.objects.create(connection=connection, customer=self.customer, external_id='a1',
                                                  name='Chq', transit_number='00011', institution_number='001',
                                                  account_number='1234567', use_for_eft_collections=True)
        self.formula = LoanFormula.objects.create(lender=self.lender, name='F', principal_amount=D('500'),
                                                  brokerage_percent=D('70'), repayment_percent=D('35'),
                                                  default_number_of_payments=6, default_frequency_days=14)

    def make_loan(self, method=Loan.INTEREST_INITIAL_BALANCE, funded_days_ago=0):
        base = X if method == Loan.INTEREST_INITIAL_BALANCE else None
        total = LoanService.calculate_schedule_total(principal_balance=X, annual_rate_percent=D('35'),
                                                     start_date=None, num_payments=6, frequency_days=14,
                                                     interest_base=base)
        # Every write goes through the after-commit hook, as in a real request.
        with self.captureOnCommitCallbacks(execute=True):
            loan = Loan.objects.create(customer=self.customer, formula=self.formula, principal=D('500'),
                                       fee=total - D('500'), total_amount=total, balance=total,
                                       pricing_brokerage_percent=D('70'), pricing_interest_percent=D('35'),
                                       pricing_number_of_payments=6, pricing_frequency_days=14,
                                       schedule_frequency='bi-weekly', status='pending_funding', is_active=True,
                                       bank_account=self.account, collections_account=self.account,
                                       interest_method=method)
            first = timezone.localdate() + timedelta(days=14 - funded_days_ago)
            LoanService.generate_payment_schedule(loan=loan, num_payments=6,
                                                  payment_amount=LoanService.money(total / 6),
                                                  start_date=first, frequency_days=14)
            loan.fund('eft', 'TEST')
            Loan.objects.filter(pk=loan.pk).update(funded_at=timezone.now() - timedelta(days=funded_days_ago))
        loan.refresh_from_db()
        return loan

    def open_rows(self, loan):
        return list(loan.payments.filter(status__in=OPEN).order_by('scheduled_date', 'created_at'))

    def assert_schedule_ends_at_zero(self, loan):
        projection = LoanService.projected_open_payment_allocations(loan)
        rows = [p for p in self.open_rows(loan) if not LoanService.is_deferral_fee_payment(p)]
        self.assertTrue(rows)
        self.assertEqual(projection[str(rows[-1].pk)]['balance_after'], '0.00')
        self.assertTrue(all(D(v['credit']) == 0 for v in projection.values()))
        protected = set(LoanService._protected_in_flight_payments(loan).values_list('pk', flat=True))
        editable = [p.amount for p in rows if p.pk not in protected
                    and not LoanService.is_non_installment_fee_payment(p)]
        if editable:
            self.assertLessEqual(max(editable) - min(editable), D('0.01'))
        self.assertEqual(loan.balance, sum((p.amount for p in rows), D('0')))

    def test_new_applications_use_decreasing_balance_interest_and_legacy_loans_stay_legacy(self):
        self.assertEqual(Loan(principal=D('100')).interest_method, Loan.INTEREST_REMAINING_BALANCE)
        LoanFormula.objects.filter(pk=self.formula.pk).update(is_default=True)
        loan = LoanService.create_initial_application(self.customer)
        self.assertEqual(loan.interest_method, Loan.INTEREST_REMAINING_BALANCE)

    def test_funding_trues_up_to_actual_term_and_ends_at_zero(self):
        loan = self.make_loan()
        self.assert_schedule_ends_at_zero(loan)
        last = self.open_rows(loan)[-1].scheduled_date
        days = (last - timezone.localtime(loan.funded_at).date()).days
        self.assertAlmostEqual(loan.total_amount, LoanService.money(X + DAILY * days), delta=D('0.05'))

    def test_nsf_adds_fee_plus_flat_interest_for_the_extra_days(self):
        from loans.zumrails import apply_collection_failure
        loan = self.make_loan()
        before_total, before_last = loan.total_amount, self.open_rows(loan)[-1].scheduled_date
        first = self.open_rows(loan)[0]
        with self.captureOnCommitCallbacks(execute=True):
            first.status = 'pending'
            first.save(update_fields=['status'])
            collection = CollectionPayment.objects.create(loan=loan, payment=first, amount=first.amount,
                                                          status='processing', initiated_at=timezone.now())
        with self.captureOnCommitCallbacks(execute=True):
            apply_collection_failure(collection, reason='EftFailedInsufficientFunds')
        loan.refresh_from_db()
        self.assert_schedule_ends_at_zero(loan)
        extra_days = (self.open_rows(loan)[-1].scheduled_date - before_last).days
        self.assertGreater(extra_days, 0)
        expected = before_total + D('50.00') + DAILY * extra_days
        self.assertAlmostEqual(loan.total_amount, expected, delta=D('0.10'))
        self.assertEqual(loan.charges.filter(kind='nsf').count(), 1)

    def test_deferral_adds_flat_interest_for_extra_days_and_separate_fee(self):
        loan = self.make_loan()
        before_total, before_last = loan.total_amount, self.open_rows(loan)[-1].scheduled_date
        target = self.open_rows(loan)[1]
        with self.captureOnCommitCallbacks(execute=True):
            LoanService.defer_scheduled_payment(target)
        loan.refresh_from_db()
        self.assert_schedule_ends_at_zero(loan)
        fees = [p for p in self.open_rows(loan) if LoanService.is_deferral_fee_payment(p)]
        self.assertEqual([p.amount for p in fees], [D('35.00')])
        extra_days = (self.open_rows(loan)[-1].scheduled_date - before_last).days
        self.assertAlmostEqual(loan.total_amount, before_total + DAILY * extra_days, delta=D('0.10'))

    def test_early_payoff_owes_only_interest_earned_so_far(self):
        loan = self.make_loan(funded_days_ago=3)
        payoff = D(LoanService.daily_payoff_breakdown(loan)['payoff_today'])
        self.assertEqual(payoff, LoanService.money(X + DAILY * 3))
        with self.captureOnCommitCallbacks(execute=True):
            LoanService.record_payment(loan, payoff, 'etransfer')
        loan.refresh_from_db()
        self.assertEqual(loan.status, 'paid_off')
        self.assertFalse(loan.payments.filter(status__in=('scheduled', 'unscheduled')).exists())
        from loans.accounting import account_payload
        self.assertEqual(account_payload(loan)['breakdown']['unapplied_credit'], '0.00')

    def test_no_collection_or_nsf_fee_once_nothing_is_owed(self):
        from loans.zumrails import CollectionService, apply_collection_failure
        loan = self.make_loan(funded_days_ago=1)
        row = self.open_rows(loan)[0]
        payoff = D(LoanService.daily_payoff_breakdown(loan)['payoff_today'])
        with self.captureOnCommitCallbacks(execute=True):
            LoanService.record_payment(loan, payoff, 'etransfer')
        loan.refresh_from_db()
        self.assertEqual(loan.status, 'paid_off')
        # A new debit is refused once nothing is owed.
        with self.assertRaises(ValueError):
            CollectionService.initiate(loan=loan, amount=row.amount, payment=row, user=None)
        # A debit that was already out (sent before payoff) bounces: no fee, nothing scheduled.
        with self.captureOnCommitCallbacks(execute=True):
            stray = CollectionPayment.objects.create(loan=loan, payment=row, amount=row.amount,
                                                     status='processing', initiated_at=timezone.now())
            apply_collection_failure(stray, reason='EftFailedInsufficientFunds')
        loan.refresh_from_db()
        self.assertFalse(loan.charges.exists())
        self.assertFalse(loan.payments.filter(notes__contains='Collection failure').exists())
        self.assertFalse(loan.payments.filter(status__in=('scheduled', 'unscheduled')).exists())

    def test_returned_payoff_restores_balance_and_stops_without_fee(self):
        from loans.zumrails import apply_collection_failure
        loan = self.make_loan()
        payoff = D(LoanService.daily_payoff_breakdown(loan)['payoff_today'])
        row = self.open_rows(loan)[0]
        with self.captureOnCommitCallbacks(execute=True):
            collection = CollectionPayment.objects.create(loan=loan, payment=row, amount=payoff, status='completed',
                                                          initiated_at=timezone.now(), settled_at=timezone.now())
            row.amount = payoff
            row.save(update_fields=['amount'])
            row.complete()
            loan.refresh_from_db()
            loan.apply_payment(payoff)
        loan.refresh_from_db()
        self.assertEqual(loan.status, 'paid_off')
        with self.captureOnCommitCallbacks(execute=True):
            apply_collection_failure(collection, reason='EftFailedInsufficientFunds', status='returned')
        loan.refresh_from_db()
        self.assertEqual(loan.status, 'stopped')
        self.assertFalse(loan.charges.exists())

    def test_legacy_loans_keep_their_signed_schedule(self):
        loan = self.make_loan(method=Loan.INTEREST_REMAINING_BALANCE)
        amounts = [p.amount for p in self.open_rows(loan)]
        with self.captureOnCommitCallbacks(execute=True):
            LoanService.schedule_loan_true_up(loan.pk)
        loan.refresh_from_db()
        self.assertEqual([p.amount for p in self.open_rows(loan)], amounts)
        self.assertEqual(LoanService._deferral_extra_interest(loan, 14) > 0, True)

    def test_balance_column_is_one_running_total_ending_at_zero(self):
        loan = self.make_loan(funded_days_ago=2)
        rows = self.open_rows(loan)
        data = CustomerLoanPaymentSerializer(rows, many=True, context={}).data
        balances = [D(str(r['balance_after'])) for r in data]
        payoff = D(LoanService.daily_payoff_breakdown(loan)['payoff_today'])
        self.assertLess(balances[0], payoff)
        self.assertEqual(balances, sorted(balances, reverse=True))
        self.assertEqual(balances[-1], D('0.00'))

    def test_editing_a_recorded_payment_cannot_overpay(self):
        loan = self.make_loan(funded_days_ago=1)
        payoff = D(LoanService.daily_payoff_breakdown(loan)['payoff_today'])
        with self.captureOnCommitCallbacks(execute=True):
            payment = LoanService.record_payment(loan, payoff - D('20.00'), 'etransfer')
        with self.assertRaisesMessage(ValueError, 'would be overpaid'):
            LoanService.update_recorded_payment(payment, amount=payoff + D('10.00'))

    def test_same_day_nsf_fee_shows_before_the_payoff_that_paid_it(self):
        from loans.accounting import account_payload
        from loans.zumrails import apply_collection_failure
        loan = self.make_loan(funded_days_ago=1)
        first = self.open_rows(loan)[0]
        with self.captureOnCommitCallbacks(execute=True):
            first.status = 'pending'
            first.save(update_fields=['status'])
            collection = CollectionPayment.objects.create(loan=loan, payment=first, amount=first.amount,
                                                          status='processing', initiated_at=timezone.now())
            apply_collection_failure(collection, reason='EftFailedInsufficientFunds')
        loan.refresh_from_db()
        payoff = D(LoanService.daily_payoff_breakdown(loan)['payoff_today'])
        with self.captureOnCommitCallbacks(execute=True):
            LoanService.record_payment(loan, payoff, 'etransfer')
        loan.refresh_from_db()
        kinds = [row['kind'] for row in account_payload(loan)['transactions']]
        self.assertLess(kinds.index('fee'), kinds.index('receipt'))
        self.assertEqual(kinds.index('attempt') + 1, kinds.index('fee'))
        self.assertEqual(account_payload(loan)['transactions'][-1]['balance_after'], '0.00')
