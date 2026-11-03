from datetime import date,timedelta
from decimal import Decimal
from io import StringIO
import json,tempfile
from unittest.mock import patch
from django.test import TestCase
from django.utils import timezone
from django.core.management import call_command, CommandError
from accounts.models import Customer,User
from activity.models import ActivityHistory
from loans.models import Loan,Payment,CollectionPayment
from loans.services import LoanService
from loans.restart_agreements import restart_stopped_agreement
from loans.collection_policy import loan_failure_counts,should_stop_collections
from loans.tasks import check_defaulted_loans


class RestartAgreementTests(TestCase):
    def setUp(self):
        self.customer=Customer.objects.create(first_name='Restart',last_name='Test',email='restart@example.test',phone='4165550111')
        self.staff=User.objects.create_user(email='restart-staff@example.test',password='test',user_type='staff')
        self.loan=Loan.objects.create(customer=self.customer,principal=500,fee=300,total_amount=800,balance=800,status='stopped',is_active=False,schedule_frequency='bi-weekly',funded_at=timezone.now()-timedelta(days=60))
        self.failed=Payment.objects.create(loan=self.loan,amount=200,status='nsf',scheduled_date=date(2026,9,1))
        self.failure=CollectionPayment.objects.create(loan=self.loan,payment=self.failed,amount=200,status='failed',failure_reason='EftFailedAccountClosed',initiated_at=timezone.now()-timedelta(days=30),returned_at=timezone.now()-timedelta(days=29))
        self.fee=Payment.objects.create(loan=self.loan,amount=50,status='unscheduled',scheduled_date=date(2026,11,15),notes=f'{LoanService.COLLECTION_FAILURE_FEE_NOTE}\nCollection failure id: {self.failure.pk}\nNSF fee: $50.00\nExtension interest: $0.00')
        for i,amount in enumerate([200,200,200,150]):
            Payment.objects.create(loan=self.loan,amount=amount,status='unscheduled',scheduled_date=date(2026,10,15)+timedelta(days=14*i))
        self.restart=self.loan.log_state_event(event_type='reactivated',previous_status='stopped',new_status='active',user=self.staff,notes='Customer payment agreement')
        self.agreement=ActivityHistory.objects.create(customer=self.customer,loan=self.loan,title='Payment Schedule Adjusted',description='Customer payment agreement',type='payment_scheduled',metadata=dict(start_date='2026-10-15',payment_amount='200.00',frequency='bi-weekly',month_days=[]))
        self.stop=self.loan.log_state_event(event_type='stopped',previous_status='active',new_status='stopped',notes='Auto-stopped after missed collections')

    def repair(self):return restart_stopped_agreement(self.loan,as_of=date(2026,10,19))

    def test_next_date_balances_fee_history_and_repeat_heal(self):
        result=self.repair()
        self.assertEqual(result['next_payment_date'],'2026-10-29')
        self.assertEqual(result['balance'],'800.00')
        self.assertEqual([p['amount'] for p in result['schedule']],['200.00']*4)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.fee,Decimal('300'))
        self.assertFalse(LoanService.loan_needs_collection_failure_fee_heal(self.loan))
        LoanService.apply_missing_collection_failure_fees(self.loan)
        LoanService.apply_collection_failure_fee(self.failure,reason=self.failure.failure_reason)
        check_defaulted_loans()
        self.loan.refresh_from_db()
        self.assertEqual((self.loan.status,self.loan.balance),('active',Decimal('800')))
        self.assertEqual(loan_failure_counts(self.loan)['account_closed'],1)
        self.failed.refresh_from_db();self.assertEqual(self.failed.status,'nsf')
        self.fee.refresh_from_db();self.assertEqual(self.fee.status,'cancelled')
        self.assertIn(LoanService.ARCHIVED_FAILURE_FEE_MARKER,self.fee.notes)

    def test_regular_reactivation_sets_new_boundary(self):
        self.loan.reactivate(user=self.staff)
        self.loan.refresh_from_db()
        self.assertIsNotNone(self.loan.collections_recovered_at)
        self.assertFalse(should_stop_collections(self.loan,''))

    def test_late_old_return_does_not_stop_new_agreement(self):
        self.loan.reactivate(user=self.staff)
        late=CollectionPayment.objects.create(loan=self.loan,amount=200,status='failed',failure_reason='EftFailedAccountClosed',initiated_at=timezone.now()-timedelta(days=10),returned_at=timezone.now())
        LoanService.apply_collection_failure_fee(late,reason=late.failure_reason)
        check_defaulted_loans();self.loan.refresh_from_db()
        self.assertEqual(self.loan.status,'active')

    def test_new_failure_still_stops(self):
        self.repair()
        CollectionPayment.objects.create(loan=self.loan,amount=200,status='failed',failure_reason='EftFailedAccountClosed')
        check_defaulted_loans();self.loan.refresh_from_db()
        self.assertEqual(self.loan.status,'stopped')

    def test_three_new_nsfs_still_stop(self):
        self.repair();self.loan.refresh_from_db()
        for _ in range(2):CollectionPayment.objects.create(loan=self.loan,amount=200,status='failed',failure_reason='NSF')
        self.assertFalse(should_stop_collections(self.loan,''))
        CollectionPayment.objects.create(loan=self.loan,amount=200,status='failed',failure_reason='NSF')
        self.assertTrue(should_stop_collections(self.loan,''))

    def test_processing_blocks_repair(self):
        CollectionPayment.objects.create(loan=self.loan,amount=200,status='processing')
        with self.assertRaisesMessage(ValueError,'Processing/pending'):self.repair()

    def test_new_attempt_blocks_repair_even_if_failed(self):
        CollectionPayment.objects.create(loan=self.loan,amount=200,status='failed',failure_reason='NSF')
        with self.assertRaisesMessage(ValueError,'since latest staff'):self.repair()

    def test_future_date_kept(self):
        self.agreement.metadata['start_date']='2026-10-20';self.agreement.save()
        self.assertEqual(self.repair()['next_payment_date'],'2026-10-20')

    def test_weekend_adjusted_past_date_skips_cycle(self):
        self.agreement.metadata['start_date']='2026-10-18';self.agreement.save()
        self.assertEqual(self.repair()['next_payment_date'],'2026-10-30')

    def test_twice_monthly_days_preserved(self):
        self.loan.schedule_frequency='twice-monthly';self.loan.twice_monthly_day_1=15;self.loan.twice_monthly_day_2=29;self.loan.save()
        self.agreement.metadata.update(frequency='twice-monthly',month_days=[15,29]);self.agreement.save()
        result=self.repair()
        self.assertEqual([p['date'] for p in result['schedule'][:3]],['2026-10-29','2026-11-13','2026-11-27'])

    def test_preview_rollback_apply_and_skip(self):
        from loans.management.commands.repair_restarted_agreements import fingerprint
        original=fingerprint(self.loan)
        with tempfile.NamedTemporaryFile(mode='w+',suffix='.json') as f:
            json.dump({'loans':[{'loan_id':str(self.loan.pk)}]},f);f.flush()
            output=StringIO();call_command('repair_restarted_agreements',manifest=f.name,stdout=output)
            self.loan.refresh_from_db();self.assertEqual(fingerprint(self.loan),original)
            preview=json.loads(output.getvalue());self.assertEqual(preview['loans'][0]['outcome'],'Ready')
            f.seek(0);f.truncate();json.dump({'loans':[dict(loan_id=str(self.loan.pk),fingerprint=original,skip_reason='Excluded')]},f);f.flush()
            call_command('repair_restarted_agreements',manifest=f.name,apply=True,stdout=StringIO())
            self.assertEqual(fingerprint(self.loan),original)
            f.seek(0);f.truncate();json.dump({'loans':[dict(loan_id=str(self.loan.pk),fingerprint=original)]},f);f.flush()
            call_command('repair_restarted_agreements',manifest=f.name,apply=True,stdout=StringIO())
            self.loan.refresh_from_db();self.assertEqual(self.loan.status,'active')

    def test_changed_since_preview_aborts(self):
        with tempfile.NamedTemporaryFile(mode='w+',suffix='.json') as f:
            json.dump({'loans':[dict(loan_id=str(self.loan.pk),fingerprint='stale')]},f);f.flush()
            with self.assertRaisesMessage(CommandError,'changed since preview'):
                call_command('repair_restarted_agreements',manifest=f.name,apply=True,stdout=StringIO())
        self.loan.refresh_from_db();self.assertEqual(self.loan.status,'stopped')
