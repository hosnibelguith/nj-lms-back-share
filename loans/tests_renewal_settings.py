from datetime import timedelta
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import Customer, CustomerDocument, Lender, User
from loans.collection_state import sync_customer_status
from loans.models import CollectionPayment, Loan, Payment
from loans.renewal import (
    early_renewal_ineligible_reason,
    is_early_renewal_eligible,
    remaining_payment_count,
    settlement_amount,
)
from loans.services import LoanService
from loans.zumrails import apply_collection_failure


class RenewalSettingsTests(APITestCase):
    def setUp(self):
        self.lender = Lender.objects.create(
            name="Renewal Lender",
            slug="renewal-lender",
            primary_domain="renewal-lender.example",
            renewals_enabled=True,
            renewal_max_remaining_payments=1,
            renewal_min_repayment_percent=Decimal("100.00"),
            renewal_stop_payment_policy="block",
            renewal_history_scope="current_loan",
            renewal_processing_policy="block",
        )
        self.staff = User.objects.create_user(
            email="renewal-owner@example.com",
            password="password123",
            full_name="Renewal Owner",
            user_type="staff",
            is_staff=True,
            permission_level=4,
            lender=self.lender,
        )
        self.customer = Customer.objects.create(
            lender=self.lender,
            first_name="Renew",
            last_name="Able",
            email="renew-able@example.com",
            phone="4165550303",
            province="ON",
            status="active",
            banking_verified=True,
            contract_completed=True,
            requested_loan_amount=Decimal("1000.00"),
        )
        CustomerDocument.objects.create(
            customer=self.customer,
            document_type=CustomerDocument.TYPE_GOVERNMENT_ID,
            file=SimpleUploadedFile("id.pdf", b"%PDF-1.4 id", content_type="application/pdf"),
            original_filename="id.pdf",
            content_type="application/pdf",
        )

    def _loan(self, *, remaining=1, collected=Decimal("500.00"), balance=Decimal("200.00"), principal=Decimal("500.00")):
        loan = Loan.objects.create(
            customer=self.customer,
            principal=principal,
            fee=Decimal("100.00"),
            total_amount=balance,
            balance=balance,
            status="active",
            is_active=True,
            funded_at=timezone.now(),
        )
        if collected > 0:
            Payment.objects.create(
                loan=loan,
                amount=collected,
                scheduled_date=timezone.localdate() - timedelta(days=28),
                status="completed",
                processed_at=timezone.now(),
            )
        amount = LoanService.money(balance / remaining) if remaining else Decimal("0.00")
        for index in range(remaining):
            Payment.objects.create(
                loan=loan,
                amount=amount,
                scheduled_date=timezone.localdate() + timedelta(days=14 * (index + 1)),
                status="scheduled",
            )
        return loan

    def test_one_remaining_payment_qualifies_and_two_does_not(self):
        one = self._loan(remaining=1)
        self.assertTrue(is_early_renewal_eligible(one))

        two = self._loan(remaining=2)
        self.assertFalse(is_early_renewal_eligible(two))
        self.assertIn("1 payment left", early_renewal_ineligible_reason(two))

    def test_owner_can_allow_two_remaining_payments(self):
        self.lender.renewal_max_remaining_payments = 2
        self.lender.save(update_fields=["renewal_max_remaining_payments"])
        loan = self._loan(remaining=2)
        self.assertTrue(is_early_renewal_eligible(loan))

    def test_interac_repacked_installments_still_count_as_remaining(self):
        self.lender.renewal_max_remaining_payments = 2
        self.lender.save(update_fields=["renewal_max_remaining_payments"])
        loan = self._loan(remaining=1)
        loan.collection_mode = "interac"
        loan.save(update_fields=["collection_mode"])
        fee_note = (
            f"{LoanService.COLLECTION_FAILURE_FEE_NOTE}\n"
            "Collection failure id: 20b3f8d8-7414-4e93-8e9a-825e7a4a6bd0\n"
            "NSF fee: $50.00\n"
            "Extension interest: $0.00"
        )
        Payment.objects.create(
            loan=loan,
            amount=Decimal("140.54"),
            scheduled_date=timezone.localdate() + timedelta(days=60),
            status="scheduled",
            notes=fee_note,
        )
        Payment.objects.create(
            loan=loan,
            amount=Decimal("66.16"),
            scheduled_date=timezone.localdate() + timedelta(days=74),
            status="scheduled",
            notes=fee_note,
        )
        Payment.objects.create(
            loan=loan,
            amount=Decimal("50.00"),
            scheduled_date=timezone.localdate() + timedelta(days=88),
            status="scheduled",
            notes=fee_note,
        )
        self.assertEqual(remaining_payment_count(loan), 3)
        self.assertFalse(is_early_renewal_eligible(loan))
        self.assertIn("1 to 2", early_renewal_ineligible_reason(loan))

    def test_below_and_exact_cash_principal_percentage(self):
        short = self._loan(collected=Decimal("499.99"))
        self.assertFalse(is_early_renewal_eligible(short))
        self.assertIn("below the required", early_renewal_ineligible_reason(short))

        exact = self._loan(collected=Decimal("500.00"))
        self.assertTrue(is_early_renewal_eligible(exact))

        self.lender.renewal_min_repayment_percent = Decimal("50.00")
        self.lender.save(update_fields=["renewal_min_repayment_percent"])
        partial = self._loan(collected=Decimal("250.00"))
        self.assertTrue(is_early_renewal_eligible(partial))
        nsf = Payment.objects.create(
            loan=partial,
            amount=Decimal("250.00"),
            scheduled_date=timezone.localdate() - timedelta(days=7),
            status="nsf",
        )
        self.assertTrue(is_early_renewal_eligible(partial))
        nsf.status = "pending"
        nsf.save(update_fields=["status"])
        self.assertFalse(is_early_renewal_eligible(partial))

    def test_stop_payment_on_current_or_previous_loan(self):
        current = self._loan()
        CollectionPayment.objects.create(
            loan=current,
            amount=Decimal("40.00"),
            status="failed",
            failure_reason="EftFailedStopPayment",
        )
        self.assertFalse(is_early_renewal_eligible(current))

        self.lender.renewal_stop_payment_policy = "allow"
        self.lender.save(update_fields=["renewal_stop_payment_policy"])
        self.assertTrue(is_early_renewal_eligible(current))

        self.lender.renewal_stop_payment_policy = "block"
        self.lender.renewal_history_scope = "current_loan"
        self.lender.save(update_fields=["renewal_stop_payment_policy", "renewal_history_scope"])
        current.collection_payments.all().delete()
        previous = self._loan()
        previous.status = "paid_off"
        previous.save(update_fields=["status"])
        CollectionPayment.objects.create(
            loan=previous,
            amount=Decimal("40.00"),
            status="failed",
            failure_reason="EftFailedStopPayment",
        )
        self.assertTrue(is_early_renewal_eligible(current))

        self.lender.renewal_history_scope = "all_loans"
        self.lender.save(update_fields=["renewal_history_scope"])
        self.assertFalse(is_early_renewal_eligible(current))

    def test_payment_before_the_last_processing_follows_owner_policy(self):
        self.lender.renewal_max_remaining_payments = 2
        self.lender.renewal_processing_policy = "block"
        self.lender.save(update_fields=["renewal_max_remaining_payments", "renewal_processing_policy"])
        loan = self._loan(remaining=2)
        earlier = loan.payments.filter(status="scheduled").order_by("scheduled_date").first()
        earlier.status = "pending"
        earlier.save(update_fields=["status"])
        self.assertFalse(is_early_renewal_eligible(loan))
        self.assertIn("processing", early_renewal_ineligible_reason(loan))
        self.lender.renewal_processing_policy = "allow"
        self.lender.save(update_fields=["renewal_processing_policy"])
        self.assertTrue(is_early_renewal_eligible(loan))
        sync_customer_status(loan)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.status, "refinances")

    def test_processing_payment_follows_the_owner_rule(self):
        loan = self._loan(remaining=0, balance=Decimal("200.00"))
        before = settlement_amount(loan)
        Payment.objects.create(
            loan=loan,
            amount=Decimal("40.00"),
            scheduled_date=timezone.localdate(),
            status="pending",
        )
        self.assertEqual(settlement_amount(loan), before)
        self.assertFalse(is_early_renewal_eligible(loan))

        self.lender.renewal_processing_policy = "allow"
        self.lender.save(update_fields=["renewal_processing_policy"])
        self.assertTrue(is_early_renewal_eligible(loan))
        self.assertEqual(settlement_amount(loan), before)

    def test_funding_rechecks_owner_rules(self):
        self.lender.renewal_processing_policy = "allow"
        self.lender.save(update_fields=["renewal_processing_policy"])
        loan = self._loan(remaining=0, balance=Decimal("200.00"))
        pending = Payment.objects.create(
            loan=loan,
            amount=Decimal("40.00"),
            scheduled_date=timezone.localdate(),
            status="pending",
        )
        new_loan = LoanService.start_early_renewal(self.customer, user=self.staff)
        pending.status = "nsf"
        pending.save(update_fields=["status"])
        new_loan.status = "pending_funding"
        # Mandatory renewal IBV is completed before funding.
        new_loan.customer.banking_verified = True
        new_loan.customer.ibv_refill_requested = False
        new_loan.customer.save(update_fields=["banking_verified", "ibv_refill_requested"])
        new_loan.contract_signed_at = timezone.now()
        new_loan.save(update_fields=["status", "contract_signed_at", "updated_at"])
        self.customer.contract_completed = True
        self.customer.save(update_fields=["contract_completed", "updated_at"])

        with self.assertRaisesRegex(ValueError, "payments are still remaining"):
            LoanService.assert_renewal_ready_to_fund(new_loan)
        new_loan.refresh_from_db()
        self.assertEqual(new_loan.status, "pending_funding")

    def test_cash_plus_brokerage_percentage_is_a_separate_rule(self):
        self.lender.renewal_min_repayment_percent = Decimal("50.00")
        self.lender.renewal_min_cash_brokerage_repayment_percent = Decimal("50.00")
        self.lender.save(update_fields=[
            "renewal_min_repayment_percent",
            "renewal_min_cash_brokerage_repayment_percent",
        ])
        loan = self._loan(collected=Decimal("300.00"), principal=Decimal("500.00"))
        loan.pricing_brokerage_percent = Decimal("70.00")
        loan.save(update_fields=["pricing_brokerage_percent"])
        self.assertFalse(is_early_renewal_eligible(loan))
        self._use_operators(cash_brokerage_repayment_percent="or")
        self.assertTrue(is_early_renewal_eligible(loan))

    def test_returned_payment_after_funding_stays_on_the_old_loan(self):
        self.lender.renewal_max_remaining_payments = 1
        self.lender.renewal_min_repayment_percent = Decimal("1.00")
        self.lender.save(update_fields=["renewal_max_remaining_payments", "renewal_min_repayment_percent"])
        loan = self._loan(collected=Decimal("40.00"), balance=Decimal("200.00"))
        returned = CollectionPayment.objects.create(
            loan=loan,
            payment=loan.payments.get(status="completed"),
            amount=Decimal("40.00"),
            status="completed",
            settled_at=timezone.now(),
        )
        payoff = settlement_amount(loan)
        new_loan = LoanService.start_early_renewal(self.customer, user=self.staff)
        new_loan.status = "pending_funding"
        # Mandatory renewal IBV is completed before funding.
        new_loan.customer.banking_verified = True
        new_loan.customer.ibv_refill_requested = False
        new_loan.customer.save(update_fields=["banking_verified", "ibv_refill_requested"])
        new_loan.contract_signed_at = timezone.now()
        new_loan.save(update_fields=["status", "contract_signed_at", "updated_at"])
        self.customer.contract_completed = True
        self.customer.save(update_fields=["contract_completed", "updated_at"])

        funded = LoanService.fund_loan(new_loan, method="eft", user=self.staff)
        funded.refresh_from_db()
        loan.refresh_from_db()
        snapshot = {
            "principal": funded.principal,
            "fee": funded.fee,
            "total_amount": funded.total_amount,
            "balance": funded.balance,
            "payoff": funded.renewal_payoff_amount,
            "payments": list(
                funded.payments.order_by("scheduled_date", "id").values_list("amount", "status")
            ),
        }
        self.assertEqual(snapshot["payoff"], payoff)
        self.assertEqual(
            loan.payments.filter(notes__startswith=f"Early renewal payoff from loan {funded.id}").count(),
            1,
        )

        apply_collection_failure(returned, reason="EftFailedInsufficientFunds", status="returned")
        funded.refresh_from_db()
        loan.refresh_from_db()
        self.customer.refresh_from_db()
        self.lender.renewal_min_repayment_percent = Decimal("100.00")
        self.lender.save(update_fields=["renewal_min_repayment_percent"])
        funded.refresh_from_db()

        self.assertEqual(funded.principal, snapshot["principal"])
        self.assertEqual(funded.fee, snapshot["fee"])
        self.assertEqual(funded.total_amount, snapshot["total_amount"])
        self.assertEqual(funded.balance, snapshot["balance"])
        self.assertEqual(funded.renewal_payoff_amount, snapshot["payoff"])
        self.assertEqual(
            list(funded.payments.order_by("scheduled_date", "id").values_list("amount", "status")),
            snapshot["payments"],
        )
        self.assertGreater(loan.balance, Decimal("0.00"))
        self.assertEqual(
            loan.payments.filter(notes__startswith=f"Early renewal payoff from loan {funded.id}").count(),
            1,
        )
        self.assertIn(self.customer.status, {"active", "collections", "renewals", "refinances"})
        self.assertNotIn(self.customer.status, {"eft_active", "interac_active", "eligible"})

    def test_processing_payment_blocks_renewal_payoff_until_failure_is_confirmed(self):
        self.lender.renewal_processing_policy = "allow"
        self.lender.renewal_min_repayment_percent = Decimal("1.00")
        self.lender.save(update_fields=["renewal_processing_policy", "renewal_min_repayment_percent"])
        old = self._loan(collected=Decimal("40.00"), balance=Decimal("200.00"))
        pending = old.payments.get(status="scheduled")
        pending.status = "pending"
        pending.save(update_fields=["status"])
        attempt = CollectionPayment.objects.create(
            loan=old, payment=pending, amount=pending.amount, status="processing"
        )
        new = LoanService.start_early_renewal(self.customer, user=self.staff)
        with self.assertRaisesMessage(ValueError, "still processing"):
            LoanService.complete_early_renewal_payoff(new, user=self.staff)
        old.refresh_from_db()
        self.assertEqual(old.status, "active")

        apply_collection_failure(attempt, reason="EftFailedInsufficientFunds", status="failed")
        LoanService.complete_early_renewal_payoff(new, user=self.staff)
        old.refresh_from_db()
        self.assertIn(old.status, {"paid_off", "refinanced"})

    def test_processing_payment_blocks_renewal_payoff_until_settlement(self):
        from unittest import mock

        from .zumrails import SettlementService
        self.lender.renewal_processing_policy = "allow"
        self.lender.renewal_min_repayment_percent = Decimal("1.00")
        self.lender.save(update_fields=["renewal_processing_policy", "renewal_min_repayment_percent"])
        old = self._loan(collected=Decimal("40.00"), balance=Decimal("200.00"))
        pending = old.payments.get(status="scheduled")
        pending.status = "pending"
        pending.save(update_fields=["status"])
        attempt = CollectionPayment.objects.create(
            loan=old, payment=pending, amount=pending.amount, status="processing", processor="zumrails",
            processor_transaction_id="tx-1", settlement_due_at=timezone.now() - timedelta(days=1),
        )
        new = LoanService.start_early_renewal(self.customer, user=self.staff)
        with self.assertRaisesMessage(ValueError, "still processing"):
            LoanService.complete_early_renewal_payoff(new, user=self.staff)
        old.refresh_from_db()
        self.assertEqual(old.status, "active")

        with mock.patch.object(SettlementService, "sync_from_zum", side_effect=lambda c: c):
            self.assertTrue(SettlementService.complete_if_eligible(attempt))
        LoanService.complete_early_renewal_payoff(new, user=self.staff)
        old.refresh_from_db()
        self.assertEqual(old.status, "paid_off")
        self.assertFalse(old.payments.filter(status__in=("scheduled", "unscheduled")).exists())

    def test_customer_status_uses_only_the_existing_values(self):
        loan = self._loan()
        sync_customer_status(loan)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.status, "active")

        loan.status = "paid_off"
        loan.balance = Decimal("0.00")
        loan.save(update_fields=["status", "balance"])
        sync_customer_status(loan)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.status, "renewals")
        loan.status = "active"
        loan.balance = Decimal("200.00")
        loan.save(update_fields=["status", "balance"])

        new_loan = LoanService.start_early_renewal(self.customer, user=self.staff)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.status, "refinances")

        new_loan.status = "pending_funding"
        # Mandatory renewal IBV is completed before funding.
        new_loan.customer.banking_verified = True
        new_loan.customer.ibv_refill_requested = False
        new_loan.customer.save(update_fields=["banking_verified", "ibv_refill_requested"])
        new_loan.contract_signed_at = timezone.now()
        new_loan.save(update_fields=["status", "contract_signed_at", "updated_at"])
        self.customer.contract_completed = True
        self.customer.save(update_fields=["contract_completed", "updated_at"])
        LoanService.fund_loan(new_loan, method="eft", user=self.staff)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.status, "active")

        loan.refresh_from_db()
        loan.status = "defaulted"
        loan.save(update_fields=["status"])
        sync_customer_status(loan)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.status, "collections")

    def test_lenders_keep_separate_renewal_settings(self):
        other = Lender.objects.create(
            name="Other Lender",
            slug="other-renewal-lender",
            primary_domain="other-renewal.example",
            renewal_max_remaining_payments=2,
            renewal_min_repayment_percent=Decimal("10.00"),
        )
        other_staff = User.objects.create_user(
            email="other-owner@example.com",
            password="password123",
            full_name="Other Owner",
            user_type="staff",
            is_staff=True,
            permission_level=4,
            lender=other,
        )
        self.client.force_authenticate(self.staff)
        saved = self.client.patch(
            "/api/loans/lending-settings/",
            {
                "nsf_fee_amount": "50.00",
                "brokerage_percent": "70.00",
                "interest_percent": "35.00",
                "renewals_enabled": False,
                "renewal_max_remaining_payments": 1,
                "renewal_min_repayment_percent": "80.00",
                "renewal_stop_payment_policy": "allow",
                "renewal_history_scope": "all_loans",
                "renewal_processing_policy": "allow",
            },
            format="json",
        )
        self.assertEqual(saved.status_code, 200, saved.data)
        self.lender.refresh_from_db()
        other.refresh_from_db()
        self.assertFalse(self.lender.renewals_enabled)
        self.assertEqual(self.lender.renewal_min_repayment_percent, Decimal("80.00"))
        self.assertEqual(other.renewal_max_remaining_payments, 2)
        self.assertEqual(other.renewal_min_repayment_percent, Decimal("10.00"))
        self.assertTrue(other.renewals_enabled)

        self.client.force_authenticate(other_staff)
        other_view = self.client.get("/api/loans/lending-settings/")
        self.assertEqual(other_view.status_code, 200, other_view.data)
        self.assertEqual(other_view.data["renewal_max_remaining_payments"], 2)
        self.assertEqual(other_view.data["renewal_percentage_basis"], "cash_principal")
        self.assertEqual(other_view.data["renewal_min_completed_payments"], 1)

        one_left = self._loan(remaining=1)
        self.customer.lender = other
        self.customer.save(update_fields=["lender"])
        two_left = self._loan(remaining=2, collected=Decimal("50.00"))
        self.assertTrue(is_early_renewal_eligible(two_left))
        self.customer.lender = self.lender
        self.customer.save(update_fields=["lender"])
        self.assertFalse(is_early_renewal_eligible(one_left))

    def _use_operators(self, **operators):
        self.lender.renewal_rule_operators = operators
        self.lender.save(update_fields=["renewal_rule_operators"])

    def test_or_lets_either_rule_qualify(self):
        # 1 payment left OR 100% of the cash principal collected.
        self._use_operators(repayment_percent="or")
        fully_repaid = self._loan(remaining=2, collected=Decimal("500.00"))
        self.assertFalse(is_early_renewal_eligible(self._loan(remaining=2, collected=Decimal("100.00"))))
        self.assertTrue(is_early_renewal_eligible(fully_repaid))
        self.assertTrue(is_early_renewal_eligible(self._loan(remaining=1, collected=Decimal("100.00"))))

        neither = self._loan(remaining=2, collected=Decimal("100.00"))
        reason = early_renewal_ineligible_reason(neither)
        self.assertTrue(reason.startswith("Renewal rules not met:"), reason)
        self.assertIn("1 payment left", reason)
        self.assertIn("below the required", reason)

    def test_or_is_combined_left_to_right_with_later_and_rules(self):
        # (1 payment left OR fully repaid) AND no stop payment.
        self._use_operators(repayment_percent="or")
        loan = self._loan(remaining=2, collected=Decimal("500.00"))
        CollectionPayment.objects.create(
            loan=loan, amount=Decimal("40.00"), status="failed", failure_reason="EftFailedStopPayment",
        )
        self.assertFalse(is_early_renewal_eligible(loan))
        self.assertIn("stop payment", early_renewal_ineligible_reason(loan))

        # ... OR no stop payment: the stop payment no longer blocks on its own.
        self._use_operators(repayment_percent="or", stop_payment="or")
        stopped_but_one_left = self._loan(remaining=1, collected=Decimal("100.00"))
        CollectionPayment.objects.create(
            loan=stopped_but_one_left, amount=Decimal("40.00"), status="failed",
            failure_reason="EftFailedStopPayment",
        )
        self.assertTrue(is_early_renewal_eligible(stopped_but_one_left))

    def test_rule_set_to_allow_never_makes_or_pass(self):
        self.lender.renewal_processing_policy = "allow"
        self.lender.renewal_stop_payment_policy = "allow"
        self.lender.save(update_fields=["renewal_processing_policy", "renewal_stop_payment_policy"])
        self._use_operators(stop_payment="or", processing="or")
        self.assertFalse(is_early_renewal_eligible(self._loan(remaining=2, collected=Decimal("100.00"))))

    def test_always_required_checks_ignore_or(self):
        self._use_operators(
            repayment_percent="or", completed_payments="or", stop_payment="or", processing="or",
        )
        no_balance = self._loan(remaining=1)
        Loan.objects.filter(pk=no_balance.pk).update(balance=Decimal("0.00"))
        no_balance.refresh_from_db()
        self.assertEqual(
            early_renewal_ineligible_reason(no_balance),
            "There is no remaining balance to renew against.",
        )
        nothing_left = self._loan(remaining=0)
        self.assertIn("payments are still remaining", early_renewal_ineligible_reason(nothing_left))
        self.lender.renewals_enabled = False
        self.lender.save(update_fields=["renewals_enabled"])
        self.assertFalse(is_early_renewal_eligible(self._loan(remaining=1)))

    def test_settings_api_saves_rule_operators(self):
        self.client.force_authenticate(self.staff)
        initial = self.client.get("/api/loans/lending-settings/")
        self.assertEqual(
            initial.data["renewal_rule_operators"],
            {"repayment_percent": "and", "cash_brokerage_repayment_percent": "and", "completed_payments": "and", "stop_payment": "and", "processing": "and"},
        )
        saved = self.client.patch(
            "/api/loans/lending-settings/",
            {
                "nsf_fee_amount": "50.00",
                "brokerage_percent": "70.00",
                "interest_percent": "35.00",
                "renewal_rule_operators": {"repayment_percent": "or"},
            },
            format="json",
        )
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data["renewal_rule_operators"]["repayment_percent"], "or")
        self.assertEqual(saved.data["renewal_rule_operators"]["stop_payment"], "and")
        self.lender.refresh_from_db()
        self.assertEqual(self.lender.renewal_rule_operators["repayment_percent"], "or")

        rejected = self.client.patch(
            "/api/loans/lending-settings/",
            {
                "nsf_fee_amount": "50.00",
                "brokerage_percent": "70.00",
                "interest_percent": "35.00",
                "renewal_rule_operators": {"remaining_payments": "or", "repayment_percent": "xor"},
            },
            format="json",
        )
        self.assertEqual(rejected.status_code, 400)
