"""Read-only report of every funded renewal and the payments on its previous loan."""
import json
from collections import Counter

from django.core.management.base import BaseCommand

from loans.renewal_audit import audit_all


class Command(BaseCommand):
    help = 'Lists funded renewals by category. Read-only; nothing is changed.'

    def add_arguments(self, parser):
        parser.add_argument('--database', default='default')
        parser.add_argument('--issues-only', action='store_true', help='Leave out SETTLED_OK and OK rows.')

    def handle(self, *args, **options):
        rows = audit_all(using=options['database'])
        counts = dict(Counter(row['category'] for row in rows))
        if options['issues_only']:
            rows = [row for row in rows if row['category'] not in ('SETTLED_OK', 'OK')]
        self.stdout.write(json.dumps({'renewals': rows, 'counts': counts}, default=str))
