"""Preview, apply, or restore recording 29% on older loans labelled 35%."""
import json
import sys
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from loans.models import Loan
from loans.rate_correction import LIVE_STATUSES, NEW_RATE, OLD_RATE, apply_plan, plan


class Command(BaseCommand):
    help = 'Default is a read-only preview. Apply/restore need a saved preview manifest.'

    def add_arguments(self, parser):
        parser.add_argument('--manifest', help='Path to the saved preview, or - to read it from standard input.')
        actions = parser.add_mutually_exclusive_group()
        actions.add_argument('--apply', action='store_true')
        actions.add_argument('--restore', action='store_true')
        parser.add_argument('--loan-id', action='append')
        parser.add_argument('--limit', type=int, help='Preview only the first N eligible loans (for a sample).')
        parser.add_argument('--database', default='default')

    def handle(self, *args, **options):
        using = options['database']
        if not options['apply'] and not options['restore']:
            qs = Loan.objects.using(using).filter(
                interest_method=Loan.INTEREST_REMAINING_BALANCE, pricing_interest_percent=OLD_RATE,
                status__in=LIVE_STATUSES,
            ).select_related('customer')
            if options['loan_id']:
                qs = qs.filter(pk__in=options['loan_id'])
            qs = qs.order_by('id')
            if options['limit']:
                qs = qs[:options['limit']]
            result = {'loans': [plan(loan) for loan in qs]}
        else:
            if not options['manifest']:
                raise CommandError('A saved preview manifest is required.')
            text = sys.stdin.read() if options['manifest'] == '-' else Path(options['manifest']).read_text()
            original = json.loads(text)
            result = {'loans': []}
            for entry in original['loans']:
                eligible = entry['outcome'] == ('applied' if options['restore'] else 'ready')
                if not eligible:
                    continue
                record = dict(entry)
                try:
                    with transaction.atomic(using=using):
                        loan = Loan.objects.using(using).select_for_update().get(pk=entry['loan_id'])
                        record['after_fingerprint'] = apply_plan(loan, entry, restore=options['restore'])
                        record['outcome'] = 'restored' if options['restore'] else 'applied'
                except (ValueError, Loan.DoesNotExist) as exc:
                    record['outcome'] = 'skipped'
                    record['reason'] = str(exc)
                result['loans'].append(record)
        self.stdout.write(json.dumps(result, default=str))
