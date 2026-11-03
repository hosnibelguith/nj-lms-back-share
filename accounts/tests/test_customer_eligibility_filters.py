from datetime import timedelta
from decimal import Decimal

from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import Customer, Lender, User
from loans.models import Loan, Payment
from loans.services import LoanService


class CustomerEligibilityFilterTests(APITestCase):
    def setUp(self):
        self.lender = Lender.objects.create(
            name="Filter Lender",
            slug="filter-lender",
            primary_domain="filter-lender.example",
            renewals_enabled=True,
            renewal_max_remaining_payments=1,
            renewal_min_repayment_percent=Decimal("100.00"),
            renewal_stop_payment_policy="block",
            renewal_history_scope="current_loan",
            renewal_processing_policy="block",
        )
        self.staff = User.objects.create_user(
            email="filter-staff@example.com",
            password="password123",
            full_name="Filter Staff",
            user_type="staff",
            is_staff=True,
            permission_level=4,
            lender=self.lender,
        )
        self.client.force_authenticate(user=self.staff)

    def _customer(self, first_name, status="active"):
        return Customer.objects.create(
            lender=self.lender,
            first_name=first_name,
            last_name="Filter",
            email=f"{first_name.lower()}@example.com",
            phone="4165550404",
            province="ON",
            status=status,
        )

    def _collecting_loan(self, customer, *, remaining):
        balance = Decimal("200.00")
        loan = Loan.objects.create(
            customer=customer,
            principal=Decimal("500.00"),
            fee=Decimal("100.00"),
            total_amount=balance,
            balance=balance,
            status="active",
            is_active=True,
            funded_at=timezone.now(),
        )
        Payment.objects.create(
            loan=loan,
            amount=Decimal("500.00"),
            scheduled_date=timezone.localdate() - timedelta(days=28),
            status="completed",
            processed_at=timezone.now(),
        )
        amount = LoanService.money(balance / remaining)
        for index in range(remaining):
            Payment.objects.create(
                loan=loan,
                amount=amount,
                scheduled_date=timezone.localdate() + timedelta(days=14 * (index + 1)),
                status="scheduled",
            )
        return loan

    def _emails(self, status):
        response = self.client.get("/api/customers/", {"status": status})
        self.assertEqual(response.status_code, 200, response.data)
        return {row["email"] for row in response.data["results"]}

    def test_collections_includes_defaulted_loans_without_changing_status(self):
        stored = self._customer("Stored", status="collections")
        defaulted = self._customer("Defaulted")
        Loan.objects.create(
            customer=defaulted,
            principal=Decimal("300.00"),
            fee=Decimal("0.00"),
            total_amount=Decimal("300.00"),
            balance=Decimal("300.00"),
            status="defaulted",
            is_active=False,
        )
        active = self._customer("Open")
        self._collecting_loan(active, remaining=1)

        emails = self._emails("collections")
        self.assertIn(stored.email, emails)
        self.assertIn(defaulted.email, emails)
        self.assertNotIn(active.email, emails)
        defaulted.refresh_from_db()
        self.assertEqual(defaulted.status, "active")

    def test_renewals_are_paid_off_customers_with_no_open_loan(self):
        ready = self._customer("Ready")
        Loan.objects.create(
            customer=ready,
            principal=Decimal("250.00"),
            fee=Decimal("0.00"),
            total_amount=Decimal("250.00"),
            balance=Decimal("0.00"),
            status="paid_off",
            is_active=False,
            funded_at=timezone.now(),
        )
        still_open = self._customer("Open")
        Loan.objects.create(
            customer=still_open,
            principal=Decimal("250.00"),
            fee=Decimal("0.00"),
            total_amount=Decimal("250.00"),
            balance=Decimal("0.00"),
            status="paid_off",
            is_active=False,
        )
        self._collecting_loan(still_open, remaining=1)

        emails = self._emails("renewals")
        self.assertEqual(emails, {ready.email})
        ready.refresh_from_db()
        self.assertEqual(ready.status, "active")

    def test_refinances_follow_the_renewal_setting(self):
        eligible = self._customer("Casey")
        self._collecting_loan(eligible, remaining=1)
        too_early = self._customer("Early")
        self._collecting_loan(too_early, remaining=2)

        self.assertEqual(self._emails("refinances"), {eligible.email})

        self.lender.renewal_max_remaining_payments = 2
        self.lender.save(update_fields=["renewal_max_remaining_payments"])
        self.assertEqual(self._emails("refinances"), {eligible.email, too_early.email})
        eligible.refresh_from_db()
        self.assertEqual(eligible.status, "active")
