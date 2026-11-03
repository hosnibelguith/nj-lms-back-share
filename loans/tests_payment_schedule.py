from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import Customer, Lender, User
from banking.models import BankAccount, BankConnection
from loans.business_calendar import (
    INSTRUCTION_SEND_TIME,
    MANAGED_HOLIDAY_YEARS,
    add_calendar_months,
    instruction_send_at,
    is_instruction_send_ready,
    previous_business_day,
)
from loans.models import BankHoliday, Loan, LoanFormula, Payment
from loans.services import LoanService
from loans.tasks import process_scheduled_payments


TORONTO = ZoneInfo("America/Toronto")


def toronto_dt(year, month, day, hour, minute=0):
    return timezone.make_aware(datetime(year, month, day, hour, minute), TORONTO)


@override_settings(TIME_ZONE="America/Toronto", USE_TZ=True)
class PaymentScheduleDateLogicTests(APITestCase):
    def setUp(self):
        lender = Lender.objects.create(name='Schedule tests', slug='schedule-tests')
        self.staff = User.objects.create_user(
            lender=lender,
            email="holiday-agent@example.com",
            password="password123",
            full_name="Holiday Agent",
            user_type="staff",
            is_staff=True,
            permission_level=4,
        )
        self.customer = Customer.objects.create(
            lender=lender,
            first_name="Holiday",
            last_name="Customer",
            email="holiday-customer@example.com",
            phone="4165550100",
            province="ON",
            status="active",
        )
        self.formula = LoanFormula.objects.create(
            name="Holiday Formula 500",
            principal_amount=Decimal("500.00"),
            brokerage_percent=Decimal("70.00"),
            repayment_percent=Decimal("35.00"),
            default_number_of_payments=4,
            default_frequency_days=14,
            is_active=True,
        )
        self.loan = Loan.objects.create(
            customer=self.customer,
            principal=Decimal("500.00"),
            fee=Decimal("350.00"),
            total_amount=Decimal("850.00"),
            balance=Decimal("850.00"),
            status="active",
            formula=self.formula,
            is_active=True,
        )
        self.client.force_authenticate(user=self.staff)

    def test_saturday_and_sunday_move_to_friday(self):
        saturday = date(2026, 5, 16)
        sunday = date(2026, 5, 17)
        self.assertEqual(previous_business_day(saturday), date(2026, 5, 15))
        self.assertEqual(previous_business_day(sunday), date(2026, 5, 15))

    def test_monday_holiday_moves_to_previous_friday(self):
        BankHoliday.objects.create(date=date(2026, 6, 15), name="Test Holiday")
        self.assertEqual(previous_business_day(date(2026, 6, 15)), date(2026, 6, 12))

    def test_never_moves_payment_forward(self):
        friday = date(2026, 5, 15)
        self.assertEqual(previous_business_day(friday), friday)
        BankHoliday.objects.create(date=friday, name="Friday holiday")
        self.assertEqual(previous_business_day(friday), date(2026, 5, 14))
        self.assertLess(previous_business_day(friday), friday)

    def test_monthly_short_month_uses_last_day_then_adjusts(self):
        self.assertEqual(add_calendar_months(date(2026, 1, 31), 1), date(2026, 2, 28))
        payments = LoanService.generate_payment_schedule(
            self.loan,
            num_payments=3,
            payment_amount=Decimal("200.00"),
            start_date=date(2026, 1, 31),
            frequency_days=30,
            schedule_total=Decimal("600.00"),
        )
        self.assertEqual(payments[0].original_date, date(2026, 1, 31))
        self.assertEqual(payments[0].scheduled_date, date(2026, 1, 30))  # Sat -> Fri
        self.assertEqual(payments[1].original_date, date(2026, 2, 28))
        self.assertEqual(payments[1].scheduled_date, date(2026, 2, 27))  # Sat -> Fri
        self.assertEqual(payments[2].original_date, date(2026, 3, 31))
        self.assertEqual(payments[2].scheduled_date, date(2026, 3, 31))  # Tuesday

    def test_weekly_cadence_stays_on_unadjusted_dates(self):
        payments = LoanService.generate_payment_schedule(
            self.loan,
            num_payments=2,
            payment_amount=Decimal("100.00"),
            start_date=date(2026, 5, 16),  # Saturday
            frequency_days=7,
            schedule_total=Decimal("200.00"),
        )
        self.assertEqual(payments[0].original_date, date(2026, 5, 16))
        self.assertEqual(payments[0].scheduled_date, date(2026, 5, 15))
        self.assertEqual(payments[1].original_date, date(2026, 5, 23))
        self.assertEqual(payments[1].scheduled_date, date(2026, 5, 22))

    def test_twice_monthly_uses_two_selected_days_independently(self):
        payments = LoanService.generate_payment_schedule(
            self.loan,
            num_payments=4,
            payment_amount=Decimal("150.00"),
            start_date=date(2026, 8, 1),
            frequency_days=15,
            schedule_total=Decimal("600.00"),
            month_days=[15, 31],
        )
        self.assertEqual(
            [payment.original_date for payment in payments],
            [
                date(2026, 8, 15),
                date(2026, 8, 31),
                date(2026, 9, 15),
                date(2026, 9, 30),
            ],
        )
        self.assertEqual(payments[1].scheduled_date, date(2026, 8, 31))
        self.assertEqual(payments[3].original_date, date(2026, 9, 30))

    def test_twice_monthly_short_month_does_not_skip_february(self):
        payments = LoanService.generate_payment_schedule(
            self.loan,
            num_payments=4,
            payment_amount=Decimal("150.00"),
            start_date=date(2026, 1, 31),
            frequency_days=15,
            schedule_total=Decimal("600.00"),
            month_days=[15, 31],
        )
        originals = [payment.original_date for payment in payments]
        self.assertEqual(originals[0], date(2026, 1, 31))
        self.assertEqual(originals[1], date(2026, 2, 15))
        self.assertEqual(originals[2], date(2026, 2, 28))
        self.assertEqual(originals[3], date(2026, 3, 15))

    def test_twice_monthly_does_not_create_duplicate_when_days_collapse(self):
        from loans.business_calendar import iter_twice_monthly_unadjusted_dates

        dates = list(
            iter_twice_monthly_unadjusted_dates(date(2026, 2, 1), 3, 30, 31)
        )
        self.assertEqual(dates[0], date(2026, 2, 28))
        self.assertEqual(dates.count(date(2026, 2, 28)), 1)
        self.assertEqual(dates[1], date(2026, 3, 30))
        self.assertEqual(dates[2], date(2026, 3, 31))

    def test_adjust_schedule_twice_monthly_requires_two_days(self):
        start_date = timezone.localdate() + timedelta(days=14)
        rejected = self.client.patch(
            f"/api/loans/{self.loan.id}/adjust-schedule/",
            {
                "payment_amount": "180.00",
                "frequency": "twice-monthly",
                "start_date": start_date.isoformat(),
            },
            format="json",
        )
        self.assertEqual(rejected.status_code, 400)

        accepted = self.client.patch(
            f"/api/loans/{self.loan.id}/adjust-schedule/",
            {
                "payment_amount": "180.00",
                "frequency": "twice-monthly",
                "start_date": start_date.isoformat(),
                "month_days": [15, 31],
            },
            format="json",
        )
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.schedule_frequency, "twice-monthly")
        self.assertEqual(self.loan.twice_monthly_day_1, 15)
        self.assertEqual(self.loan.twice_monthly_day_2, 31)
        customer = self.client.get(f"/api/customers/{self.customer.id}/loans/")
        self.assertEqual(customer.status_code, 200, customer.data)
        self.assertEqual(customer.data[0]["frequency"], "twice-monthly")
        self.assertEqual(customer.data[0]["twice_monthly_days"], [15, 31])

    def test_instruction_send_is_day_before_after_7pm(self):
        send_at = instruction_send_at(date(2026, 6, 12))
        self.assertEqual(send_at.date(), date(2026, 6, 11))
        self.assertEqual(send_at.timetz().replace(tzinfo=None), INSTRUCTION_SEND_TIME)
        self.assertGreater(INSTRUCTION_SEND_TIME.hour, 18)
        self.assertNotEqual(INSTRUCTION_SEND_TIME.minute, 0)

        before = toronto_dt(2026, 6, 11, 19, 0)
        after = toronto_dt(2026, 6, 11, 19, 1)
        self.assertFalse(is_instruction_send_ready(date(2026, 6, 12), at=before))
        self.assertTrue(is_instruction_send_ready(date(2026, 6, 12), at=after))

    def test_default_calendar_shifts_canada_day_and_clears_the_warning(self):
        from loans.business_calendar import canadian_bank_holidays

        closures = dict(canadian_bank_holidays(2026))
        self.assertEqual(closures[date(2026, 1, 1)], "New Year's Day")
        self.assertEqual(closures[date(2026, 4, 3)], "Good Friday")
        self.assertEqual(closures[date(2026, 5, 18)], "Victoria Day")
        self.assertEqual(closures[date(2026, 7, 1)], "Canada Day")
        self.assertEqual(closures[date(2026, 9, 7)], "Labour Day")
        self.assertEqual(closures[date(2026, 9, 30)], "National Day for Truth and Reconciliation")
        self.assertEqual(closures[date(2026, 10, 12)], "Thanksgiving")
        self.assertEqual(closures[date(2026, 11, 11)], "Remembrance Day")
        self.assertEqual(closures[date(2026, 12, 25)], "Christmas Day")
        self.assertEqual(closures[date(2026, 12, 28)], "Boxing Day")
        self.assertNotIn(date(2026, 2, 16), closures)
        self.assertNotIn(date(2026, 8, 3), closures)
        self.assertEqual(dict(canadian_bank_holidays(2027))[date(2027, 12, 27)], "Christmas Day")
        self.assertEqual(dict(canadian_bank_holidays(2027))[date(2027, 12, 28)], "Boxing Day")

        payments = LoanService.generate_payment_schedule(
            self.loan,
            num_payments=1,
            payment_amount=Decimal("100.00"),
            start_date=date(2026, 7, 1),
            frequency_days=14,
            schedule_total=Decimal("100.00"),
        )
        self.assertEqual(payments[0].original_date, date(2026, 7, 1))
        self.assertEqual(payments[0].scheduled_date, date(2026, 6, 30))
        from loans.business_calendar import years_missing_holidays
        self.assertEqual(
            years_missing_holidays([date(2026, 7, 1), date(2027, 1, 1)]),
            [],
        )
        self.assertEqual(dict(canadian_bank_holidays(2027))[date(2027, 3, 26)], "Good Friday")
        self.assertEqual(dict(canadian_bank_holidays(2028))[date(2028, 1, 3)], "New Year's Day")


@override_settings(TIME_ZONE="America/Toronto", USE_TZ=True, ZUMRAILS_DRY_RUN=True)
class ScheduledCollectionSendWindowTests(APITestCase):
    def setUp(self):
        self.customer = Customer.objects.create(
            first_name="Send",
            last_name="Window",
            email="send-window@example.com",
            phone="4165550102",
            province="ON",
            status="active",
        )
        connection = BankConnection.objects.create(
            customer=self.customer,
            login_id="login-send",
            sync_status="synced",
        )
        account = BankAccount.objects.create(
            connection=connection,
            customer=self.customer,
            external_id="acct-send",
            name="Chequing",
            type="checking",
            transit_number="12345",
            institution_number="003",
            account_number="1234567890",
            is_primary=True,
        )
        self.loan = Loan.objects.create(
            customer=self.customer,
            principal=Decimal("500.00"),
            fee=Decimal("100.00"),
            total_amount=Decimal("600.00"),
            balance=Decimal("600.00"),
            status="active",
            bank_account=account,
            collections_account=account,
            is_active=True,
        )

    @patch("loans.business_calendar.timezone.now")
    def test_does_not_send_tomorrow_before_cutoff(self, mock_now):
        mock_now.return_value = toronto_dt(2026, 6, 11, 18, 59)
        payment = Payment.objects.create(
            loan=self.loan,
            amount=Decimal("100.00"),
            scheduled_date=date(2026, 6, 12),
            status="scheduled",
        )
        result = process_scheduled_payments()
        payment.refresh_from_db()
        self.assertEqual(result["initiated"], 0)
        self.assertEqual(payment.status, "scheduled")

    @patch("loans.business_calendar.timezone.now")
    def test_sends_tomorrow_after_7pm(self, mock_now):
        mock_now.return_value = toronto_dt(2026, 6, 11, 19, 1)
        payment = Payment.objects.create(
            loan=self.loan,
            amount=Decimal("100.00"),
            scheduled_date=date(2026, 6, 12),
            status="scheduled",
        )
        result = process_scheduled_payments()
        payment.refresh_from_db()
        self.assertEqual(result["initiated"], 1)
        self.assertEqual(payment.status, "pending")


@override_settings(TIME_ZONE="America/Toronto", USE_TZ=True)
class BankHolidayCalendarApiTests(APITestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            email="calendar-agent@example.com",
            password="password123",
            full_name="Calendar Agent",
            user_type="staff",
            is_staff=True,
            permission_level=4,
        )
        self.client.force_authenticate(user=self.staff)

    def test_calendar_lists_managed_years_2026_to_2031(self):
        response = self.client.get("/api/bank-holidays/calendar/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["managed_years"], list(MANAGED_HOLIDAY_YEARS))
        self.assertEqual(response.data["min_upload_years"], 2)
        self.assertEqual(
            [row["year"] for row in response.data["years"]],
            list(MANAGED_HOLIDAY_YEARS),
        )
        self.assertEqual(response.data["instruction_send_time"], "19:01")

    def test_manual_add_is_year_scoped(self):
        response = self.client.post(
            "/api/bank-holidays/",
            {"date": "2026-06-15", "name": "Office closure"},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["year"], 2026)
        duplicate = self.client.post(
            "/api/bank-holidays/",
            {"date": "2026-07-01", "name": "Canada Day"},
            format="json",
        )
        self.assertEqual(duplicate.status_code, 400, duplicate.data)

    def test_upload_requires_at_least_two_years(self):
        response = self.client.post(
            "/api/bank-holidays/upload/",
            {
                "holidays": [
                    {"date": "2026-07-01", "name": "Canada Day"},
                    {"date": "2026-12-25", "name": "Christmas Day"},
                ]
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("at least 2 years", response.data["error"])

        ok = self.client.post(
            "/api/bank-holidays/upload/",
            {
                "holidays": [
                    {"date": "2026-07-01", "name": "Canada Day"},
                    {"date": "2027-12-25", "name": "Christmas Day"},
                ]
            },
            format="json",
        )
        self.assertEqual(ok.status_code, 200, ok.data)
        self.assertEqual(ok.data["years"], [2026, 2027])
        self.assertTrue(BankHoliday.objects.filter(date=date(2026, 7, 1)).exists())
        self.assertTrue(BankHoliday.objects.filter(date=date(2027, 12, 25)).exists())

    @patch("loans.business_calendar.timezone.now")
    def test_upload_blocked_on_january_first(self, mock_now):
        mock_now.return_value = toronto_dt(2027, 1, 1, 10, 0)
        response = self.client.post(
            "/api/bank-holidays/upload/",
            {
                "holidays": [
                    {"date": "2026-07-01", "name": "Canada Day"},
                    {"date": "2027-12-25", "name": "Christmas Day"},
                ]
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("January 1", response.data["error"])
        create = self.client.post(
            "/api/bank-holidays/",
            {"date": "2026-07-01", "name": "Canada Day"},
            format="json",
        )
        self.assertEqual(create.status_code, 400)

    def test_reject_holiday_outside_managed_years(self):
        response = self.client.post(
            "/api/bank-holidays/",
            {"date": "2025-12-25", "name": "Christmas Day"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)


class PaymentDateActivityHistoryTests(APITestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            email="activity-agent@example.com",
            password="password123",
            full_name="Activity Agent",
            user_type="staff",
            is_staff=True,
            permission_level=4,
        )
        self.customer = Customer.objects.create(
            first_name="Activity",
            last_name="Customer",
            email="activity-customer@example.com",
            phone="4165550101",
            province="ON",
            status="active",
        )
        self.loan = Loan.objects.create(
            customer=self.customer,
            principal=Decimal("500.00"),
            fee=Decimal("100.00"),
            total_amount=Decimal("600.00"),
            balance=Decimal("600.00"),
            status="active",
            is_active=True,
        )
        self.client.force_authenticate(user=self.staff)

    def test_generate_schedule_logs_weekend_date_adjustments(self):
        from activity.models import ActivityHistory

        LoanService.generate_payment_schedule(
            self.loan,
            num_payments=2,
            payment_amount=Decimal("300.00"),
            start_date=date(2026, 5, 16),
            frequency_days=7,
            schedule_total=Decimal("600.00"),
        )

        logs = list(
            ActivityHistory.objects.filter(
                loan=self.loan,
                title="Date Adjusted",
            ).order_by("created_at")
        )
        self.assertEqual(len(logs), 2)
        self.assertEqual(logs[0].created_by, "system")
        self.assertIn("2026-05-16", logs[0].description)
        self.assertIn("2026-05-15", logs[0].description)
        self.assertIn("weekend", logs[0].description)
        self.assertIn("previous business day", logs[0].description)

    def test_weekday_payment_create_does_not_log_date_adjusted(self):
        from activity.models import ActivityHistory

        Payment.objects.create(
            loan=self.loan,
            amount=Decimal("100.00"),
            scheduled_date=date(2026, 5, 15),
            original_date=date(2026, 5, 15),
            status="scheduled",
        )

        self.assertFalse(
            ActivityHistory.objects.filter(
                loan=self.loan,
                title="Date Adjusted",
            ).exists()
        )

    def test_staff_date_edit_logs_once_and_notes_business_day_shift(self):
        from activity.models import ActivityHistory

        today = timezone.localdate()
        saturday = today + timedelta(days=1)
        while saturday.weekday() != 5:
            saturday += timedelta(days=1)
        weekday = previous_business_day(saturday)

        payment = Payment.objects.create(
            loan=self.loan,
            amount=Decimal("100.00"),
            scheduled_date=weekday,
            original_date=weekday,
            status="scheduled",
        )

        LoanService.update_scheduled_payment(
            payment,
            scheduled_date=saturday,
            user=self.staff,
        )

        staff_logs = ActivityHistory.objects.filter(
            loan=self.loan,
            title="Payment Installment Updated",
        )
        system_logs = ActivityHistory.objects.filter(
            loan=self.loan,
            title="Date Adjusted",
        )
        self.assertEqual(staff_logs.count(), 1)
        self.assertEqual(system_logs.count(), 0)
        self.assertIn("previous business day", staff_logs.get().description)
        self.assertIn(str(saturday), staff_logs.get().description)
        self.assertIn(str(weekday), staff_logs.get().description)

    def test_direct_scheduled_date_change_logs_system_adjustment(self):
        from activity.models import ActivityHistory

        payment = Payment.objects.create(
            loan=self.loan,
            amount=Decimal("80.00"),
            scheduled_date=date(2026, 5, 15),
            original_date=date(2026, 5, 15),
            status="scheduled",
        )
        payment.scheduled_date = date(2026, 5, 14)
        payment.original_date = date(2026, 5, 16)
        payment.save(update_fields=["scheduled_date", "original_date"])

        log = ActivityHistory.objects.get(loan=self.loan, title="Date Adjusted")
        self.assertEqual(log.created_by, "system")
        self.assertEqual(log.metadata.get("actor"), "System")
        self.assertIn("2026-05-15", log.description)
        self.assertIn("2026-05-14", log.description)


class ManualInstallmentAmountTests(APITestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            email="amount-agent@example.com",
            password="password123",
            full_name="Amount Agent",
            user_type="staff",
            is_staff=True,
            permission_level=4,
        )
        self.customer = Customer.objects.create(
            first_name="Amount",
            last_name="Customer",
            email="amount-customer@example.com",
            phone="4165550199",
            province="ON",
            status="active",
        )
        self.loan = Loan.objects.create(
            customer=self.customer,
            principal=Decimal("300.00"),
            fee=Decimal("225.20"),
            total_amount=Decimal("525.20"),
            balance=Decimal("525.20"),
            status="active",
            is_active=True,
        )
        self.client.force_authenticate(user=self.staff)

    def _installments(self, count=4, amount="131.30"):
        return [
            Payment.objects.create(
                loan=self.loan,
                amount=Decimal(amount),
                scheduled_date=timezone.localdate() + timedelta(days=14 * index),
                status="scheduled",
            )
            for index in range(count)
        ]

    def test_lowering_the_first_payment_puts_the_difference_on_the_last_one(self):
        rows = self._installments()

        response = self.client.patch(
            f"/api/payments/{rows[0].id}/",
            {"amount": "120.00"},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        amounts = list(
            self.loan.payments.filter(status="scheduled")
            .order_by("scheduled_date", "created_at", "id")
            .values_list("amount", flat=True)
        )
        self.assertEqual(amounts, [
            Decimal("120.00"),
            Decimal("131.30"),
            Decimal("131.30"),
            Decimal("142.60"),
        ])
        self.assertEqual(sum(amounts, Decimal("0.00")), self.loan.total_amount)
        from loans.serializers import CustomerLoanPaymentSerializer
        payload = CustomerLoanPaymentSerializer(
            list(self.loan.payments.order_by("scheduled_date", "created_at", "id")),
            many=True,
        ).data
        self.assertEqual(Decimal(payload[-1]["balance_after"]), Decimal("0.00"))

    def test_saving_the_reduced_amount_again_schedules_the_leftover(self):
        rows = self._installments()
        rows[0].amount = Decimal("120.00")
        rows[0].save(update_fields=["amount"])
        self.loan.funded_at = timezone.now()
        self.loan.save(update_fields=["funded_at", "updated_at"])

        response = self.client.patch(
            f"/api/payments/{rows[0].id}/",
            {"amount": "120.00"},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        amounts = list(
            self.loan.payments.filter(status="scheduled")
            .order_by("scheduled_date", "created_at", "id")
            .values_list("amount", flat=True)
        )
        self.assertEqual(amounts, [
            Decimal("120.00"),
            Decimal("131.30"),
            Decimal("131.30"),
            Decimal("142.60"),
        ])
        from loans.serializers import CustomerLoanPaymentSerializer
        payload = CustomerLoanPaymentSerializer(
            list(self.loan.payments.order_by("scheduled_date", "created_at", "id")),
            many=True,
        ).data
        self.assertEqual(Decimal(payload[-1]["balance_after"]), Decimal("0.00"))

    def test_date_only_edit_leaves_installment_amounts_alone(self):
        rows = self._installments()
        rows[0].amount = Decimal("120.00")
        rows[0].save(update_fields=["amount"])
        new_date = timezone.localdate() + timedelta(days=3)

        response = self.client.patch(
            f"/api/payments/{rows[0].id}/",
            {"scheduled_date": new_date.isoformat()},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        amounts = list(
            self.loan.payments.filter(status="scheduled")
            .order_by("scheduled_date", "created_at", "id")
            .values_list("amount", flat=True)
        )
        self.assertEqual(amounts, [
            Decimal("120.00"),
            Decimal("131.30"),
            Decimal("131.30"),
            Decimal("131.30"),
        ])

    def test_lowering_the_last_payment_schedules_a_new_installment(self):
        rows = self._installments()

        response = self.client.patch(
            f"/api/payments/{rows[-1].id}/",
            {"amount": "120.00"},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        scheduled = list(
            self.loan.payments.filter(status="scheduled")
            .order_by("scheduled_date", "created_at", "id")
        )
        self.assertEqual(
            [payment.amount for payment in scheduled],
            [
                Decimal("131.30"),
                Decimal("131.30"),
                Decimal("131.30"),
                Decimal("120.00"),
                Decimal("11.30"),
            ],
        )
        self.assertGreater(scheduled[-1].scheduled_date, rows[-1].scheduled_date)
        self.assertEqual(
            sum((payment.amount for payment in scheduled), Decimal("0.00")),
            self.loan.total_amount,
        )

    def test_lowering_a_payment_does_not_change_a_deferral_fee(self):
        self.loan.total_amount = Decimal("262.60")
        self.loan.balance = Decimal("262.60")
        self.loan.save(update_fields=["total_amount", "balance", "updated_at"])
        first, second = self._installments(count=2)
        fee = Payment.objects.create(
            loan=self.loan,
            amount=Decimal("35.00"),
            scheduled_date=second.scheduled_date,
            status="scheduled",
            notes="Deferral fee $35",
        )

        response = self.client.patch(
            f"/api/payments/{first.id}/",
            {"amount": "120.00"},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        second.refresh_from_db()
        fee.refresh_from_db()
        self.assertEqual(second.amount, Decimal("142.60"))
        self.assertEqual(fee.amount, Decimal("35.00"))

    def test_raising_a_payment_still_shrinks_the_later_installments(self):
        self.loan.total_amount = Decimal("600.00")
        self.loan.balance = Decimal("600.00")
        self.loan.save(update_fields=["total_amount", "balance", "updated_at"])
        first, second, third = self._installments(count=3, amount="200.00")

        response = self.client.patch(
            f"/api/payments/{first.id}/",
            {"amount": "300.00"},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        first.refresh_from_db()
        remaining = list(
            self.loan.payments.exclude(pk=first.pk).order_by("scheduled_date", "id")
        )
        self.assertEqual(first.amount, Decimal("300.00"))
        self.assertEqual(
            sum((payment.amount for payment in remaining), Decimal("0.00")),
            Decimal("300.00"),
        )
        self.assertFalse(
            Payment.objects.filter(pk=second.pk, amount=Decimal("200.00")).exists()
            and Payment.objects.filter(pk=third.pk, amount=Decimal("200.00")).exists()
        )


class ApprovalStageScheduleTests(APITestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            email="approval-schedule@example.com",
            password="password123",
            full_name="Approval Agent",
            user_type="staff",
            is_staff=True,
            permission_level=4,
        )
        self.customer = Customer.objects.create(
            first_name="Approval",
            last_name="Renewal",
            email="approval-renewal@example.com",
            phone="4165550161",
            province="ON",
            status="refinances",
            banking_verified=True,
            contract_completed=True,
        )
        self.loan = Loan.objects.create(
            customer=self.customer,
            principal=Decimal("800.00"),
            fee=Decimal("560.00"),
            total_amount=Decimal("1360.00"),
            balance=Decimal("1360.00"),
            status="pending_funding",
            is_active=True,
            contract_signed_at=timezone.now(),
        )
        self.client.force_authenticate(user=self.staff)

    def test_pending_renewal_dates_stay_unscheduled_until_funding(self):
        payments = LoanService.generate_payment_schedule(
            self.loan,
            num_payments=2,
            payment_amount=Decimal("680.00"),
            start_date=date(2026, 11, 3),
            frequency_days=14,
            schedule_total=Decimal("1360.00"),
        )
        self.assertEqual([payment.status for payment in payments], ["unscheduled", "unscheduled"])

        response = self.client.patch(
            f"/api/payments/{payments[0].id}/",
            {"scheduled_date": "2026-11-04"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        payments[0].refresh_from_db()
        self.assertEqual(payments[0].status, "unscheduled")
        self.assertEqual(payments[0].scheduled_date, date(2026, 11, 4))

        self.loan.fund("eft", "APPROVAL-FUND")
        self.assertFalse(self.loan.payments.filter(status="unscheduled").exists())
        self.assertEqual(self.loan.payments.filter(status="scheduled").count(), 2)

    def test_funded_loan_schedule_stays_scheduled(self):
        self.loan.status = "active"
        self.loan.funded_at = timezone.now()
        self.loan.save(update_fields=["status", "funded_at", "updated_at"])
        payments = LoanService.generate_payment_schedule(
            self.loan,
            num_payments=1,
            payment_amount=Decimal("100.00"),
            start_date=date(2026, 11, 3),
            frequency_days=14,
            schedule_total=Decimal("100.00"),
        )
        self.assertEqual(payments[0].status, "scheduled")
