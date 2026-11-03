from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import Customer, CustomerDocument, User
from loans.models import FundedPayment, Loan
from loans.services import LoanService


class PaidOffRenewalTests(APITestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            email="paid-off-staff@example.com",
            password="password123",
            full_name="Paid Off Staff",
            user_type="staff",
            is_staff=True,
            permission_level=4,
        )
        self.customer = Customer.objects.create(
            lender=self.staff.effective_lender,
            first_name="Ocean",
            last_name="Dedam",
            email="paid-off-customer@example.com",
            phone="4165550303",
            province="QC",
            status="renewals",
            banking_verified=True,
            contract_completed=True,
            requested_loan_amount=Decimal("250.00"),
        )
        self.paid_off = Loan.objects.create(
            customer=self.customer,
            principal=Decimal("250.00"),
            fee=Decimal("0.00"),
            total_amount=Decimal("250.00"),
            balance=Decimal("0.00"),
            status="paid_off",
            is_active=False,
            funded_at=timezone.now(),
        )
        CustomerDocument.objects.create(
            customer=self.customer,
            document_type=CustomerDocument.TYPE_GOVERNMENT_ID,
            file=SimpleUploadedFile("id.pdf", b"%PDF-1.4 id", content_type="application/pdf"),
            original_filename="id.pdf",
            content_type="application/pdf",
        )
        self.client.force_authenticate(user=self.staff)

    def test_paid_off_renewal_sends_the_full_amount(self):
        created = self.client.post(
            f"/api/loans/{self.paid_off.id}/start-renewal/",
            {"requested_amount": "400.00"},
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.data)
        new_loan = Loan.objects.get(pk=created.data["id"])
        self.paid_off.refresh_from_db()
        self.customer.refresh_from_db()

        self.assertIsNone(new_loan.previous_loan_id)
        self.assertEqual(new_loan.principal, Decimal("400.00"))
        self.assertEqual(new_loan.status, "ibv_pending")
        self.assertEqual(self.paid_off.status, "paid_off")
        self.assertEqual(self.paid_off.balance, Decimal("0.00"))
        self.assertFalse(self.customer.banking_verified)
        self.assertEqual(self.customer.status, "renewals")

        new_loan.status = "pending_funding"
        # Mandatory renewal IBV is completed before funding.
        new_loan.customer.banking_verified = True
        new_loan.customer.save(update_fields=["banking_verified"])
        new_loan.contract_signed_at = timezone.now()
        new_loan.save(update_fields=["status", "contract_signed_at", "updated_at"])
        funded = LoanService.fund_loan(new_loan, method="eft", user=self.staff)
        payment = FundedPayment.objects.get(loan=funded)
        self.paid_off.refresh_from_db()
        self.customer.refresh_from_db()

        self.assertEqual(payment.amount, Decimal("400.00"))
        self.assertIsNone(funded.renewal_payoff_amount)
        self.assertEqual(self.paid_off.payments.filter(type="manual").count(), 0)
        self.assertEqual(self.paid_off.status, "paid_off")
        self.assertEqual(self.customer.status, "active")

    def test_paid_off_renewal_requires_an_amount_and_a_closed_loan(self):
        missing = self.client.post(
            f"/api/loans/{self.paid_off.id}/start-renewal/",
            {},
            format="json",
        )
        self.assertEqual(missing.status_code, 400)

        self.paid_off.status = "active"
        self.paid_off.balance = Decimal("100.00")
        self.paid_off.save(update_fields=["status", "balance", "updated_at"])
        rejected = self.client.post(
            f"/api/loans/{self.paid_off.id}/start-renewal/",
            {"requested_amount": "400.00"},
            format="json",
        )
        self.assertEqual(rejected.status_code, 400)

    def test_paid_off_renewal_is_blocked_while_a_loan_is_open(self):
        Loan.objects.create(
            customer=self.customer,
            principal=Decimal("100.00"),
            fee=Decimal("0.00"),
            total_amount=Decimal("100.00"),
            balance=Decimal("100.00"),
            status="active",
            is_active=True,
        )
        blocked = self.client.post(
            f"/api/loans/{self.paid_off.id}/start-renewal/",
            {"requested_amount": "400.00"},
            format="json",
        )
        self.assertEqual(blocked.status_code, 400)
        self.assertEqual(self.customer.loans.exclude(status="paid_off").exclude(status="active").count(), 0)
