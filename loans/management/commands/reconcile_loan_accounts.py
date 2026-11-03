from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from config.tenant_context import use_tenant_database
from loans.accounting import reconcile_charges, sync_account_entries
from loans.models import Loan
from loans.services import LoanService


class Command(BaseCommand):
    help = 'Audit funded loan accounting; --apply backfills evidenced charges and allocation entries.'

    def add_arguments(self, parser):
        parser.add_argument('--database', default='default')
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        if options['database'] not in settings.TENANT_DATABASE_ALIASES:
            raise CommandError('Unknown tenant database alias.')
        checked = available = 0
        with use_tenant_database(options['database']):
            for loan in Loan.objects.filter(funded_at__isnull=False).iterator():
                checked += 1
                if options['apply']:
                    reconcile_charges(loan)
                    sync_account_entries(loan.pk)
                    loan.refresh_from_db()
                result = LoanService.daily_payoff_breakdown(loan)
                if result.get('daily_payoff_available'):
                    available += 1
                else:
                    self.stdout.write(f'{loan.pk}: ' + '; '.join(result.get('calculation_warnings', [])))
        self.stdout.write(f'Checked {checked}; reconciled {available}; requires review {checked - available}.')
