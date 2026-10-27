"""Evidence-based historical status repair. No processor requests or model signals."""
from collections import Counter
from decimal import Decimal
from django.db import transaction
from django.utils import timezone
from loans.models import Loan
from accounts.models import Customer
from activity.models import ActivityHistory

FAILURES = ('failed', 'returned', 'rejected')


def fee_only(payment):
    return bool(payment and payment.amount == Decimal('35') and (payment.notes or '').startswith('Deferral fee'))


def loan_plan(loan):
    changes = {}
    if loan.status not in ('active', 'defaulted') or not loan.funded_at or loan.balance <= 0:
        return changes
    collections = list(loan.collection_payments.select_related('payment').all())
    failures = [c for c in collections if c.status in FAILURES and not fee_only(c.payment)]
    boundary = getattr(loan, 'collections_recovered_at', None)
    failures = [c for c in failures if not boundary or c.initiated_at > boundary]
    latest_failure = max((c.returned_at or c.initiated_at for c in failures), default=None)
    receipts = []
    for c in collections:
        if c.status != 'completed' or not c.settled_at or not c.payment or c.payment.status != 'completed' or fee_only(c.payment):
            continue
        if boundary and c.settled_at < boundary:
            continue
        if latest_failure and (c.initiated_at <= latest_failure or c.settled_at <= latest_failure):
            continue
        receipts.append((c.settled_at, str(c.payment.pk), c.payment, True))
    for p in loan.payments.filter(status='completed', type__in=('manual', 'etransfer')):
        if not p.processed_at or fee_only(p) or (boundary and p.processed_at < boundary):
            continue
        effective = p.original_date or p.scheduled_date
        if latest_failure and (p.processed_at <= latest_failure or effective < timezone.localtime(latest_failure).date()):
            continue
        receipts.append((p.processed_at, str(p.pk), p, p.type == 'etransfer'))
    receipts.sort(key=lambda x: (x[0], x[1]))
    if receipts and (failures or loan.status == 'defaulted'):
        moment, _, p, label = receipts[-1]
        changes.update(status='active', is_active=True, collections_recovered_at=moment, collections_recovery_payment_id=p.pk)
    elif failures and getattr(loan, 'collection_mode', 'eft') == 'eft':
        from loans.collection_policy import auto_stop_mode, auto_stop_missed_count, is_account_closed_reason
        stopped = any(is_account_closed_reason(c.failure_reason) for c in failures) or (auto_stop_mode() == 'after_missed' and len(failures) >= auto_stop_missed_count())
        changes.update(status='stopped' if stopped else 'defaulted', is_active=False)
    if changes.get('status', loan.status) == 'active':
        labels = [r for r in receipts if r[3]]
        if labels and hasattr(loan, 'active_status_payment_id'):
            changes['active_status_payment_id'] = labels[-1][2].pk
    return {key: value for key, value in changes.items() if getattr(loan, key, None) != value}


def customer_status(loans):
    from loans.renewal import IN_PROGRESS_APPLICATION_STATUSES, penultimate_is_processing
    if any(l.status in ('defaulted', 'stopped') for l in loans):
        return 'collections'
    collecting = [l for l in loans if l.status == 'active' and l.balance > 0]
    if any(l.previous_loan_id and l.status in IN_PROGRESS_APPLICATION_STATUSES for l in loans) or any(penultimate_is_processing(l) for l in collecting):
        return 'refinances'
    if not collecting and any(l.status == 'paid_off' and l.balance <= 0 for l in loans):
        return 'renewals'
    return 'active'


def reconcile(*, apply=False):
    result = {'mode': 'apply' if apply else 'dry_run', 'loans_checked': 0, 'loan_changes': [], 'customer_changes': [], 'transitions': Counter()}
    ids = list(Loan.objects.filter(funded_at__isnull=False).values_list('pk', flat=True))
    projected = {}
    for pk in ids:
        with transaction.atomic():
            query = Loan.objects.select_for_update() if apply else Loan.objects
            loan = query.get(pk=pk)
            result['loans_checked'] += 1
            changes = loan_plan(loan)
            if not changes:
                continue
            result['loan_changes'].append({'loan': str(pk), 'before': {k: str(getattr(loan,k,None)) for k in changes}, 'after': {k: str(v) for k,v in changes.items()}})
            result['transitions'][loan.status+'->'+changes.get('status',loan.status)] += 1
            projected[pk] = changes
            if apply:
                Loan.objects.filter(pk=pk).update(**changes, updated_at=timezone.now())
                if changes.get('status') == 'stopped':
                    loan.payments.filter(status='scheduled').update(status='unscheduled')
                ActivityHistory.objects.create(customer_id=loan.customer_id,loan_id=pk,type='system',created_by='system',title='Historical collection status reconciled',description='Status reconciled from recorded receipts and collection failures; no processor request or customer notification sent.',metadata={'action':'reconcile_collection_status_v1',**result['loan_changes'][-1]})
    for customer in Customer.objects.filter(loans__funded_at__isnull=False).distinct().iterator():
        with transaction.atomic():
            if apply: customer = Customer.objects.select_for_update().get(pk=customer.pk)
            loans = list(customer.loans.all())
            if not apply:
                for loan in loans:
                    for key,value in projected.get(loan.pk,{}).items(): setattr(loan,key,value)
            target = customer_status(loans)
            if target != customer.status:
                result['customer_changes'].append({'customer':str(customer.pk),'before':customer.status,'after':target})
                if apply:
                    Customer.objects.filter(pk=customer.pk).update(status=target,updated_at=timezone.now())
                    ActivityHistory.objects.create(customer_id=customer.pk,type='system',created_by='system',title='Historical customer status reconciled',description='Customer status synchronized with loan history.',metadata={'action':'reconcile_customer_status_v1',**result['customer_changes'][-1]})
    result['loan_change_count']=len(result['loan_changes'])
    result['customer_change_count']=len(result['customer_changes'])
    return result
