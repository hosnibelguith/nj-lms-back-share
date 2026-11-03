"""Independent lender IBV requirements for applications and renewals."""
from django.db import transaction
from django.utils import timezone

APPLICATION_STATUSES = ('ibv_pending', 'pending', 'pending_signature', 'pending_id', 'pending_funding')


def current_application(customer):
    return customer.loans.filter(status__in=APPLICATION_STATUSES).order_by('-created_at').first()


def is_renewal(loan):
    return bool(loan and (loan.previous_loan_id or loan.renewal_source_loan_id))


def policy_for(loan):
    from loans.services import LoanService
    if loan is None:
        return 'mandatory'
    lender = LoanService._lender_for_customer(loan.customer)
    return lender.renewal_ibv_policy if is_renewal(loan) else lender.applications_ibv_policy


def optional_renewal(loan):
    return is_renewal(loan) and policy_for(loan) == 'optional'


def ibv_satisfied(loan):
    return bool(loan and (policy_for(loan) != 'mandatory' or
                         (loan.customer.banking_verified and not loan.customer.ibv_refill_requested)))


def can_skip_ibv(loan):
    return bool(loan and policy_for(loan) == 'optional' and loan.status in APPLICATION_STATUSES
                and not loan.customer.banking_verified and not loan.ibv_skipped_at)


def require_ibv(loan):
    if not ibv_satisfied(loan):
        raise ValueError('IBV is mandatory for this application. Complete banking verification before proceeding.')


@transaction.atomic
def skip_ibv(loan, *, user=None):
    from loans.models import Loan
    from activity.services import log_staff_action
    loan = Loan.objects.select_for_update().select_related('customer__lender').get(pk=loan.pk)
    if policy_for(loan) != 'optional' or loan.status not in APPLICATION_STATUSES:
        raise ValueError('IBV can only be skipped when verification is optional.')
    if loan.customer.banking_verified or loan.ibv_skipped_at:
        return loan
    loan.ibv_skipped_at = timezone.now()
    if loan.status == 'ibv_pending':
        loan.status = 'pending_signature'
    loan.save(update_fields=['ibv_skipped_at', 'status', 'updated_at'])
    loan.customer.ibv_refill_requested = False
    loan.customer.onboarding_stage = 'contract'
    loan.customer.save(update_fields=['ibv_refill_requested', 'onboarding_stage', 'updated_at'])
    log_staff_action(customer=loan.customer, loan=loan, user=user,
                     type_value='system', title='Renewal IBV Skipped' if is_renewal(loan) else 'Application IBV Skipped',
                     description='IBV skipped under the optional verification policy. Bank verification remains incomplete.',
                     metadata={'action': 'skip_renewal_ibv' if is_renewal(loan) else 'skip_application_ibv', 'previous_loan_id': str(loan.previous_loan_id or loan.renewal_source_loan_id)})
    return loan
