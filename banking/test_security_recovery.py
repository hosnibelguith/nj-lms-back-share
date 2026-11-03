from unittest.mock import Mock, patch
from uuid import uuid4
from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from accounts.models import Customer, User
from banking.models import BankConnection
from banking import tasks

@override_settings(CELERY_TASK_ALWAYS_EAGER=False)
class BankSecurityRecoveryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='mfa@example.test', password='test', user_type='customer')
        self.customer = Customer.objects.create(portal_user=self.user, first_name='MFA', last_name='Test', email='mfa@example.test', onboarding_stage='banking_verification')
        self.connection = BankConnection.objects.create(customer=self.customer, login_id=str(uuid4()), sync_status='pending', sync_error='Flinks pull timed out; awaiting GetAccountsDetail webhook. ({"HttpStatusCode":203,"SecurityChallenges":[{"Prompt":"private prompt"}]})')
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_legacy_challenge_exposes_action_without_private_details(self):
        response = self.client.get('/api/portal/me/banking/')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['requires_bank_action'])
        self.assertNotIn('private prompt', str(response.data))
        self.assertNotIn(self.connection.login_id, str(response.data))

    def test_timeout_is_not_security_challenge(self):
        self.connection.sync_error = 'Flinks pull timed out; awaiting GetAccountsDetail webhook.'
        self.connection.save()
        self.assertFalse(self.client.get('/api/portal/me/banking/').data['requires_bank_action'])

    def test_completed_customer_does_not_get_prompt_but_refill_does(self):
        self.customer.banking_verified = True
        self.customer.save()
        self.assertFalse(self.client.get('/api/portal/me/banking/').data['requires_bank_action'])
        with patch('banking.recovery.requests.post') as post:
            self.assertEqual(self.client.post('/api/banking/resume/').data['status'], 'COMPLETED')
            post.assert_not_called()
        self.customer.ibv_refill_requested = True
        self.customer.save()
        self.assertTrue(self.client.get('/api/portal/me/banking/').data['requires_bank_action'])

    @patch('banking.recovery.requests.post')
    def test_resume_uses_own_login_and_fresh_saved_session(self, post):
        request_id = str(uuid4())
        post.return_value = Mock(status_code=203, json=lambda: {'RequestId': request_id, 'SecurityChallenges': [{}]})
        response = self.client.post('/api/banking/resume/', {'login_id': 'someone-else'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['request_id'], request_id)
        self.assertEqual(post.call_args.kwargs['json'], {'LoginId': self.connection.login_id, 'MostRecentCached': False, 'Save': True})
        self.connection.refresh_from_db()
        self.assertTrue(self.connection.is_active)

    @patch('banking.recovery.requests.post')
    def test_unsupported_or_invalid_session_has_reconnect_fallback(self, post):
        post.return_value = Mock(status_code=401, json=lambda: {})
        self.assertEqual(self.client.post('/api/banking/resume/').data['status'], 'RECONNECT')
        post.return_value = Mock(status_code=203, json=lambda: {'RequestId': None})
        self.assertEqual(self.client.post('/api/banking/resume/').data['status'], 'RECONNECT')

    @patch('banking.views.fetch_flinks_accounts_only.delay')
    @patch('banking.recovery.requests.post')
    def test_authorized_session_uses_cache_without_second_mfa(self, post, delay):
        post.return_value = Mock(status_code=200)
        self.assertEqual(self.client.post('/api/banking/resume/').data['status'], 'SYNCING')
        delay.assert_called_once_with(str(self.connection.id), most_recent_cached=True)
        self.connection.refresh_from_db()
        self.assertIsNone(self.connection.sync_error)

    @patch('banking.views.fetch_flinks_accounts_only.delay')
    def test_completed_connect_queues_cached_pull(self, delay):
        self.assertEqual(self.client.post('/api/banking/connect/', {'login_id': str(uuid4())}).status_code, 200)
        self.assertTrue(delay.call_args.kwargs['most_recent_cached'])

    @patch('banking.views.queue_flinks_gad_repull')
    def test_retry_does_not_repeat_mfa(self, queue):
        self.assertEqual(self.client.post('/api/banking/retry-sync/').status_code, 409)
        queue.assert_not_called()

    @patch('banking.recovery.requests.post')
    def test_customer_cannot_resume_other_connection(self, post):
        user = User.objects.create_user(email='other@example.test', password='test', user_type='customer')
        Customer.objects.create(portal_user=user, first_name='Other', email='other@example.test')
        self.client.force_authenticate(user)
        self.assertEqual(self.client.post('/api/banking/resume/', {'connection_id': str(self.connection.id)}).data['status'], 'RECONNECT')
        post.assert_not_called()

    def test_anonymous_cannot_resume(self):
        self.client.force_authenticate(None)
        self.assertIn(self.client.post('/api/banking/resume/').status_code, [401, 403])

    @patch('banking.recovery.requests.post')
    def test_timeout_preserves_connection(self, post):
        import requests
        post.side_effect = requests.Timeout()
        self.assertEqual(self.client.post('/api/banking/resume/').status_code, 503)
        self.connection.refresh_from_db()
        self.assertTrue(self.connection.is_active)
        self.assertEqual(self.connection.sync_status, 'pending')

    def test_new_challenge_is_not_mislabeled_timeout(self):
        tasks._mark_awaiting_flinks_webhook(self.connection, 'SecurityChallenges: MFA needed')
        self.connection.refresh_from_db()
        self.assertTrue(self.connection.sync_error.startswith('Bank security challenge requires customer action.'))
        self.assertFalse(tasks.should_schedule_gad_repull(self.connection))

    @patch('banking.tasks.apply_flinks_accounts_detail', return_value=True)
    @patch('banking.tasks._complete_ibv_from_existing_data', return_value=False)
    @patch('banking.tasks.requests.post')
    def test_worker_cached_mode_never_starts_live_authorize(self, post, existing, apply):
        post.side_effect = [
            Mock(status_code=200, json=lambda: {'RequestId': str(uuid4())}),
            Mock(status_code=200, json=lambda: {'Accounts': [{'Transactions': [{'Id': 'test'}]}]}),
        ]
        self.assertTrue(tasks.fetch_flinks_accounts_only(str(self.connection.id), most_recent_cached=True))
        self.assertTrue(post.call_args_list[0].kwargs['json']['MostRecentCached'])
        apply.assert_called_once()

    def test_legacy_203_without_challenge_details_is_actionable(self):
        self.connection.sync_error = 'Flinks pull timed out. ({"HttpStatusCode":203})'
        self.connection.save()
        self.assertTrue(self.client.get('/api/portal/me/banking/').data['requires_bank_action'])
