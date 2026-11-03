"""Explicit IDs only. Preview is rolled back; apply requires a matching preview."""
import hashlib,json
from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from activity.models import ActivityHistory
from loans.models import Loan
from banking.models import BankAccount
from loans.restart_agreements import restart_stopped_agreement


def fingerprint(loan):
    data = dict(loan=Loan.objects.filter(pk=loan.pk).values().get(),
                accounts=list(BankAccount.objects.filter(pk__in=[loan.bank_account_id,loan.collections_account_id]).order_by('pk').values()),
                payments=list(loan.payments.order_by('pk').values()),
                collections=list(loan.collection_payments.order_by('pk').values()),
                events=list(loan.state_events.order_by('pk').values()),
                activities=list(ActivityHistory.objects.filter(loan=loan).order_by('pk').values()))
    return hashlib.sha256(json.dumps(data,cls=DjangoJSONEncoder,sort_keys=True).encode()).hexdigest()


class Command(BaseCommand):
    help = 'Preview or apply historical-failure repairs from an explicitly reviewed manifest.'

    def add_arguments(self, parser):
        parser.add_argument('--manifest',required=True)
        parser.add_argument('--apply',action='store_true')

    def handle(self,*args,**options):
        with open(options['manifest']) as f:manifest=json.load(f)
        ids=[r['loan_id'] for r in manifest['loans']]
        if len(ids)!=len(set(ids)):
            raise CommandError('Duplicate loan IDs.')
        result=[]
        with transaction.atomic():
            loans={str(l.pk):l for l in Loan.objects.select_for_update().filter(pk__in=ids).order_by('pk')}
            if len(loans)!=len(ids):raise CommandError('Unknown loan ID; no changes applied.')
            for item in manifest['loans']:
                loan=loans[item['loan_id']]
                before=fingerprint(loan)
                if item.get('skip_reason'):
                    result.append(dict(loan_id=str(loan.pk),customer=loan.customer.full_name,
                        outcome='Skipped—pending review',reason=item['skip_reason'],fingerprint=before,
                        status=loan.status,balance=str(loan.balance)))
                    continue
                if options['apply'] and item.get('fingerprint')!=before:
                    raise CommandError(f'{loan.pk}: changed since preview; no repairs committed.')
                try:
                    with transaction.atomic():
                        row=restart_stopped_agreement(loan)
                        row.update(outcome='Applied' if options['apply'] else 'Ready',fingerprint=before)
                        if not options['apply']:transaction.set_rollback(True)
                except ValueError as exc:
                    if options['apply']:
                        raise CommandError(f'{loan.pk}: {exc}; no repairs committed.') from exc
                    row=dict(loan_id=str(loan.pk),customer=loan.customer.full_name,outcome='Needs review',reason=str(exc),fingerprint=before,status=loan.status,balance=str(loan.balance))
                result.append(row)
            if options['apply']:
                from loans.tasks import check_defaulted_loans
                repaired_ids=[r['loan_id'] for r in result if r['outcome']=='Applied']
                if check_defaulted_loans(loan_ids=repaired_ids):
                    raise CommandError('Daily policy stopped a repaired loan; rolling back.')
            # Enforce exclusions after all repairs, including their related records.
            for item in manifest['loans']:
                if item.get('skip_reason'):
                    original=next(r['fingerprint'] for r in result if r['loan_id']==item['loan_id'])
                    if fingerprint(loans[item['loan_id']])!=original:
                        raise CommandError('Excluded loan changed; rolling back.')
            self.stdout.write(json.dumps(dict(applied=options['apply'],loans=result),cls=DjangoJSONEncoder))
            if not options['apply']:transaction.set_rollback(True)
