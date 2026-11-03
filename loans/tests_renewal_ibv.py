from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase
from accounts.models import Customer, CustomerDocument, Lender, User
from banking.models import BankAccount, BankConnection
from loans.models import Loan, Payment
from loans.services import LoanService
from loans.ibv_policy import ibv_satisfied


@override_settings(STORAGES={'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'}})
class RenewalIbvTests(APITestCase):
    def setUp(self):
        self.lender = Lender.default()
        self.staff = User.objects.create_user(email='ibv-staff@example.com', password='test', user_type='staff', is_staff=True, permission_level=5, lender=self.lender)
        self.user = User.objects.create_user(email='ibv-client@example.com', password='test', user_type='customer', lender=self.lender)
        self.customer = Customer.objects.create(lender=self.lender, portal_user=self.user, first_name='Renewal', last_name='Tester', email=self.user.email, province='ON', banking_verified=False)
        self.old = Loan.objects.create(customer=self.customer, principal=500, total_amount=500, balance=0, status='paid_off', funded_at=timezone.now())
        self.loan = Loan.objects.create(customer=self.customer, previous_loan=self.old, principal=500, total_amount=500, balance=500, status='ibv_pending')
        Payment.objects.create(loan=self.loan, amount=500, scheduled_date=timezone.localdate()+timedelta(days=14), status='scheduled')
        self.client.force_authenticate(self.user)

    def optional(self):
        self.lender.renewal_ibv_policy = 'optional'
        self.lender.save(update_fields=['renewal_ibv_policy'])

    def sign(self):
        return self.client.post('/api/portal/me/sign-contract/', {'typed_name': self.customer.full_name, 'accepted_terms': True, 'accepted_credit_check': True, 'accepted_banking_review': True, 'accepted_electronic_signature': True}, format='json')

    def test_mandatory_renewal_blocks_skip_contract_approval_and_funding(self):
        self.assertEqual(self.client.post('/api/portal/me/skip-ibv/').status_code, 400)
        self.assertEqual(self.client.get('/api/portal/me/contract-preview/').status_code, 403)
        self.client.force_authenticate(self.staff)
        self.assertEqual(self.client.post(f'/api/loans/{self.loan.id}/approve/', {}, format='json').status_code, 400)
        self.loan.status = 'pending_funding'
        self.loan.contract_signed_at = timezone.now()
        self.loan.save()
        with self.assertRaisesRegex(ValueError, 'IBV'):
            LoanService.fund_loan(self.loan)

    def test_first_application_cannot_skip_even_when_renewals_optional(self):
        self.optional()
        self.loan.previous_loan = None
        self.loan.save(update_fields=['previous_loan'])
        self.assertFalse(self.client.get('/api/portal/me/banking/').data['can_skip_ibv'])
        self.assertEqual(self.client.post('/api/portal/me/skip-ibv/').status_code, 400)
        self.client.force_authenticate(self.staff)
        self.assertEqual(self.client.post(f'/api/loans/{self.loan.id}/approve/', {}, format='json').status_code, 400)
        with self.assertRaisesRegex(ValueError, 'IBV'):
            LoanService.approve_loan(self.loan, approved_by=self.staff)

    def test_optional_skip_is_audited_and_allows_contract_without_marking_verified(self):
        self.optional()
        self.assertTrue(self.client.get('/api/portal/me/banking/').data['can_skip_ibv'])
        self.assertEqual(self.client.get('/api/portal/me/contract-preview/').status_code, 200)
        for _ in range(2):
            response = self.client.post('/api/portal/me/skip-ibv/')
            self.assertEqual(response.status_code, 200, response.data)
        self.loan.refresh_from_db(); self.customer.refresh_from_db()
        self.assertFalse(self.customer.banking_verified)
        self.assertIsNotNone(self.loan.ibv_skipped_at)
        self.assertEqual(self.customer.activities.filter(metadata__action='skip_renewal_ibv').count(), 1)
        dashboard = self.client.get('/api/portal/me/dashboard/')
        self.assertEqual(dashboard.data['next_url'], '/customer/contracts')
        self.assertTrue(dashboard.data['customer']['can_access_contract'])
        response = self.sign()
        self.assertEqual(response.status_code, 200, response.data)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'pending_id')

    def test_staff_can_approve_optional_renewal_without_ibv(self):
        self.optional()
        self.client.force_authenticate(self.staff)
        response = self.client.post(f'/api/loans/{self.loan.id}/approve/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.loan.refresh_from_db(); self.customer.refresh_from_db()
        self.assertIsNotNone(self.loan.approved_at)
        self.assertIsNotNone(self.loan.ibv_skipped_at)
        self.assertFalse(self.customer.banking_verified)

    def test_switching_back_to_mandatory_blocks_skipped_renewal(self):
        self.optional()
        self.client.post('/api/portal/me/skip-ibv/')
        self.lender.renewal_ibv_policy = 'mandatory'
        self.lender.save(update_fields=['renewal_ibv_policy'])
        self.assertEqual(self.client.get('/api/portal/me/contract-preview/').status_code, 403)

    def test_verified_first_application_can_still_be_approved(self):
        self.loan.previous_loan = None
        self.loan.status = 'pending'
        self.loan.save()
        self.customer.banking_verified = True
        self.customer.save()
        self.client.force_authenticate(self.staff)
        response = self.client.post(f'/api/loans/{self.loan.id}/approve/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)

    def test_setting_roundtrip_validation_and_permissions(self):
        payload = {'nsf_fee_amount': '50.00', 'brokerage_percent': '70.00', 'interest_percent': '35.00', 'renewal_ibv_policy': 'optional'}
        path = '/api/loans/lending-settings/'
        self.assertEqual(self.client.patch(path, payload, format='json').status_code, 403)
        self.client.force_authenticate(self.staff)
        response = self.client.patch(path, payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['renewal_ibv_policy'], 'optional')
        payload['renewal_ibv_policy'] = 'anything'
        self.assertEqual(self.client.patch(path, payload, format='json').status_code, 400)

    def test_optional_renewal_can_fund_with_manual_account(self):
        self._fund_with_manual_account()

    @patch('loans.zumrails.ZumRailsService._is_dry_run', return_value=True)
    def _fund_with_manual_account(self, dry_run, first_application=False):
        self.optional()
        self.client.post('/api/portal/me/skip-ibv/')
        self.loan.refresh_from_db()
        self.loan.previous_loan = None
        self.loan.renewal_source_loan = None if first_application else self.old
        self.loan.status = 'pending_funding'
        self.loan.approved_at = timezone.now()
        self.loan.contract_signed_at = timezone.now()
        connection = BankConnection.objects.create(customer=self.customer, provider='manual', login_id='manual-test')
        account = BankAccount.objects.create(customer=self.customer, connection=connection, external_id='manual-test', institution_number='003', transit_number='12345', account_number='1234567890', is_manual_entry=True)
        self.loan.bank_account = account
        self.loan.collections_account = account
        self.loan.save()
        CustomerDocument.objects.create(customer=self.customer, document_type='government_id', file='test.pdf')
        self.client.force_authenticate(self.staff)
        response = self.client.post(f'/api/loans/{self.loan.id}/funding/initiate/', {'method':'eft', 'schedule_confirmed':True, 'override_confirmed':True}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.loan.refresh_from_db(); self.customer.refresh_from_db()
        self.assertEqual(self.loan.status, 'active')
        self.assertFalse(self.customer.banking_verified)

    def test_paid_off_renewal_is_optional_without_a_balance_transfer(self):
        self.optional()
        self.loan.delete()
        renewed = LoanService.start_paid_off_renewal(self.customer, user=self.staff, requested_amount=Decimal('500.00'))
        self.assertIsNone(renewed.previous_loan_id)
        self.assertEqual(renewed.renewal_source_loan_id, self.old.id)
        self.assertEqual(self.client.post('/api/portal/me/skip-ibv/').status_code, 200)
        renewed.refresh_from_db()
        self.assertTrue(ibv_satisfied(renewed))

    def test_mandatory_renewal_remains_mandatory_after_staff_approval_timestamp(self):
        self.loan.approved_at = timezone.now()
        self.loan.status = 'pending_funding'
        self.loan.save()
        self.assertEqual(self.client.get('/api/portal/me/contract-preview/').status_code, 403)

    def test_signed_agreement_remains_readable_after_funding_without_ibv(self):
        from contracts.models import Contract
        self.optional()
        self.client.post('/api/portal/me/skip-ibv/')
        self.loan.refresh_from_db()
        self.loan.status = 'active'
        self.loan.save(update_fields=['status'])
        Contract.objects.create(customer=self.customer, loan=self.loan, status='signed', signed_date=timezone.now(), agreement_text='Signed test agreement')
        self.assertEqual(self.client.get('/api/portal/me/contract-preview/').status_code, 200)
        self.assertTrue(self.client.get('/api/portal/me/').data['can_access_contract'])

    def test_early_renewal_offers_skip_after_resetting_prior_verification(self):
        self.optional()
        self.loan.delete()
        self.old.status = 'active'
        self.old.balance = Decimal('100.00')
        self.old.total_amount = Decimal('100.00')
        self.old.save()
        Payment.objects.create(loan=self.old, amount=500, status='completed', scheduled_date=timezone.localdate()-timedelta(days=14), processed_at=timezone.now())
        Payment.objects.create(loan=self.old, amount=100, status='scheduled', scheduled_date=timezone.localdate()+timedelta(days=14))
        self.customer.banking_verified = True
        self.customer.save(update_fields=['banking_verified'])
        renewed = LoanService.start_early_renewal(self.customer, user=self.staff, requested_amount=Decimal('500.00'))
        self.customer.refresh_from_db()
        self.assertFalse(self.customer.banking_verified)
        self.assertEqual(renewed.previous_loan_id, self.old.id)
        self.assertTrue(self.client.get('/api/portal/me/banking/').data['can_skip_ibv'])
        self.assertEqual(self.client.post('/api/portal/me/skip-ibv/').status_code, 200)

    def test_existing_paid_off_renewal_is_recognized_from_audit_history(self):
        import importlib
        from types import SimpleNamespace
        from django.apps import apps
        from django.db import connection
        from activity.models import ActivityHistory
        self.optional()
        self.loan.previous_loan = None
        self.loan.save(update_fields=['previous_loan'])
        ActivityHistory.objects.create(customer=self.customer, loan=self.loan, type='loan_renewed', title='Renewal Started', metadata={'action': 'start_paid_off_renewal', 'paid_off_loan_id': str(self.old.id)})
        migrate = importlib.import_module('loans.migrations.0036_backfill_renewal_source').backfill
        for _ in range(2):
            migrate(apps, SimpleNamespace(connection=connection))
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.renewal_source_loan_id, self.old.id)
        self.assertEqual(self.client.post('/api/portal/me/skip-ibv/').status_code, 200)

    def first_application(self, policy):
        self.loan.previous_loan = None
        self.loan.save(update_fields=['previous_loan'])
        self.lender.applications_ibv_policy = policy
        self.lender.save(update_fields=['applications_ibv_policy'])

    def test_optional_first_application_can_skip_sign_and_approve(self):
        self.first_application('optional')
        banking = self.client.get('/api/portal/me/banking/').data
        self.assertEqual(banking['ibv_policy'], 'optional')
        self.assertTrue(banking['can_skip_ibv'])
        self.assertEqual(self.client.post('/api/portal/me/skip-ibv/').status_code, 200)
        self.assertEqual(self.customer.activities.filter(metadata__action='skip_application_ibv').count(), 1)
        self.assertEqual(self.client.get('/api/portal/me/contract-preview/').status_code, 200)
        self.assertEqual(self.sign().status_code, 200)
        self.client.force_authenticate(self.staff)
        response = self.client.post(f'/api/loans/{self.loan.id}/approve/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.customer.refresh_from_db()
        self.assertFalse(self.customer.banking_verified)

    def test_not_required_first_application_goes_directly_to_contract(self):
        self.first_application('not_required')
        dashboard = self.client.get('/api/portal/me/dashboard/').data
        self.assertEqual(dashboard['next_url'], '/customer/contracts')
        self.assertTrue(dashboard['customer']['can_access_contract'])
        self.assertEqual(self.client.get('/api/portal/me/contract-preview/').status_code, 200)
        self.assertEqual(self.sign().status_code, 200)
        self.client.force_authenticate(self.staff)
        response = self.client.post(f'/api/loans/{self.loan.id}/approve/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.customer.refresh_from_db()
        self.assertFalse(self.customer.banking_verified)

    def test_application_policy_does_not_override_mandatory_renewals(self):
        self.lender.applications_ibv_policy = 'not_required'
        self.lender.save(update_fields=['applications_ibv_policy'])
        self.assertEqual(self.client.get('/api/portal/me/contract-preview/').status_code, 403)
        self.assertFalse(self.client.get('/api/portal/me/banking/').data['can_skip_ibv'])

    def test_new_application_settings_validation_and_lender_isolation(self):
        other = Lender.objects.create(name='Other policy', slug='other-policy')
        payload = {'nsf_fee_amount': '50', 'brokerage_percent': '70', 'interest_percent': '35', 'applications_ibv_policy': 'not_required'}
        path = '/api/loans/lending-settings/'
        self.assertEqual(self.client.patch(path, payload, format='json').status_code, 403)
        self.client.force_authenticate(self.staff)
        for policy in ['mandatory', 'optional', 'not_required']:
            payload['applications_ibv_policy'] = policy
            response = self.client.patch(path, payload, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['applications_ibv_policy'], policy)
        other.refresh_from_db()
        self.assertEqual(other.applications_ibv_policy, 'mandatory')
        payload['applications_ibv_policy'] = 'invalid'
        self.assertEqual(self.client.patch(path, payload, format='json').status_code, 400)
        payload['applications_ibv_policy'] = 'optional'
        payload['renewal_ibv_policy'] = 'not_required'
        self.assertEqual(self.client.patch(path, payload, format='json').status_code, 400)

    def test_mandatory_requires_requested_reverification(self):
        self.customer.banking_verified = True
        self.customer.ibv_refill_requested = True
        self.customer.save()
        self.assertFalse(ibv_satisfied(self.loan))
        self.assertEqual(self.client.get('/api/portal/me/contract-preview/').status_code, 403)

    def test_optional_first_application_can_fund_with_manual_account(self):
        self.first_application('optional')
        self._fund_with_manual_account(first_application=True)

    def test_not_required_first_application_can_fund_with_manual_account(self):
        self.first_application('not_required')
        self._fund_with_manual_account(first_application=True)

    def test_optional_direct_signing_records_skip_and_advances_portal(self):
        self.first_application('optional')
        self.assertEqual(self.sign().status_code, 200)
        self.loan.refresh_from_db()
        self.assertIsNotNone(self.loan.ibv_skipped_at)
        self.assertNotEqual(self.client.get('/api/portal/me/dashboard/').data['next_url'], '/customer/banking')

    def test_optional_first_application_staff_approval_without_prior_skip(self):
        self.first_application('optional')
        self.client.force_authenticate(self.staff)
        response = self.client.post(f'/api/loans/{self.loan.id}/approve/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.loan.refresh_from_db()
        self.assertIsNotNone(self.loan.ibv_skipped_at)

    def test_skippable_ibv_does_not_send_reminders_or_expire(self):
        from accounts.models import GlobalSetting
        from communications.models import Communication
        from communications.tasks import send_loan_workflow_reminders
        GlobalSetting.objects.update_or_create(key='LOAN_WORKFLOW_REMINDERS_ENABLED', defaults={'value': 'True'})
        GlobalSetting.objects.update_or_create(key='LOAN_WORKFLOW_REMINDER_MAX_DAYS', defaults={'value': '1'})
        Communication.objects.create(customer=self.customer, loan=self.loan, type='email', direction='outbound', template_name='IBV Reminder Template')
        for policy in ['optional', 'not_required']:
            self.first_application(policy)
            result = send_loan_workflow_reminders()
            self.loan.refresh_from_db()
            self.assertEqual(result['ibv_expired'], 0)
            self.assertEqual(result['ibv_sent'], 0)
            self.assertEqual(self.loan.status, 'ibv_pending')
