"""Preview or apply an explicitly selected set of missed-agreement restarts."""
import json
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from loans.models import Loan
from loans.collection_state import restart_on_next_pay_date
from loans.collection_policy import should_stop_collections, should_enter_collections


class Command(BaseCommand):
    help = 'Restart selected stopped EFT agreements on their next future pay date. Preview by default.'

    def add_arguments(self, parser):
        parser.add_argument('--loan-id', action='append', required=True)
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        ids = set(options['loan_id'])
        with transaction.atomic():
            loans = list(Loan.objects.select_for_update().filter(pk__in=ids).order_by('pk'))
            if len(loans) != len(ids):
                raise CommandError('One or more selected loans do not exist.')
            results = []
            for loan in loans:
                before = (loan.balance, loan.fee, loan.total_amount, loan.funded_at, loan.collections_account_id)
                try:
                    loan = restart_on_next_pay_date(loan)
                except ValueError as exc:
                    raise CommandError(f'{loan.pk}: {exc}') from exc
                loan.refresh_from_db()
                after = (loan.balance, loan.fee, loan.total_amount, loan.funded_at, loan.collections_account_id)
                if before != after or should_stop_collections(loan, '') or should_enter_collections(loan, ''):
                    raise CommandError(f'{loan.pk}: recovery verification failed; rolling back.')
                rows = list(loan.payments.filter(status='scheduled').order_by('scheduled_date'))
                if sum(p.amount for p in rows) != loan.balance:
                    raise CommandError(f'{loan.pk}: schedule does not match balance; rolling back.')
                results.append(dict(loan_id=str(loan.pk), customer=str(loan.customer), balance=str(loan.balance),
                    first_payment=str(rows[0].scheduled_date), payments=[dict(date=str(p.scheduled_date),amount=str(p.amount)) for p in rows]))
            self.stdout.write(json.dumps({'applied':options['apply'],'loans':results},default=str))
            if not options['apply']:
                transaction.set_rollback(True)
