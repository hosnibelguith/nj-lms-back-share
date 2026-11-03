from unittest.mock import patch
from django.test import override_settings
from rest_framework.test import APITestCase
from accounts.models import Customer, User, Lender, AuthOTPChallenge


@override_settings(DEBUG=True, DEV_OTP_CODE='123456', CELERY_TASK_ALWAYS_EAGER=True)
class ExistingAccountLoginTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='returning@example.test', password='Password123!', full_name='Returning Customer', user_type='customer', lender=Lender.default())
        self.customer = Customer.objects.create(portal_user=self.user, lender=Lender.default(), first_name='Returning', last_name='Customer', email=self.user.email, phone='4165550100', phone_normalized='+14165550100', onboarding_stage='banking_verification')

    def lookup(self, email='returning@example.test', phone='4165550100'):
        return self.client.post('/api/portal/signup/check-account/', {'email': email, 'phone': phone}, format='json')

    def test_both_matches_and_no_mutations_or_automatic_delivery(self):
        result = self.lookup('RETURNING@example.test', '(416) 555-0100')
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.data['login_options'], [{'identifier': self.user.email, 'delivery': 'email'}, {'identifier': '+14165550100', 'delivery': 'sms'}])
        self.assertEqual(Customer.objects.count(), 1)
        self.assertEqual(AuthOTPChallenge.objects.count(), 0)

    def test_only_matching_contact_is_returned(self):
        email = self.lookup(phone='4165550199')
        self.assertEqual(email.data['login_options'], [{'identifier': self.user.email, 'delivery': 'email'}])
        phone = self.lookup(email='other@example.test')
        self.assertEqual(phone.data['login_options'], [{'identifier': '+14165550100', 'delivery': 'sms'}])
        self.assertNotIn(self.user.email, str(phone.data))

    def test_new_applicant_has_no_options(self):
        result = self.lookup('new@example.test', '4165550199')
        self.assertEqual(result.data, {'existing_account': False, 'login_options': []})

    def test_duplicate_signup_returns_matching_options_without_new_customer(self):
        result = self.client.post('/api/portal/signup/start/', {'first_name': 'Other', 'last_name': 'Person', 'email': 'other@example.test', 'phone': '4165550100', 'province': 'ON', 'date_of_birth': '1990-01-01', 'requested_loan_amount': '500', 'password': 'Different123!', 'confirm_password': 'Different123!'}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['action'], 'existing_customer')
        self.assertEqual(result.data['login_options'], [{'identifier': '+14165550100', 'delivery': 'sms'}])
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('Password123!'))
        self.assertEqual(Customer.objects.count(), 1)

    def test_password_login_accepts_phone_and_email(self):
        for identifier in ['(416) 555-0100', 'RETURNING@example.test']:
            result = self.client.post('/api/portal/login/', {'email': identifier, 'password': 'Password123!'}, format='json')
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(str(result.data['customer']['id']), str(self.customer.pk))

    def test_wrong_password_and_disabled_account_are_rejected(self):
        result = self.client.post('/api/portal/login/', {'email': '4165550100', 'password': 'WrongPassword!'}, format='json')
        self.assertEqual(result.status_code, 400)
        self.user.is_active = False
        self.user.save(update_fields=['is_active'])
        self.assertTrue(self.lookup().data['existing_account'])
        for identifier in ['4165550100', self.user.email]:
            result = self.client.post('/api/portal/login/', {'email': identifier, 'password': 'Password123!'}, format='json')
            self.assertEqual(result.status_code, 400)
            result = self.client.post('/api/portal/login/request-otp/', {'identifier': identifier}, format='json')
            self.assertEqual(result.status_code, 400)

    @patch('accounts.serializers.send_sms_otp_task.delay')
    @patch('accounts.serializers.send_email_otp_task.delay')
    def test_selected_otp_channel_and_resume_same_customer(self, email_send, sms_send):
        for identifier, delivery in [(self.user.email, 'email'), ('4165550100', 'sms')]:
            result = self.client.post('/api/portal/login/request-otp/', {'identifier': identifier}, format='json')
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(result.data['delivery'], delivery)
            verified = self.client.post('/api/portal/login/verify-otp/', {'challenge_id': result.data['challenge_id'], 'code': '123456'}, format='json')
            self.assertEqual(verified.status_code, 200, verified.data)
            self.assertEqual(str(verified.data['customer']['id']), str(self.customer.pk))
        email_send.assert_called_once()
        sms_send.assert_called_once()
        self.assertEqual(Customer.objects.count(), 1)

    def test_contacts_matching_different_customers_are_not_merged(self):
        other = User.objects.create_user(email='other@example.test', password='OtherPassword123!', full_name='Other Customer', user_type='customer', lender=Lender.default())
        Customer.objects.create(portal_user=other, lender=Lender.default(), first_name='Other', last_name='Customer', email=other.email, phone='4165550199', phone_normalized='+14165550199')
        result = self.lookup(self.user.email, '4165550199')
        self.assertEqual(result.data['login_options'], [{'identifier': self.user.email, 'delivery': 'email'}, {'identifier': '+14165550199', 'delivery': 'sms'}])
        login = self.client.post('/api/portal/login/', {'email': '4165550199', 'password': 'Password123!'}, format='json')
        self.assertEqual(login.status_code, 400)
        self.assertEqual(Customer.objects.count(), 2)
