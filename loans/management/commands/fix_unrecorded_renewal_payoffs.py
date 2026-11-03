"""Preview, apply, or restore recording the old loan's payoff on renewals funded without it."""
import json
import sys
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from loans.models import Loan
from loans.renewal_payoff_fix import apply_plan, candidates, plan, restore


class Command(BaseCommand):
    help = 'Default is a read-only preview. Apply/restore need a saved preview manifest.'

    def add_arguments(self, parser):
        parser.add_argument('--manifest', help='Path to the saved preview/applied file, or - for standard input.')
        actions = parser.add_mutually_exclusive_group()
        actions.add_argument('--apply', action='store_true')
        actions.add_argument('--restore', action='store_true')
        parser.add_argument('--renewal-id', action='append')

    def handle(self, *args, **options):
        if not options['apply'] and not options['restore']:
            qs = candidates()
            if options['renewal_id']:
                qs = qs.filter(pk__in=options['renewal_id'])
            result = {'renewals': [plan(renewal) for renewal in qs]}
        else:
            if not options['manifest']:
                raise CommandError('A saved manifest is required.')
            text = sys.stdin.read() if options['manifest'] == '-' else Path(options['manifest']).read_text()
            result = {'renewals': []}
            for entry in json.loads(text)['renewals']:
                eligible = entry['outcome'] == ('applied' if options['restore'] else 'ready')
                if not eligible:
                    continue
                record = dict(entry)
                try:
                    with transaction.atomic():
                        renewal = Loan.objects.select_related('previous_loan').get(pk=entry['renewal_loan_id'])
                        if options['restore']:
                            restore(renewal, entry)
                            record['outcome'] = 'restored'
                        else:
                            record['applied'] = apply_plan(renewal, entry)
                            record['outcome'] = 'applied'
                except (ValueError, Loan.DoesNotExist) as exc:
                    record['outcome'] = 'skipped'
                    record['reason'] = str(exc)
                result['renewals'].append(record)
        self.stdout.write(json.dumps(result, default=str))
