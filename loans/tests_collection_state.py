from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import Customer, Lender, User
from .collection_state import interac_arrangement, recover_after_receipt
from .collection_policy import should_enter_collections, should_stop_collections
from .models import Loan, Payment, CollectionPayment
from .services import LoanService
from .tasks import check_defaulted_loans, process_scheduled_payments
from .zumrails import CollectionService, SettlementService


class CollectionStateTests(APITestCase):
    def setUp(self):
        self.lender = Lender.objects.create(name='State Tests', slug='state-tests')
        self.staff = User.objects.create_user(email='state@example.test', password='test',
            full_name='State Agent', lender=self.lender, user_type='staff', is_staff=True, permission_level=2)
        self.customer = Customer.objects.create(first_name='State', last_name='Test',
            email='state-customer@example.test', phone='4165550998', lender=self.lender, status='collections')
        self.loan = Loan.objects.create(customer=self.customer, principal=500, fee=300,
            total_amount=800, balance=800, status='defaulted', is_active=False,
            funded_at=timezone.now() - timedelta(days=30))
        self.failed = Payment.objects.create(loan=self.loan, amount=200, status='nsf',
            scheduled_date=timezone.localdate() - timedelta(days=7))
        self.failure = CollectionPayment.objects.create(loan=self.loan, payment=self.failed,
            amount=200, status='failed', failure_reason='NSF',
            initiated_at=timezone.now() - timedelta(days=9), returned_at=timezone.now() - timedelta(days=7))
        self.next = Payment.objects.create(loan=self.loan, amount=200, status='scheduled',
            scheduled_date=timezone.localdate() + timedelta(days=7))
        self.client.force_authenticate(self.staff)

    def test_manual_receipt_recovers_and_old_failure_does_not_redefault(self):
        payment = LoanService.record_payment(self.loan, Decimal('50'), user=self.staff)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'active')
        self.assertEqual(self.loan.get_status_display(), 'EftActive')
        self.assertEqual(self.loan.balance, Decimal('750'))
        self.assertEqual(self.loan.collections_recovery_payment_id, payment.id)
        self.assertFalse(should_enter_collections(self.loan, ''))
        self.assertFalse(should_stop_collections(self.loan, ''))
        check_defaulted_loans()
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'active')
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.status, 'active')

    def resume_request(self, **overrides):
        payload = dict(confirmed=True, start_date=str(timezone.localdate() + timedelta(days=14)),
                       frequency='bi-weekly', payment_amount='200')
        payload.update(overrides)
        return self.client.post(f'/api/loans/{self.loan.pk}/resume-eft/', payload, format='json')

    def test_resume_eft_preserves_multiple_receipts_and_remaining_balance(self):
        interac_arrangement(self.loan, self.staff)
        self.loan.refresh_from_db()
        receipts = [LoanService.record_payment(self.loan, Decimal('50'), user=self.staff)]
        self.loan.refresh_from_db()
        receipts.append(LoanService.record_payment(self.loan, Decimal('25'), user=self.staff))
        response = self.resume_request()
        self.assertEqual(response.status_code, 200, response.data)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.get_status_display(), 'EftActive')
        self.assertEqual(self.loan.balance, Decimal('725'))
        self.assertEqual(sum(self.loan.payments.filter(status='scheduled').values_list('amount', flat=True)), Decimal('725'))
        for receipt in receipts:
            receipt.refresh_from_db()
            self.assertEqual(receipt.status, 'completed')
        self.failed.refresh_from_db()
        self.assertEqual(self.failed.status, 'nsf')
        self.assertFalse(should_enter_collections(self.loan, ''))
        self.assertEqual(self.resume_request().status_code, 400)

    def test_resume_eft_uses_chosen_amount_for_the_whole_balance(self):
        interac_arrangement(self.loan, self.staff)
        self.loan.balance = Decimal('420.00')
        self.loan.total_amount = Decimal('420.00')
        self.loan.save(update_fields=['balance', 'total_amount', 'updated_at'])
        collection = CollectionPayment.objects.create(
            loan=self.loan,
            payment=self.failed,
            amount=Decimal('140.54'),
            status='failed',
            failure_reason='EftFailedInsufficientFunds',
            initiated_at=timezone.now() - timedelta(days=20),
            returned_at=timezone.now() - timedelta(days=18),
        )
        Payment.objects.create(
            loan=self.loan,
            amount=Decimal('140.54'),
            status='unscheduled',
            type='scheduled',
            scheduled_date=timezone.localdate() + timedelta(days=40),
            notes=(
                f'{LoanService.COLLECTION_FAILURE_FEE_NOTE}\n'
                f'Collection failure id: {collection.id}\n'
                'NSF fee: $50.00\n'
                'Extension interest: $0.00'
            ),
        )
        start = timezone.localdate() + timedelta(days=14)
        response = self.resume_request(payment_amount='140.00', start_date=str(start))
        self.assertEqual(response.status_code, 200, response.data)
        self.loan.refresh_from_db()
        self.failed.refresh_from_db()
        amounts = list(
            self.loan.payments.filter(status='scheduled')
            .order_by('scheduled_date', 'created_at', 'id')
            .values_list('amount', flat=True)
        )
        self.assertEqual(amounts, [Decimal('140.00'), Decimal('140.00'), Decimal('140.00')])
        self.assertEqual(sum(amounts, Decimal('0.00')), self.loan.balance)
        self.assertEqual(self.loan.balance, Decimal('420.00'))
        self.assertEqual(self.loan.collection_mode, 'eft')
        self.assertEqual(self.failed.status, 'nsf')
        self.assertFalse(
            self.loan.payments.filter(
                status='scheduled',
                notes__startswith=LoanService.COLLECTION_FAILURE_FEE_NOTE,
            ).exists()
        )
        self.assertTrue(
            self.loan.charges.filter(
                source_key=f'fee:{collection.id}',
                amount=Decimal('50.00'),
            ).exists()
        )

    def test_resume_rejects_one_time_interac_on_eft_loan(self):
        LoanService.record_payment(self.loan, Decimal('50'), user=self.staff)
        self.assertEqual(self.resume_request().status_code, 400)

    def test_resume_requires_confirmation_and_future_date(self):
        interac_arrangement(self.loan, self.staff)
        self.assertEqual(self.resume_request(confirmed=False).status_code, 400)
        self.assertEqual(self.resume_request(start_date=str(timezone.localdate())).status_code, 400)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.collection_mode, 'interac')
        self.assertFalse(self.loan.payments.filter(status='scheduled').exists())

    def test_resume_rejects_pending_and_rolls_back_invalid_schedule(self):
        interac_arrangement(self.loan, self.staff)
        self.next.status = 'pending'
        self.next.save()
        self.assertEqual(self.resume_request().status_code, 400)
        self.next.status = 'unscheduled'
        self.next.save()
        self.assertEqual(self.resume_request(payment_amount='0.01').status_code, 400)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.collection_mode, 'interac')
        self.assertEqual(self.loan.balance, Decimal('800'))

    def test_resume_requires_agent_and_tenant_scope(self):
        interac_arrangement(self.loan, self.staff)
        self.staff.permission_level = 1
        self.staff.save()
        self.assertEqual(self.resume_request().status_code, 403)
        self.staff.permission_level = 2
        self.staff.lender = Lender.objects.create(name='Other resume', slug='other-resume')
        self.staff.save()
        self.assertEqual(self.resume_request().status_code, 404)

    def test_reverted_recovery_receipt_returns_to_collections(self):
        payment = LoanService.record_payment(self.loan, Decimal('50'), user=self.staff)
        LoanService.revert_recorded_payment(payment, user=self.staff)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'defaulted')
        self.assertIsNone(self.loan.collections_recovered_at)
        self.assertEqual(self.loan.balance, Decimal('800'))

    def test_backdated_payment_before_failure_does_not_recover(self):
        self.failure.returned_at = timezone.now()
        self.failure.save()
        LoanService.record_payment(self.loan, Decimal('50'),
            received_date=timezone.localdate() - timedelta(days=1), user=self.staff)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'defaulted')

    def test_one_time_payment_does_not_restart_stopped_eft(self):
        self.loan.mark_stopped()
        LoanService.record_payment(self.loan, Decimal('50'), user=self.staff)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'stopped')
        self.assertFalse(self.loan.payments.filter(status='scheduled').exists())

    def test_full_payment_is_paid_off_not_active(self):
        LoanService.record_payment(self.loan, Decimal('800'), user=self.staff)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'paid_off')

    def test_arrangement_preserves_debt_and_blocks_direct_and_scheduled_eft(self):
        self.loan.mark_stopped()
        loan = interac_arrangement(self.loan, self.staff)
        self.assertEqual(loan.get_status_display(), 'InteracActive')
        self.assertEqual(loan.balance, Decimal('800'))
        self.next.refresh_from_db()
        self.assertEqual(self.next.status, 'unscheduled')
        with self.assertRaisesMessage(ValueError, 'EFT collections are disabled'):
            CollectionService.initiate(loan, amount=Decimal('200'), user=self.staff, payment=self.next)
        # Even a subsequently edited/rebuilt scheduled row must not be sent.
        self.next.status = 'scheduled'
        self.next.scheduled_date = timezone.localdate() - timedelta(days=1)
        self.next.save()
        with patch.object(CollectionService, 'initiate') as initiate:
            process_scheduled_payments()
            initiate.assert_not_called()
        LoanService.record_payment(loan, Decimal('50'), user=self.staff)
        loan.refresh_from_db()
        self.assertEqual(loan.get_status_display(), 'InteracActive')
        self.assertFalse(loan.payments.filter(status='scheduled').exists())

    def test_processing_eft_prevents_arrangement(self):
        CollectionPayment.objects.create(loan=self.loan, payment=self.next, amount=200, status='processing')
        with self.assertRaisesMessage(ValueError, 'already processing'):
            interac_arrangement(self.loan, self.staff)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.collection_mode, 'eft')

    def test_active_mode_filters_and_arrangement_retry(self):
        loan = interac_arrangement(self.loan, self.staff)
        recovery_time = loan.collections_recovered_at
        self.assertEqual(interac_arrangement(loan, self.staff).collections_recovered_at, recovery_time)
        for status, count in [('active', 1), ('interac_active', 1), ('eft_active', 0), ('defaulted', 0)]:
            response = self.client.get('/api/loans/', {'status': status})
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['count'], count)

    def test_arrangement_cannot_access_another_lender(self):
        other = Lender.objects.create(name='Other', slug='other-state')
        self.customer.lender = other
        self.customer.save()
        response = self.client.post(f'/api/loans/{self.loan.id}/interac-arrangement/',
                                   {'confirmed': True}, format='json')
        self.assertEqual(response.status_code, 404)

    def test_arrangement_requires_confirmation_and_agent_permission(self):
        url = f'/api/loans/{self.loan.id}/interac-arrangement/'
        self.assertEqual(self.client.post(url, {}, format='json').status_code, 400)
        response = self.client.post(url, {'confirmed': True}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['status_display'], 'InteracActive')
        self.assertEqual(response.data['collection_mode'], 'interac')
        self.staff.permission_level = 1
        self.staff.save()
        self.assertEqual(self.client.post(url, {'confirmed': True}, format='json').status_code, 403)

    def test_new_failure_after_recovery_enters_collections(self):
        LoanService.record_payment(self.loan, Decimal('50'), user=self.staff)
        self.loan.refresh_from_db()
        CollectionPayment.objects.create(loan=self.loan, payment=self.next, amount=200, status='rejected',
                                         failure_reason='NSF', returned_at=timezone.now())
        self.assertTrue(should_enter_collections(self.loan, 'NSF'))

    def test_settled_next_eft_recovers_once(self):
        collection = CollectionPayment.objects.create(loan=self.loan, payment=self.next, amount=200,
            status='processing', processor_transaction_id='state-test',
            initiated_at=timezone.now() - timedelta(days=5), settlement_due_at=timezone.now() - timedelta(days=1))
        with patch.object(SettlementService, 'sync_from_zum', side_effect=lambda row: row):
            self.assertTrue(SettlementService.complete_if_eligible(collection))
            self.assertFalse(SettlementService.complete_if_eligible(collection))
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, 'active')
        self.assertEqual(self.loan.balance, Decimal('600'))

    def test_old_inflight_eft_does_not_override_later_failure(self):
        self.next.status = 'completed'
        self.next.save()
        collection = CollectionPayment.objects.create(loan=self.loan, payment=self.next, amount=200,
            status='completed', initiated_at=timezone.now() - timedelta(days=10), settled_at=timezone.now())
        loan = recover_after_receipt(self.loan, self.next, collection=collection)
        self.assertEqual(loan.status, 'defaulted')
