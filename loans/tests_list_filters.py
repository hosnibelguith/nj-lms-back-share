"""Loans list filters that take several values at once (status dock + advanced filters)."""
from decimal import Decimal

from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import Customer, Lender, User
from loans.models import FundedPayment, Loan


class LoanListMultiValueFilterTests(APITestCase):
    def setUp(self):
        lender = Lender.default()
        staff = User.objects.create_user(email='filters@example.test', password='x', full_name='Staff',
                                         user_type='staff', is_staff=True, permission_level=4, lender=lender)
        self.client.force_authenticate(staff)
        self.on = Customer.objects.create(lender=lender, first_name='On', last_name='Tario', email='on@example.test',
                                          phone='4165550101', province='ON', status='active')
        self.qc = Customer.objects.create(lender=lender, first_name='Que', last_name='Bec', email='qc@example.test',
                                          phone='4165550102', province='QC', status='active')

    def make(self, status, customer=None, **extra):
        return Loan.objects.create(customer=customer or self.on, principal=Decimal('200.00'), fee=Decimal('40.00'),
                                   total_amount=Decimal('240.00'), balance=Decimal('240.00'), status=status, **extra)

    def listed(self, **params):
        response = self.client.get('/api/loans/', params)
        self.assertEqual(response.status_code, 200, response.data)
        return {row['id'] for row in response.data['results']}

    def test_status_buckets_combine_with_or_and_match_the_dock_counts(self):
        signed = self.make('pending_funding', contract_signed_at=timezone.now())
        unsigned = self.make('pending_funding')
        failed = self.make('pending_funding', contract_signed_at=timezone.now())
        FundedPayment.objects.create(loan=failed, amount=failed.principal, method='eft', status='failed',
                                     processor_transaction_id='multi-filter-fail-1')
        sent = self.make('pending_funding', contract_signed_at=timezone.now())
        FundedPayment.objects.create(loan=sent, amount=sent.principal, method='eft', status='processing',
                                     processor_transaction_id='multi-filter-sent-1')
        expired = self.make('expired')
        eft = self.make('active', collection_mode='eft')
        interac = self.make('active', collection_mode='interac')

        self.assertEqual(self.listed(status='approved_pending_signature,expired'), {str(unsigned.id), str(expired.id)})
        self.assertEqual(self.listed(status='funding_failed'), {str(failed.id)})
        self.assertEqual(self.listed(status='approved_pending_funding'), {str(signed.id), str(failed.id)})
        self.assertEqual(self.listed(status='interac_active,expired'), {str(interac.id), str(expired.id)})
        self.assertEqual(self.listed(status='eft_active'), {str(eft.id)})

        summary = self.client.get('/api/loans/status-summary/').data
        self.assertEqual(summary['approved_pending_signature'], 1)
        self.assertEqual(summary['pending_funding'], 2)
        self.assertEqual(summary['funding_failed'], 1)

    def test_single_pending_funding_value_keeps_its_old_meaning(self):
        signed = self.make('pending_funding', contract_signed_at=timezone.now())
        unsigned = self.make('pending_funding')
        sent = self.make('pending_funding', contract_signed_at=timezone.now())
        FundedPayment.objects.create(loan=sent, amount=sent.principal, method='eft', status='processing',
                                     processor_transaction_id='multi-filter-sent-2')
        self.assertEqual(self.listed(status='pending_funding'), {str(signed.id), str(unsigned.id)})

    def test_contract_filter_narrows_the_selected_statuses(self):
        signed = self.make('pending_funding', contract_signed_at=timezone.now())
        expired = self.make('expired')
        self.assertEqual(self.listed(status='approved_pending_funding,expired', contract_signed='false'),
                         {str(expired.id)})
        self.assertEqual(self.listed(status='approved_pending_funding,expired', contract_signed='true'),
                         {str(signed.id)})

    def test_decline_reasons_provinces_and_ai_decisions_take_several_values(self):
        withdrawn = self.make('human_declined', decline_reason='withdrawal all')
        no_job = self.make('human_declined', customer=self.qc, decline_reason='no job\nComment: left work')
        self.make('human_declined', decline_reason='too many loans')
        approved_ai = self.make('pending', ai_decision='approved')
        review_ai = self.make('pending', customer=self.qc, ai_decision='review_required')
        self.make('pending', ai_decision='declined')

        self.assertEqual(self.listed(decline_reason='withdrawal all,no job'), {str(withdrawn.id), str(no_job.id)})
        self.assertEqual(self.listed(ai_decision='approved,review_required'), {str(approved_ai.id), str(review_ai.id)})
        self.assertEqual(self.listed(province='QC'), {str(no_job.id), str(review_ai.id)})
        self.assertEqual(len(self.listed(province='ON,QC')), 6)

    def test_new_decline_reason_is_accepted(self):
        loan = self.make('pending')
        response = self.client.post(f'/api/loans/{loan.id}/decline/', {'reason': 'withdrawal all'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        loan.refresh_from_db()
        self.assertEqual(loan.status, 'human_declined')
        self.assertTrue(loan.decline_reason.startswith('withdrawal all'))
