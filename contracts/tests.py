from decimal import Decimal

from django.test import TestCase

from accounts.models import Customer
from contracts.models import Contract
from contracts.services import (
    AGREEMENT_VERSION,
    build_agreement_context,
    is_arrive_customer,
    render_loan_agreement,
)
from loans.models import Loan


class LoanAgreementChannelTests(TestCase):
    def _customer(self, **overrides):
        data = {
            "first_name": "Alex",
            "last_name": "Casault",
            "email": "landing.customer@example.com",
            "phone": "5145550100",
            "province": "QC",
            "status": "active",
            "source": Customer.SOURCE_ORGANIC,
        }
        data.update(overrides)
        return Customer.objects.create(**data)

    def _loan(self, customer, **overrides):
        data = {
            "customer": customer,
            "principal": Decimal("300.00"),
            "fee": Decimal("150.00"),
            "total_amount": Decimal("450.00"),
            "balance": Decimal("450.00"),
            "status": "pending_signature",
            "is_active": True,
        }
        data.update(overrides)
        return Loan.objects.create(**data)

    def test_landing_and_arrive_share_one_template_with_channel_copy(self):
        landing_customer = self._customer()
        arrive_customer = self._customer(
            email="arrive.customer@example.com",
            source=Customer.SOURCE_ARRIVE,
            arrive_application_id="arrive-app-1",
        )
        landing_loan = self._loan(landing_customer)
        arrive_loan = self._loan(arrive_customer)

        landing = render_loan_agreement(landing_customer, landing_loan)
        arrive = render_loan_agreement(arrive_customer, arrive_loan)

        self.assertFalse(is_arrive_customer(landing_customer))
        self.assertTrue(is_arrive_customer(arrive_customer))
        self.assertEqual(
            build_agreement_context(landing_customer, landing_loan)["application_channel"],
            "Landing",
        )
        self.assertEqual(
            build_agreement_context(arrive_customer, arrive_loan)["application_channel"],
            "Arrive",
        )

        self.assertIn("APPLICATION CHANNEL:</strong> Landing", landing)
        self.assertIn("Bank Account Funding Authorization", landing)
        self.assertIn("Bank Account Funding", landing)
        self.assertIn("electronic funds transfer (EFT)", landing)
        self.assertIn("Interac e-Transfer", landing)
        self.assertNotIn("APPLICATION CHANNEL:</strong> Arrive", landing)
        self.assertNotIn("Secured Card Funding", landing)
        self.assertNotIn("secured card account", landing)

        self.assertIn("APPLICATION CHANNEL:</strong> Arrive", arrive)
        self.assertIn("Secured Card Funding Authorization", arrive)
        self.assertIn("Secured Card Funding", arrive)
        self.assertIn("secured card account", arrive)
        self.assertNotIn("APPLICATION CHANNEL:</strong> Landing", arrive)
        self.assertNotIn("Bank Account Funding Authorization", arrive)
        self.assertNotIn("Interac e-Transfer", arrive)

        self.assertIn("MohawkLoans", landing)
        self.assertIn("MohawkLoans", arrive)
        self.assertIn("PRE-AUTHORIZED DEBIT (PAD) AGREEMENT", landing)
        self.assertIn("PRE-AUTHORIZED DEBIT (PAD) AGREEMENT", arrive)
        self.assertEqual(AGREEMENT_VERSION, "mohawk-schedule-v3")
        self.assertEqual(Contract.AGREEMENT_VERSION, AGREEMENT_VERSION)

    def test_arrive_application_id_uses_arrive_copy_even_if_source_is_organic(self):
        customer = self._customer(
            email="linked.customer@example.com",
            source=Customer.SOURCE_ORGANIC,
            arrive_application_id="arrive-app-organic-source",
        )
        loan = self._loan(customer)
        html = render_loan_agreement(customer, loan)

        self.assertTrue(is_arrive_customer(customer))
        self.assertIn("APPLICATION CHANNEL:</strong> Arrive", html)
        self.assertIn("Secured Card Funding", html)
        self.assertNotIn("APPLICATION CHANNEL:</strong> Landing", html)

    def test_new_draft_contract_uses_channel_version(self):
        customer = self._customer(email="draft.customer@example.com")
        loan = self._loan(customer)
        contract = Contract.objects.create(
            customer=customer,
            loan=loan,
            agreement_text=render_loan_agreement(customer, loan),
        )
        self.assertEqual(contract.agreement_version, AGREEMENT_VERSION)
        self.assertIn("Landing", contract.agreement_text)
        self.assertIn("Bank Account Funding", contract.agreement_text)


from unittest.mock import patch
from django.utils import timezone
from rest_framework.test import APITestCase
from accounts.models import User, Lender
from loans.models import Payment
from contracts.pdf import build_signed_contract_pdf


class ContractDownloadTests(APITestCase):
    def setUp(self):
        lender = Lender.default()
        self.user = User.objects.create_user(email='download@example.com', password='test', user_type='customer', lender=lender)
        self.customer = Customer.objects.create(portal_user=self.user, lender=lender, email=self.user.email,
            first_name='Test', last_name='Customer', banking_verified=True)
        self.loan = Loan.objects.create(customer=self.customer, principal=500, fee=100, total_amount=600,
            balance=600, status='pending_signature', is_active=True)
        self.payment = Payment.objects.create(loan=self.loan, amount=Decimal('600.00'), scheduled_date='2030-03-04', status='unscheduled')
        self.contract = Contract.objects.create(customer=self.customer, loan=self.loan, status='signed',
            agreement_text=render_loan_agreement(self.customer, self.loan), signed_date=timezone.now(),
            typed_name='Test Customer', signer_email=self.customer.email)
        self.url = f'/api/portal/me/contracts/{self.contract.id}/download/'
        self.client.force_authenticate(self.user)

    def test_customer_downloads_frozen_pdf(self):
        frozen = self.contract.agreement_text
        self.payment.scheduled_date = '2031-05-06'
        self.payment.amount = 999
        self.payment.save()
        self.loan.principal = 999
        self.loan.save()
        with patch('contracts.pdf.build_signed_contract_pdf', wraps=build_signed_contract_pdf) as render:
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertIn('attachment;', response['Content-Disposition'])
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertTrue(response.content.startswith(b'%PDF-'))
        self.assertEqual(render.call_args.args[0].agreement_text, frozen)
        self.assertIn('2030-03-04', frozen)
        self.assertNotIn('2031-05-06', frozen)
        self.assertNotIn('ILLUSTRATIVE', frozen)

    def test_other_customer_cannot_download(self):
        other = User.objects.create_user(email='other@example.com', user_type='customer', lender=self.user.lender)
        Customer.objects.create(email=other.email, portal_user=other, lender=self.user.lender)
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_anonymous_cannot_download(self):
        self.client.force_authenticate(None)
        self.assertIn(self.client.get(self.url).status_code, (401, 403))

    def test_draft_cannot_download(self):
        self.contract.status = 'draft'
        self.contract.save()
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_signing_requires_actual_schedule(self):
        self.contract.delete()
        self.payment.delete()
        response = self.client.post('/api/portal/me/sign-contract/', {
            'typed_name': 'Test Customer', 'accepted_terms': True, 'accepted_credit_check': True,
            'accepted_banking_review': True, 'accepted_electronic_signature': True,
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('repayment schedule', response.data['error'])
        self.assertFalse(Contract.objects.filter(loan=self.loan, status='signed').exists())

    def test_cancelled_and_fee_rows_are_not_contract_installments(self):
        Payment.objects.create(loan=self.loan, amount=999, scheduled_date='2031-01-01', status='cancelled')
        Payment.objects.create(loan=self.loan, amount=50, scheduled_date='2031-02-01', type='nsf_fee')
        html = render_loan_agreement(self.customer, self.loan)
        self.assertIn('2030-03-04', html)
        self.assertNotIn('2031-01-01', html)
        self.assertNotIn('2031-02-01', html)
