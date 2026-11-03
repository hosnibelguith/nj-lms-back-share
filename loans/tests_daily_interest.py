from datetime import date, timedelta
from decimal import Decimal as D
from django.test import SimpleTestCase
from .daily_interest import Event, calculate


class DailyInterestTests(SimpleTestCase):
    start = date(2026, 1, 1)

    def quote(self, days=30, events=(), principal='1000', brokerage='0', rate='36.5'):
        return calculate(principal=D(principal), brokerage=D(brokerage), annual_rate=D(rate),
                         funded_date=self.start, as_of=self.start + timedelta(days=days), events=events)

    def test_annual_example(self):
        result = self.quote(14, principal='500', brokerage='350', rate='29')
        self.assertEqual(result['earned_unpaid_interest'], '9.45')
        self.assertEqual(result['payoff_today'], '859.45')

    def test_partial_receipt_pays_fees_then_earned_interest(self):
        day = self.start + timedelta(days=30)
        result = self.quote(events=[Event(day, 'fee', 'fee', D('50')),
                                    Event(day, 'receipt', 'receipt', D('60'))])
        self.assertEqual(result['unpaid_nsf_fees'], '0.00')
        self.assertEqual(result['earned_unpaid_interest'], '20.00')
        self.assertEqual(result['remaining_cash_principal'], '1000.00')
        self.assertEqual(result['payoff_today'], '1020.00')

    def test_fees_and_unpaid_interest_do_not_compound(self):
        result = self.quote(60, events=[Event(self.start, 'fee', 'fee', D('50'))])
        self.assertEqual(result['earned_unpaid_interest'], '60.00')
        self.assertEqual(result['payoff_today'], '1110.00')

    def test_daily_timeline_explains_interest_and_keeps_posted_fee(self):
        result = calculate(
            principal=D('500'), brokerage=D('350'), annual_rate=D('29'),
            funded_date=self.start, as_of=self.start + timedelta(days=3),
            events=[Event(self.start + timedelta(days=1), 'nsf', 'fee', D('50'))],
            include_timeline=True,
        )
        self.assertEqual(len(result['interest_timeline']), 3)
        self.assertEqual(
            [row['date'] for row in result['interest_timeline']],
            ['2026-01-01', '2026-01-02', '2026-01-03'],
        )
        self.assertEqual(result['unpaid_nsf_fees'], '50.00')
        self.assertEqual(result['payoff_today'], '902.03')

    def test_payment_reduces_interest_base_from_effective_day(self):
        day = self.start + timedelta(days=10)
        result = self.quote(20, events=[Event(day, 'receipt', 'receipt', D('510'))])
        self.assertEqual(result['remaining_cash_principal'], '500.00')
        self.assertEqual(result['earned_unpaid_interest'], '5.00')
        self.assertEqual(result['payoff_today'], '505.00')

    def test_duplicate_receipt_and_return_are_applied_once(self):
        receipt = Event(self.start + timedelta(days=10), 'receipt', 'receipt', D('510'))
        returned = Event(self.start + timedelta(days=20), 'return', 'reversal', D('510'), 'receipt')
        result = self.quote(40, events=[returned, receipt, receipt, returned])
        self.assertEqual(result['remaining_cash_principal'], '1000.00')
        self.assertEqual(result['earned_unpaid_interest'], '35.00')
        self.assertEqual(result['payoff_today'], '1035.00')

    def test_future_event_does_not_change_current_quote(self):
        result = self.quote(events=[Event(self.start + timedelta(days=31), 'future', 'receipt', D('1000'))])
        self.assertEqual(result['payoff_today'], '1030.00')

    def test_funded_brokerage_is_paid_before_cash_principal(self):
        result = self.quote(0, principal='500', brokerage='350',
                            events=[Event(self.start, 'receipt', 'receipt', D('100'))])
        self.assertEqual(result['remaining_financed_brokerage'], '250.00')
        self.assertEqual(result['remaining_cash_principal'], '500.00')

    def test_sandbox_copied_history_september_nsf_october_receipt(self):
        # Financial-only fixture from sandbox loan 77d657df (no customer PII).
        result = calculate(
            principal=D('300'), brokerage=D('210'), annual_rate=D('29'),
            funded_date=date(2026, 9, 9), as_of=date(2026, 10, 14),
            events=[Event(date(2026, 9, 21), 'nsf', 'fee', D('50')),
                    Event(date(2026, 10, 7), 'receipt', 'receipt', D('131.05'))],
        )
        self.assertEqual(result['remaining_cash_principal'], '300.00')
        self.assertEqual(result['remaining_financed_brokerage'], '140.30')
        self.assertEqual(result['earned_unpaid_interest'], '2.45')
        self.assertEqual(result['unpaid_nsf_fees'], '0.00')
        self.assertEqual(result['payoff_today'], '442.75')

    def test_balance_snapshots_preserve_credit_and_reversal(self):
        result = self.quote(0, events=[
            Event(self.start, 'paid', 'receipt', D('1100'), sequence='1'),
            Event(self.start, 'fee', 'fee', D('50'), sequence='2'),
            Event(self.start, 'return', 'reversal', D('1100'), 'paid', sequence='3'),
        ])
        self.assertEqual(
            [(row['balance_before'], row['balance_after']) for row in result['account_history']],
            [('1000.00', '0.00'), ('0.00', '0.00'), ('0.00', '1050.00')],
        )
