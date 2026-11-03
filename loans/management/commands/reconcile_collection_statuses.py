import json
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from config.tenant_context import use_tenant_database
from loans.status_reconciliation import reconcile
class Command(BaseCommand):
    help = "Audit collection/customer statuses; --apply reconciles recorded history without processor requests."
    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--database', default='default')
    def handle(self, *args, **options):
        if options['database'] not in settings.TENANT_DATABASE_ALIASES:
            raise CommandError('Unknown tenant database alias')
        with use_tenant_database(options['database']):
            self.stdout.write(json.dumps(reconcile(apply=options['apply']),default=str))
