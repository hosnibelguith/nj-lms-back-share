"""Preview, apply, or safely restore exact-total installment redistribution."""
import json
from pathlib import Path
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from loans.models import Loan
from loans.equal_installments import plan, apply_plan


class Command(BaseCommand):
    help = 'Default is read-only preview. Apply/restore require a saved manifest.'

    def add_arguments(self, parser):
        parser.add_argument('--manifest')
        actions = parser.add_mutually_exclusive_group()
        actions.add_argument('--apply', action='store_true')
        actions.add_argument('--restore', action='store_true')
        parser.add_argument('--loan-id', action='append')
        parser.add_argument('--database', default='default')

    def handle(self, *args, **options):
        using = options['database']
        if not options['apply'] and not options['restore']:
            qs = Loan.objects.using(using).filter(status='active', funded_at__isnull=False, interest_method='initial_balance').select_related('customer')
            if options['loan_id']:
                qs = qs.filter(pk__in=options['loan_id'])
            result = {'loans': [plan(loan) for loan in qs.order_by('id')]}
        else:
            if not options['manifest']:
                raise CommandError('A saved preview/apply manifest is required.')
            original = json.loads(Path(options['manifest']).read_text())
            result = {'loans': []}
            for entry in original['loans']:
                eligible = entry['outcome'] == ('applied' if options['restore'] else 'ready')
                if not eligible:
                    continue
                record = dict(entry)
                try:
                    with transaction.atomic(using=using):
                        loan = Loan.objects.using(using).select_for_update().get(pk=entry['loan_id'])
                        after = apply_plan(loan, entry, restore=options['restore'])
                        record['after_fingerprint'] = after
                        record['outcome'] = 'restored' if options['restore'] else 'applied'
                except (ValueError, Loan.DoesNotExist) as exc:
                    record['outcome'] = 'skipped'
                    record['reason'] = str(exc)
                result['loans'].append(record)
        self.stdout.write(json.dumps(result, default=str))
