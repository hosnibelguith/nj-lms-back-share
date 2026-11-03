from datetime import timedelta
from decimal import Decimal
from django.utils import timezone
from rest_framework.test import APITestCase
from accounts.models import Customer, User
from loans.models import Loan
from loans.services import LoanService


class ReapplicationGuardTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='borrower@example.test', password='Password123!',
            full_name='Existing Borrower', user_type='customer')
        self.customer = Customer.objects.create(portal_user=self.user,
            lender=self.user.effective_lender, email=self.user.email, first_name='Existing',
            last_name='Borrower', phone='4165550100', phone_normalized='+14165550100')
        self.old = self.loan('human_declined')
        self.active = self.loan('active')

    def loan(self, status):
        return Loan.objects.create(customer=self.customer, principal=Decimal('500'),
            total_amount=Decimal('500'), balance=Decimal('500'), status=status)

    def test_eft_and_emt_borrowers_cannot_bypass_eligibility(self):
        self.client.force_authenticate(self.user)
        for mode in ['eft', 'interac']:
            with self.subTest(mode=mode):
                self.active.collection_mode = mode
                self.active.save(update_fields=['collection_mode'])
                dashboard = self.client.get('/api/portal/me/dashboard/')
                self.assertFalse(dashboard.data['can_start_new_application'])
                self.assertFalse(dashboard.data['can_renew'])
                for path in ['start-new-application', 'start-early-renewal']:
                    response = self.client.post(f'/api/portal/me/{path}/', {}, format='json')
                    self.assertEqual(response.status_code, 400, response.data)
                self.assertEqual(self.customer.loans.count(), 2)

    def test_collection_or_stopped_loan_also_blocks_reapplication(self):
        for status in ['defaulted', 'stopped']:
            Loan.objects.filter(pk=self.active.pk).update(status=status)
            self.assertFalse(LoanService.can_start_new_application(self.customer))
            with self.assertRaises(ValueError):
                LoanService.start_new_application(self.customer)

    def test_legacy_application_cannot_duplicate_by_phone_or_email_case(self):
        for email, phone in [('different@example.test', '(416) 555-0100'),
                             ('BORROWER@example.test', '4165550199')]:
            response = self.client.post('/api/portal/apply/', {
                'first_name': 'Other', 'last_name': 'Applicant', 'email': email, 'phone': phone,
                'province': 'ON', 'date_of_birth': '1990-01-01', 'requested_loan_amount': '500',
                'password': 'Password123!', 'confirm_password': 'Password123!',
            }, format='json')
            self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(Customer.objects.count(), 1)
        self.assertEqual(Loan.objects.count(), 2)

    def test_staff_generic_create_cannot_bypass_renewal(self):
        staff = User.objects.create_user(email='staff@example.test', password='Password123!',
            full_name='Staff', user_type='staff', is_staff=True, permission_level=4)
        self.client.force_authenticate(staff)
        response = self.client.post('/api/loans/', {'customer': str(self.customer.pk),
            'principal': '500', 'fee': '0', 'type': 'nojuice'}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self.customer.loans.count(), 2)

    def test_staff_loans_are_newest_first(self):
        staff = User.objects.create_user(email='staff@example.test', password='Password123!',
            full_name='Staff', user_type='staff', is_staff=True, permission_level=4)
        self.client.force_authenticate(staff)
        Loan.objects.filter(pk=self.old.pk).update(created_at=timezone.now()-timedelta(days=30))
        response = self.client.get(f'/api/customers/{self.customer.pk}/loans/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([str(row['id']) for row in response.data], [str(self.active.pk), str(self.old.pk)])

    def test_customer_can_start_paid_off_renewal_and_cannot_submit_twice(self):
        Loan.objects.filter(pk=self.active.pk).update(status='paid_off', balance=0)
        self.client.force_authenticate(self.user)
        response = self.client.post('/api/portal/me/start-renewal/', {'requested_amount': '800.00'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        renewed = Loan.objects.get(pk=response.data['loan_id'])
        self.assertEqual(renewed.customer_id, self.customer.pk)
        self.assertEqual(renewed.renewal_source_loan_id, self.active.pk)
        self.assertIsNone(renewed.previous_loan_id)
        self.assertEqual(renewed.principal, Decimal('800.00'))
        self.assertEqual(renewed.status, 'ibv_pending')
        self.assertEqual(response.data['next_url'], '/customer/banking')
        repeated = self.client.post('/api/portal/me/start-renewal/', {'requested_amount': '800.00'}, format='json')
        self.assertEqual(repeated.status_code, 400)
        self.assertEqual(self.customer.loans.count(), 3)

    def test_customer_renewal_rejects_invalid_amounts_and_active_borrowers(self):
        self.client.force_authenticate(self.user)
        for amount in [None, '0', '-10', 'NaN', 'Infinity', 'abc', '100000000', '100.001', '800']:
            payload = {} if amount is None else {'requested_amount': amount}
            response = self.client.post('/api/portal/me/start-renewal/', payload, format='json')
            self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self.customer.loans.count(), 2)

    def test_customer_renewal_requires_login(self):
        response = self.client.post('/api/portal/me/start-renewal/', {'requested_amount': '800'}, format='json')
        self.assertIn(response.status_code, [401, 403])
