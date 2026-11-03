"""Capital, interest, and open-installment rules.

Interest accrues only on cash principal plus financed brokerage. NSF fees and
interest already earned do not earn interest. Open installments stay at the
regular amount, with only the last payment different.
"""
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import Customer, Lender, User
from loans.daily_interest import Event, calculate
from loans.models import CollectionPayment, Loan, LoanFormula, Payment
from loans.services import LoanService


class AllocationOrderTests(APITestCase):
    def test_spec_examples_fees_and_interest_before_principal(self):
        start = date(2026, 1, 1)
        # Financed brokerage accrues; a fee added the same day does not.
        grown = calculate(
            principal=Decimal('500'), brokerage=Decimal('350'), annual_rate=Decimal('0'),
            funded_date=start, as_of=start, events=[Event(start, 'fee', 'fee', Decimal('50'))],
        )
        self.assertEqual(grown['payoff_today'], '900.00')
        self.assertEqual(grown['daily_interest'], '0.00')

        # Partial payment below outstanding fees and interest does not touch principal.
        day = start + timedelta(days=30)
        partial = calculate(
            principal=Decimal('500'), brokerage=Decimal('350'), annual_rate=Decimal('36.5'),
            funded_date=start, as_of=day,
            events=[Event(day, 'fee', 'fee', Decimal('50')),
                    Event(day, 'pay', 'receipt', Decimal('40'))],
        )
        # 850 * 36.5% / 365 * 30 = 25.50 interest. Fee 50. Payment 40 leaves fee 10 and interest 25.50.
        self.assertEqual(partial['unpaid_nsf_fees'], '10.00')
        self.assertEqual(partial['earned_unpaid_interest'], '25.50')
        self.assertEqual(partial['remaining_financed_brokerage'], '350.00')
        self.assertEqual(partial['remaining_cash_principal'], '500.00')
        self.assertEqual(partial['payoff_today'], '885.50')

        # Payment above fees and interest reduces financed principal only by the remainder.
        larger = calculate(
            principal=Decimal('500'), brokerage=Decimal('350'), annual_rate=Decimal('36.5'),
            funded_date=start, as_of=day,
            events=[Event(day, 'fee', 'fee', Decimal('50')),
                    Event(day, 'pay', 'receipt', Decimal('100'))],
        )
        self.assertEqual(larger['unpaid_nsf_fees'], '0.00')
        self.assertEqual(larger['earned_unpaid_interest'], '0.00')
        self.assertEqual(larger['remaining_financed_brokerage'], '325.50')
        self.assertEqual(larger['remaining_cash_principal'], '500.00')

    def test_interest_does_not_compound_and_fees_do_not_accrue(self):
        start = date(2026, 1, 1)
        result = calculate(
            principal=Decimal('850'), brokerage=Decimal('0'), annual_rate=Decimal('36.5'),
            funded_date=start, as_of=start + timedelta(days=60),
            events=[Event(start, 'fee', 'fee', Decimal('50'))],
        )
        # 850 * 0.1% * 60 = 51. A fee must not become 850+50 earning interest, and
        # the first day's interest must not earn interest of its own.
        self.assertEqual(result['earned_unpaid_interest'], '51.00')
        self.assertEqual(result['unpaid_nsf_fees'], '50.00')
        self.assertEqual(result['payoff_today'], '951.00')

    def test_principal_first_reduces_financed_balance_before_fees(self):
        start = date(2026, 1, 1)
        day = start + timedelta(days=30)
        result = calculate(
            principal=Decimal('500'), brokerage=Decimal('350'), annual_rate=Decimal('36.5'),
            funded_date=start, as_of=day, application_order='principal_first',
            events=[Event(day, 'fee', 'fee', Decimal('50')),
                    Event(day, 'pay', 'receipt', Decimal('40'))],
        )
        self.assertEqual(result['allocation_order'], [
            'financed_brokerage', 'cash_principal', 'nsf_fees', 'earned_interest',
        ])
        self.assertEqual(result['remaining_financed_brokerage'], '310.00')
        self.assertEqual(result['remaining_cash_principal'], '500.00')
        self.assertEqual(result['unpaid_nsf_fees'], '50.00')
        self.assertEqual(result['earned_unpaid_interest'], '25.50')

    def test_return_dated_before_its_receipt_does_not_fail_the_quote(self):
        start = date(2026, 1, 1)
        receipt = Event(start + timedelta(days=20), 'receipt', 'receipt', Decimal('100'))
        returned = Event(start + timedelta(days=10), 'return', 'reversal', Decimal('100'), 'receipt')
        result = calculate(
            principal=Decimal('500'), brokerage=Decimal('0'), annual_rate=Decimal('0'),
            funded_date=start, as_of=start + timedelta(days=30),
            events=[returned, receipt],
        )
        self.assertEqual(result['remaining_cash_principal'], '500.00')
        self.assertEqual(result['payoff_today'], '500.00')


class OpenInstallmentShapeTests(APITestCase):
    def setUp(self):
        self.lender = Lender.objects.create(
            name='Allocation Lender', slug='allocation-lender',
            payment_application_order='fees_interest_first',
        )
        self.staff = User.objects.create_user(
            lender=self.lender, email='allocation@example.com', password='password123',
            full_name='Allocation Agent', user_type='staff', is_staff=True, permission_level=4,
        )
        self.customer = Customer.objects.create(
            lender=self.lender, first_name='Yan', last_name='Charest',
            email='yan.charest@example.com', phone='4165550140', province='ON', status='active',
        )
        self.formula = LoanFormula.objects.create(
            lender=self.lender, name='Allocation 400', principal_amount=Decimal('400.00'),
            brokerage_percent=Decimal('70.00'), repayment_percent=Decimal('29.00'),
            default_number_of_payments=8, default_frequency_days=14, is_active=True,
        )
        funded = timezone.make_aware(datetime(2026, 9, 10, 15, 0))
        self.loan = Loan.objects.create(
            customer=self.customer, formula=self.formula, principal=Decimal('400.00'),
            fee=Decimal('559.40'), total_amount=Decimal('959.40'), balance=Decimal('959.40'),
            status='active', is_active=True, funded_at=funded,
            pricing_brokerage_percent=Decimal('70.00'),
            pricing_interest_percent=Decimal('29.00'),
            pricing_number_of_payments=8, pricing_frequency_days=14,
            schedule_frequency='bi-weekly',
        )
        self.client.force_authenticate(self.staff)

    def _installment(self, amount, *, days, status='scheduled', notes=''):
        return Payment.objects.create(
            loan=self.loan, amount=Decimal(amount), type='scheduled', status=status,
            scheduled_date=date(2026, 9, 17) + timedelta(days=days), notes=notes,
            processed_at=timezone.now() if status == 'completed' else None,
            failure_reason='Non-sufficient funds' if status == 'nsf' else '',
        )

    def _fail(self, payment, when):
        return CollectionPayment.objects.create(
            loan=self.loan, payment=payment, amount=payment.amount, status='failed',
            failure_reason='Non-sufficient funds',
            returned_at=timezone.make_aware(datetime.combine(when, datetime.min.time())),
            initiated_at=timezone.make_aware(datetime.combine(when, datetime.min.time())),
        )

    def _open_amounts(self):
        return [
            payment.amount
            for payment in self.loan.payments.exclude(status='cancelled')
            .filter(status__in=('scheduled', 'unscheduled'))
            .order_by('scheduled_date', 'created_at', 'id')
            if not LoanService.is_deferral_fee_payment(payment)
        ]

    def _assert_regular_then_one_remainder(self):
        amounts = self._open_amounts()
        self.assertGreaterEqual(len(amounts), 1)
        cap = LoanService.regular_installment_amount(self.loan)
        self.assertTrue(all(amount == cap for amount in amounts[:-1]), amounts)
        self.assertGreater(amounts[-1], Decimal('0'))
        self.assertLessEqual(amounts[-1], cap)
        self.assertEqual(
            sum(amounts, Decimal('0.00')),
            LoanService.money(self.loan.balance),
        )

    def _seed_regular_schedule(self):
        rows = [self._installment('140.54', days=14 * index) for index in range(6)]
        rows.append(self._installment('15.62', days=14 * 6))
        # 140.54 * 6 + 15.62 = 858.86. Tests that add NSF adjust the balance.
        self.loan.balance = Decimal('858.86')
        self.loan.total_amount = Decimal('858.86')
        self.loan.save(update_fields=['balance', 'total_amount'])
        return rows

    def test_screenshot_stub_is_repacked_to_regular_payments(self):
        """15.62 then a 140.54 fee bucket then 50.54 becomes 140.54s and one last payment."""
        rows = [self._installment('140.54', days=14 * index) for index in range(3)]
        rows.append(self._installment('15.62', days=14 * 3))
        rows.append(self._installment(
            '140.54', days=14 * 6,
            notes=(
                f'{LoanService.COLLECTION_FAILURE_FEE_NOTE}\n'
                'Collection failure id: 11111111-1111-1111-1111-111111111111\n'
                'NSF fee: $50.00\nExtension interest: $90.54'
            ),
        ))
        rows.append(self._installment(
            '50.54', days=14 * 8,
            notes=(
                f'{LoanService.COLLECTION_FAILURE_FEE_NOTE}\n'
                'Collection failure id: 11111111-1111-1111-1111-111111111111\n'
                'NSF fee: $50.00\nExtension interest: $90.54'
            ),
        ))
        self.loan.balance = Decimal('628.32')
        self.loan.total_amount = Decimal('959.40')
        self.loan.status = 'defaulted'
        self.loan.save(update_fields=['balance', 'total_amount', 'status'])

        from loans.collection_state import interac_arrangement
        interac_arrangement(self.loan, self.staff)
        self.loan.refresh_from_db()
        amounts = self._open_amounts()
        self.assertEqual(amounts, [
            Decimal('140.54'), Decimal('140.54'), Decimal('140.54'),
            Decimal('140.54'), Decimal('66.16'),
        ])
        self.assertEqual(sum(amounts, Decimal('0.00')), Decimal('628.32'))
        self.assertTrue(self.loan.payments.filter(status='unscheduled').exists())
        self.assertFalse(
            self.loan.payments.filter(status='scheduled').exists()
        )

    def test_completed_nsf_sequences_keep_one_fee_per_failure_and_a_regular_tail(self):
        rows = self._seed_regular_schedule()
        # completed, nsf, nsf, completed, nsf
        rows[0].status = 'completed'
        rows[0].processed_at = timezone.now()
        rows[0].save(update_fields=['status', 'processed_at'])
        self.loan.balance -= rows[0].amount
        self.loan.save(update_fields=['balance'])

        first_nsf = rows[1]
        first_nsf.status = 'nsf'
        first_nsf.save(update_fields=['status'])
        first_collection = self._fail(first_nsf, date(2026, 10, 1))
        LoanService.apply_collection_failure_fee(first_collection, reason='Non-sufficient funds')

        second = rows[2]
        second.refresh_from_db()
        second.status = 'nsf'
        second.save(update_fields=['status'])
        second_collection = self._fail(second, date(2026, 10, 15))
        LoanService.apply_collection_failure_fee(second_collection, reason='Non-sufficient funds')

        self.loan.refresh_from_db()
        payoff, _unused = LoanService.payoff_today_amount(self.loan, as_of_date=date(2026, 10, 16))
        self.assertIsNotNone(payoff)
        # A completed Interac payment after two NSFs must not duplicate fees or throw.
        received = min(Decimal('140.54'), self.loan.balance)
        LoanService.record_payment(
            self.loan, received, 'etransfer',
            received_date=timezone.localdate(), user=self.staff,
        )

        third = self.loan.payments.filter(status='scheduled').order_by('scheduled_date').first()
        if third is None:
            third = self.loan.payments.filter(status='unscheduled').order_by('scheduled_date').first()
        self.assertIsNotNone(third)
        third.status = 'nsf'
        third.save(update_fields=['status'])
        third_collection = self._fail(third, timezone.localdate())
        LoanService.apply_collection_failure_fee(third_collection, reason='Non-sufficient funds')

        self.loan.refresh_from_db()
        fee_ids = set()
        for payment in self.loan.payments.exclude(status='cancelled'):
            fee_ids.update(LoanService._collection_failure_ids_from_payment(payment))
        self.assertEqual(fee_ids, {
            str(first_collection.id), str(second_collection.id), str(third_collection.id),
        })
        self.assertEqual(
            self.loan.payments.filter(notes__contains='NSF fee: $').values_list(
                'notes', flat=True,
            ).count() >= 1,
            True,
        )
        self._assert_regular_then_one_remainder()
        breakdown = LoanService.daily_payoff_breakdown(self.loan)
        self.assertTrue(breakdown['daily_payoff_available'])
        self.assertEqual(
            Decimal(breakdown['payoff_today']),
            LoanService.money(
                Decimal(breakdown['remaining_cash_principal'])
                + Decimal(breakdown['remaining_financed_brokerage'])
                + Decimal(breakdown['earned_unpaid_interest'])
                + Decimal(breakdown['unpaid_nsf_fees'])
                - Decimal(breakdown['unapplied_credit'])
            ),
        )
        # The NSF fee is still owed or was paid, but it is not inside the interest base.
        self.assertEqual(
            Decimal(breakdown['daily_interest']),
            LoanService.money(
                (
                    Decimal(breakdown['remaining_cash_principal'])
                    + Decimal(breakdown['remaining_financed_brokerage'])
                ) * Decimal('29') / Decimal('36500')
            ),
        )

    def test_single_nsf_and_single_completed_do_not_leave_a_middle_stub(self):
        rows = self._seed_regular_schedule()
        missed = rows[0]
        missed.status = 'nsf'
        missed.save(update_fields=['status'])
        LoanService.apply_collection_failure_fee(
            self._fail(missed, date(2026, 9, 17)), reason='Non-sufficient funds',
        )
        self.loan.refresh_from_db()
        self._assert_regular_then_one_remainder()

        rows[1].refresh_from_db()
        # Mark the next real installment completed without going through Zum.
        completed = self.loan.payments.filter(status__in=('scheduled', 'unscheduled')).order_by(
            'scheduled_date', 'id',
        ).first()
        completed.status = 'completed'
        completed.processed_at = timezone.now()
        completed.save(update_fields=['status', 'processed_at'])
        self.loan.balance -= completed.amount
        self.loan.save(update_fields=['balance'])
        LoanService._align_scheduled_payments_to_balance(self.loan)
        self.loan.refresh_from_db()
        self._assert_regular_then_one_remainder()

    def test_lender_setting_switches_payoff_allocation(self):
        self._seed_regular_schedule()
        missed = self.loan.payments.order_by('scheduled_date').first()
        missed.status = 'nsf'
        missed.save(update_fields=['status'])
        self._fail(missed, date(2026, 9, 17))
        Payment.objects.create(
            loan=self.loan, amount=Decimal('40.00'), type='etransfer', status='completed',
            scheduled_date=date(2026, 10, 1), original_date=date(2026, 10, 1),
            processed_at=timezone.make_aware(datetime(2026, 10, 1, 12, 0)),
        )
        self.loan.balance = Decimal('818.86')
        self.loan.save(update_fields=['balance'])
        fees_first = LoanService.daily_payoff_breakdown(self.loan, as_of_date=date(2026, 10, 2))
        self.lender.payment_application_order = 'principal_first'
        self.lender.save(update_fields=['payment_application_order'])
        principal_first = LoanService.daily_payoff_breakdown(self.loan, as_of_date=date(2026, 10, 2))
        self.assertEqual(fees_first['allocation_order'][0], 'nsf_fees')
        self.assertEqual(principal_first['allocation_order'][0], 'financed_brokerage')
        self.assertEqual(fees_first['account_history'], principal_first['account_history'])
        self.assertEqual(fees_first['payoff_today'], principal_first['payoff_today'])
        self.assertEqual(
            Decimal(fees_first['remaining_cash_principal'])
            + Decimal(fees_first['remaining_financed_brokerage']),
            Decimal(principal_first['remaining_cash_principal'])
            + Decimal(principal_first['remaining_financed_brokerage']),
        )
        response = self.client.patch(
            '/api/loans/lending-settings/',
            {
                'nsf_fee_amount': '50.00',
                'brokerage_percent': '70.00',
                'interest_percent': '29.00',
                'payment_application_order': 'principal_first',
            },
            format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['payment_application_order'], 'principal_first')
