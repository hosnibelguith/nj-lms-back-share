# loans/models.py
"""
Simplified Loan Models.
Just 2 models: Loan and Payment.
Loan lifecycle: ibv_pending → pending_signature → pending_id → pending → pending_funding → active → paid_off (or defaulted)
"""
from decimal import Decimal, ROUND_HALF_UP

from django.db import models
from django.utils import timezone
from accounts.models import Customer, Lender
from banking.models import BankAccount
import uuid


class LoanFormula(models.Model):
    """
    Configurable pricing formula for loans.
    Example:
    principal 500
    + 70% brokerage = 850 subtotal
    + 29% on subtotal = 1096.50 total repayable
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lender = models.ForeignKey(
        Lender,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='loan_formulas',
    )

    name = models.CharField(max_length=255)
    loan_type = models.CharField(max_length=20, choices=[
        ('nojuice', 'MohawkLoans'),
        ('payday', 'Payday'),
    ], default='nojuice')

    principal_amount = models.DecimalField(max_digits=10, decimal_places=2)

    brokerage_percent = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('70.00'))
    repayment_percent = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('29.00'))

    default_number_of_payments = models.PositiveIntegerField(default=4)
    default_frequency_days = models.PositiveIntegerField(default=14)

    is_active = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False)

    notes = models.TextField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'loans_loan_formula'
        ordering = ['principal_amount', 'name']

    def __str__(self):
        return f"{self.name} - ${self.principal_amount}"

    def money(self, value):
        return value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    @property
    def brokerage_fee(self):
        return self.money(
            self.principal_amount * self.brokerage_percent / Decimal('100')
        )

    @property
    def subtotal(self):
        return self.money(self.principal_amount + self.brokerage_fee)

    @property
    def annual_interest_rate(self):
        return self.repayment_percent

    @property
    def total_repayable(self):
        """
        Display estimate only.
        Real repayable amount is calculated from the generated schedule.
        """
        return self.subtotal


class FundingMethodRecommendation(models.Model):
    WEEKDAY_CHOICES = [
        (0, 'Monday'),
        (1, 'Tuesday'),
        (2, 'Wednesday'),
        (3, 'Thursday'),
        (4, 'Friday'),
        (5, 'Saturday'),
        (6, 'Sunday'),
    ]

    METHOD_CHOICES = [
        ('etransfer', 'Interac e-Transfer'),
        ('eft', 'EFT / Direct Deposit'),
        ('card_issuance', 'Card Issuance'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    weekday = models.PositiveSmallIntegerField(choices=WEEKDAY_CHOICES, unique=True)
    method = models.CharField(max_length=20, choices=METHOD_CHOICES)
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'loans_funding_method_recommendation'
        ordering = ['weekday']

    def __str__(self):
        return f"{self.get_weekday_display()} - {self.get_method_display()}"

    @classmethod
    def for_date(cls, target_date=None):
        target_date = target_date or timezone.localdate()
        rec = cls.objects.filter(
            weekday=target_date.weekday(),
            is_active=True,
        ).first()
        return rec.method if rec else None


class Loan(models.Model):
    """
    Main loan entity - handles entire loan lifecycle.
    """
    # Loan Types
    TYPE_CHOICES = [
        ('nojuice', 'MohawkLoans'),
        ('payday', 'Payday'),
    ]

    # Loan Status - business workflow only
    STATUS_CHOICES = [
        ('ibv_pending', 'IBV Pending'),
        ('pending', 'Pending Human Decision'),
        ('pending_signature', 'Pending Signature'),
        ('pending_id', 'Pending ID'),
        ('human_declined', 'Human Declined'),
        ('expired', 'Expired'),
        ('pending_funding', 'Pending Funding'),
        ('active', 'Active'),
        ('paid_off', 'Paid Off'),
        ('refinanced', 'Refinanced - Settlement Pending'),
        ('defaulted', 'In Collections'),
        ('stopped', 'Stopped'),
    ]

    AI_DECISION_CHOICES = [
        ('approved', 'Approved'),
        ('declined', 'Declined'),
        ('review_required', 'Review Required'),
    ]

    # Funding Methods
    FUNDING_METHOD_CHOICES = [
        ('etransfer', 'Interac e-Transfer'),
        ('eft', 'EFT / Direct Deposit'),
        ('card_issuance', 'Card Issuance'),
        ('arrive_card', 'Arrive Card'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='loans')
    formula = models.ForeignKey(
        LoanFormula,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='loans',
        help_text='Pricing formula used to calculate this loan'
    )

    # Loan Details
    type = models.CharField(max_length=20, choices=TYPE_CHOICES, default='nojuice')
    principal = models.DecimalField(max_digits=10, decimal_places=2, help_text="Amount borrowed")
    fee = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text="Total fee charged")
    total_amount = models.DecimalField(max_digits=10, decimal_places=2, help_text="Principal + Fee")
    balance = models.DecimalField(max_digits=10, decimal_places=2, help_text="Remaining balance")
    collections_recovered_at = models.DateTimeField(null=True, blank=True)
    collections_arrangement_started_at = models.DateTimeField(null=True, blank=True)
    pricing_brokerage_percent = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Brokerage percentage snapshotted when this loan was priced.",
    )
    pricing_interest_percent = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Interest percentage snapshotted when this loan was priced.",
    )
    pricing_number_of_payments = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Payment count snapshotted when this loan was priced.",
    )
    pricing_frequency_days = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Payment frequency snapshotted when this loan was priced.",
    )
    INTEREST_INITIAL_BALANCE = 'initial_balance'
    INTEREST_REMAINING_BALANCE = 'remaining_balance'
    # Applications are priced on the remaining balance; flat interest stays for loans already created with it
    # (LoanService.create_initial_application). Anything else, including loans
    # priced before that rule, keeps the legacy method and its signed amounts.
    interest_method = models.CharField(
        max_length=20,
        choices=[
            (INTEREST_INITIAL_BALANCE, 'Flat daily interest on the initial balance'),
            (INTEREST_REMAINING_BALANCE, 'Daily interest on the remaining balance (legacy)'),
        ],
        default=INTEREST_REMAINING_BALANCE,
    )

    # Status
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    collection_mode = models.CharField(max_length=10, choices=[('eft', 'EFT'), ('interac', 'Interac')], default='eft')
    collections_recovered_at = models.DateTimeField(null=True, blank=True)
    collections_arrangement_started_at = models.DateTimeField(null=True, blank=True)
    collections_recovery_payment = models.ForeignKey(
        'Payment', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )

    active_status_payment = models.ForeignKey(
        'Payment', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
        help_text='Latest qualifying repayment used for the active label; does not change EFT scheduling.',
    )

    @staticmethod
    def active_status_filter(mode):
        # Repayment evidence does not activate an Interac collection arrangement.
        interac = models.Q(collection_mode='interac')
        return models.Q(status='active') & (interac if mode == 'interac' else ~interac)

    def get_status_display(self):
        if self.status == 'active':
            interac = self.collection_mode == 'interac'
            return 'InteracActive' if interac else 'EftActive'
        return dict(self.STATUS_CHOICES).get(self.status, self.status)

    ai_decision = models.CharField(
        max_length=20,
        choices=AI_DECISION_CHOICES,
        blank=True,
        null=True,
        db_index=True,
    )
    is_active = models.BooleanField(default=True)
    # Banking (for funding and collections)
    bank_account = models.ForeignKey(
        BankAccount,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='loans',
        help_text="Account used for funding and PAD collections"
    )
    collections_account = models.ForeignKey(
        BankAccount,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='collection_loans',
        help_text="Current account used for EFT collections"
    )

    # Funding Details
    funding_method = models.CharField(max_length=20, choices=FUNDING_METHOD_CHOICES, blank=True, null=True)
    funding_reference = models.CharField(max_length=100, blank=True, null=True)
    funding_destination = models.JSONField(default=dict, blank=True)
    funding_destination_locked_at = models.DateTimeField(null=True, blank=True)
    collections_account_locked_at = models.DateTimeField(null=True, blank=True)
    funded_at = models.DateTimeField(null=True, blank=True)

    # Contract Details
    contract_id = models.CharField(max_length=100, blank=True, null=True, help_text="DocuSign envelope ID")
    contract_sent_at = models.DateTimeField(null=True, blank=True)
    renewal_source_loan = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='renewal_applications')
    ibv_skipped_at = models.DateTimeField(null=True, blank=True)
    contract_signed_at = models.DateTimeField(null=True, blank=True)

    # Approval/Decline
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(
        'accounts.User', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='approved_loans'
    )
    declined_at = models.DateTimeField(null=True, blank=True)
    decline_reason = models.TextField(blank=True, null=True)

    # Notes
    notes = models.TextField(blank=True, null=True, help_text="Internal notes")
    previous_loan = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='renewal_loans',
        help_text='Active loan being paid off by this early renewal',
    )
    renewal_payoff_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text='Old-loan balance applied at funding (new principal minus this is sent)',
    )
    schedule_frequency = models.CharField(
        max_length=20,
        blank=True,
        default='',
        help_text='Staff-selected cadence: weekly, bi-weekly, monthly, twice-monthly',
    )
    twice_monthly_day_1 = models.PositiveSmallIntegerField(null=True, blank=True)
    twice_monthly_day_2 = models.PositiveSmallIntegerField(null=True, blank=True)

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'loans_loan'
        ordering = ['-created_at']

    def __str__(self):
        return f"Loan #{str(self.id)[:8]} - {self.customer} - ${self.principal}"

    @property
    def contract_signed(self):
        return bool(
            self.contract_signed_at
            or getattr(self.customer, 'contract_completed', False)
        )

    @property
    def has_government_id(self):
        flag = getattr(self, 'has_government_id_flag', None)
        if flag is not None:
            return bool(flag)
        from accounts.models import CustomerDocument
        return CustomerDocument.objects.filter(
            customer_id=self.customer_id,
            document_type=CustomerDocument.TYPE_GOVERNMENT_ID,
        ).exists()

    @property
    def government_id_required(self):
        from .services import LoanService
        return LoanService._lender_for_customer(self.customer).require_government_id

    def status_after_approval(self):
        """Approved loans still missing ID stay off the funding queue."""
        if self.government_id_required and self.contract_signed and not self.has_government_id:
            return 'pending_id'
        return 'pending_funding'

    def save(self, *args, **kwargs):
        # Auto-calculate total_amount if not set
        if not self.total_amount:
            self.total_amount = self.principal + self.fee
        # Initialize balance on create only. A true $0 balance (paid off)
        # is falsy and must not be reset to total_amount.
        if self._state.adding and not self.balance and self.status != 'paid_off':
            self.balance = self.total_amount
        super().save(*args, **kwargs)

    # ----- Actions -----

    def log_state_event(self, event_type, previous_status=None, new_status=None, user=None, notes=''):
        LoanStateEvent.objects.create(
            loan=self,
            event_type=event_type,
            previous_status=previous_status,
            new_status=new_status,
            created_by=user,
            notes=notes or '',
        )

    def approve(self, user=None, source='human'):
        """Approve the loan by staff."""
        previous_status = self.status

        if source != 'human':
            self.set_ai_decision('approved', user=user)
            return

        self.status = self.status_after_approval()
        self.is_active = True
        self.approved_at = timezone.now()
        self.approved_by = user
        # Richer Activity History is written by LoanService; skip generic signal row.
        self._suppress_status_activity = True
        self.save()

        self.log_state_event(
            event_type='human_approved',
            previous_status=previous_status,
            new_status=self.status,
            user=user,
        )

    def decline(self, reason, user=None, source='human'):
        """Decline the loan by staff, or record an AI decline decision."""
        previous_status = self.status

        if source != 'human':
            self.set_ai_decision('declined', user=user, notes=reason)
            return

        self.status = 'human_declined'
        self.is_active = False
        self.declined_at = timezone.now()
        self.decline_reason = reason
        # Richer Activity History is written by LoanService; skip generic signal row.
        self._suppress_status_activity = True
        self.save()

        self.log_state_event(
            event_type=self.status,
            previous_status=previous_status,
            new_status=self.status,
            user=user,
            notes=reason,
        )

    def set_ai_decision(self, decision, user=None, notes=''):
        """Record AI decision without changing loan workflow status."""
        self.ai_decision = decision
        self.save(update_fields=['ai_decision', 'updated_at'])

        self.log_state_event(
            event_type='ai_decision',
            previous_status=None,
            new_status=decision,
            user=user,
            notes=notes,
        )

    def mark_contract_sent(self, contract_id=None):
        """Move loan to pending customer signature."""
        previous_status = self.status

        self.status = 'pending_signature'
        self.is_active = True
        if contract_id:
            self.contract_id = contract_id
        self.contract_sent_at = timezone.now()
        self.save()

        self.log_state_event(
            event_type='pending_signature',
            previous_status=previous_status,
            new_status=self.status,
            notes='Contract/signature request prepared.',
        )

    def mark_contract_signed(self):
        """Mark customer agreement as signed."""
        previous_status = self.status

        self.contract_signed_at = timezone.now()
        already_approved = bool(self.approved_at) or previous_status == 'pending_funding'
        if not self.government_id_required or self.has_government_id:
            self.status = 'pending_funding' if already_approved else 'pending'
        else:
            self.status = 'pending_id'

        self.is_active = True
        self.save()

        self.log_state_event(
            event_type='contract_signed',
            previous_status=previous_status,
            new_status=self.status,
            notes='Customer signed agreement.',
        )

    def fund(self, method, reference, user=None):
        """Mark loan as funded/active."""
        previous_status = self.status

        if self.status != 'pending_funding':
            raise ValueError(f"Cannot fund loan in status: {self.status}")

        self.status = 'active'
        self.is_active = True
        self.funding_method = method
        self.funding_reference = reference
        self.funded_at = timezone.now()
        self._suppress_status_activity = True
        self.save()

        self.log_state_event(
            event_type='funded',
            previous_status=previous_status,
            new_status='active',
            user=user,
            notes=reference,
        )
        self.schedule_held_installments()

    def mark_funding_completed(self, method='', reference='', user=None):
        """Mark processor-confirmed funding as complete."""
        previous_status = self.status
        self.status = 'active'
        self.is_active = True
        if method:
            self.funding_method = method
        if reference:
            self.funding_reference = reference
        self.funded_at = timezone.now()
        # Funding services write a richer Activity History row.
        self._suppress_status_activity = True
        self.save(update_fields=[
            'status',
            'is_active',
            'funding_method',
            'funding_reference',
            'funded_at',
            'updated_at',
        ])

        self.log_state_event(
            event_type='funded',
            previous_status=previous_status,
            new_status='active',
            user=user,
            notes=reference,
        )
        self.schedule_held_installments()

    def schedule_held_installments(self):
        """Release approval-stage rows so collections start only after funding."""
        self.payments.filter(status='unscheduled').update(status='scheduled')

    def apply_payment(self, amount, user=None):
        """Apply a payment to the loan balance."""
        previous_status = self.status
        self.balance = max(0, self.balance - amount)

        paid_off_now = False
        if self.balance == 0 and self.status != 'paid_off':
            self.status = 'paid_off'
            self.is_active = False
            paid_off_now = True
            self._activity_actor = user

        self.save()

        if paid_off_now:
            self.log_state_event(
                event_type='paid_off',
                previous_status=previous_status,
                new_status=self.status,
                user=user,
            )

    def mark_defaulted(self, user=None, notes=''):
        """Mark loan as in collections. Scheduled payments still go to Zum."""
        previous_status = self.status
        self.status = 'defaulted'
        self.is_active = False
        self._activity_actor = user
        self.save()

        self.log_state_event(
            event_type='defaulted',
            previous_status=previous_status,
            new_status=self.status,
            user=user,
            notes=notes,
        )

    def unschedule_remaining_payments(self):
        """Keep dates/amounts but do not send remaining scheduled rows to Zum."""
        self.payments.filter(status='scheduled').update(status='unscheduled')

    def mark_stopped(self, user=None, notes=''):
        """Stop Zum collections until staff reactivate with a new agreement."""
        previous_status = self.status
        self.status = 'stopped'
        self.is_active = False
        self._activity_actor = user
        self._status_reason = notes or ''
        self.save()
        self.unschedule_remaining_payments()

        if previous_status != 'stopped':
            self.log_state_event(
                event_type='stopped',
                previous_status=previous_status,
                new_status=self.status,
                user=user,
                notes=notes,
            )

    def reactivate(self, user=None, notes=''):
        """Reactivate a stopped loan so a new payment agreement can be scheduled."""
        previous_status = self.status
        if previous_status == 'stopped':
            self.active_status_payment = None
            self.collections_recovered_at = timezone.now()
            self.collections_arrangement_started_at = self.collections_recovered_at
            self.collections_recovery_payment = None
        self.status = 'active'
        self.is_active = True
        self._activity_actor = user
        self.save()

        self.log_state_event(
            event_type='reactivated',
            previous_status=previous_status,
            new_status=self.status,
            user=user,
            notes=notes,
        )


class ReceiptAllocationSnapshot(models.Model):
    """Keep the allocation policy used when a receipt is first completed."""

    payment_application_order = models.CharField(
        max_length=30, blank=True, default='', editable=False,
        choices=[('fees_interest_first', 'Fees and interest first'),
                 ('principal_first', 'Principal first')],
    )

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        from django.db import router

        alias = kwargs.get('using') or router.db_for_write(type(self), instance=self)
        stored_order = ''
        if not self._state.adding:
            stored_order = type(self).objects.using(alias).filter(pk=self.pk).values_list(
                'payment_application_order', flat=True,
            ).first() or ''
        if stored_order:
            self.payment_application_order = stored_order
        elif self.status == 'completed' or getattr(self, 'settled_at', None):
            lender_id = self.loan.customer.lender_id
            lender_filter = {'pk': lender_id} if lender_id else {'slug': 'mohawkloans'}
            order = Lender.objects.using(alias).filter(**lender_filter).values_list(
                'payment_application_order', flat=True,
            ).first()
            self.payment_application_order = order or 'fees_interest_first'
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = set(kwargs['update_fields']) | {'payment_application_order'}
        super().save(*args, **kwargs)


class Payment(ReceiptAllocationSnapshot):
    """
    Single payment record - both scheduled (PAD) and actual payments.
    """
    # Payment Types
    TYPE_CHOICES = [
        ('scheduled', 'Scheduled PAD'),       # Pre-authorized debit
        ('manual', 'Manual Payment'),          # Agent-recorded payment
        ('etransfer', 'e-Transfer Received'),  # Customer sent e-transfer
        ('rebate', 'Rebate'),                  # Staff credit / NSF discount
    ]

    # Payment Status
    STATUS_CHOICES = [
        ('scheduled', 'Scheduled'),    # Future payment
        ('pending', 'Processing'),     # Collection in flight (UI: Processing)
        ('completed', 'Completed'),    # Successfully collected
        ('failed', 'Failed'),          # Failed to collect
        ('nsf', 'NSF'),                # Non-sufficient funds
        ('cancelled', 'Cancelled'),    # Cancelled by agent
        ('unscheduled', 'Unscheduled'),  # Stopped loan — do not send to Zum
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    loan = models.ForeignKey(Loan, on_delete=models.CASCADE, related_name='payments')

    # Payment Details
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    type = models.CharField(max_length=20, choices=TYPE_CHOICES, default='scheduled')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='scheduled')
    scheduled_date = models.DateField(help_text="Date payment is scheduled for")
    original_date = models.DateField(
        null=True,
        blank=True,
        help_text="Unadjusted scheduled date before weekend/holiday shift",
    )

    # Processing
    processed_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.TextField(blank=True, null=True)
    reference = models.CharField(max_length=100, blank=True, null=True)

    # Notes
    notes = models.TextField(blank=True, null=True)

    # Audit
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        'accounts.User', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='created_payments'
    )

    class Meta:
        db_table = 'loans_payment'
        # Oldest-first on the same date so the table matches Balance After math.
        ordering = ['scheduled_date', 'created_at', 'id']

    def __str__(self):
        return f"Payment ${self.amount} for Loan #{str(self.loan_id)[:8]} on {self.scheduled_date}"

    def complete(self, user=None):
        """Mark payment as completed and apply to loan."""
        self.status = 'completed'
        self.processed_at = timezone.now()
        self.save()
        # Apply payment to loan balance
        from .services import LoanService
        if not LoanService.is_deferral_fee_payment(self):
            self.loan.apply_payment(self.amount, user=user)

    def fail(self, reason=''):
        """Mark payment as failed."""
        self.status = 'failed'
        self.failure_reason = reason
        self.processed_at = timezone.now()
        self.save()

    def mark_nsf(self):
        """Mark payment as NSF."""
        self.status = 'nsf'
        self.failure_reason = 'Non-sufficient funds'
        self.processed_at = timezone.now()
        self.save()

    def cancel(self):
        """Cancel the payment."""
        self.status = 'cancelled'
        self.save()

class FundedPayment(models.Model):
    """
    Outbound funding transaction sent to the customer for a loan.
    Separate from Payment, which tracks customer repayments/collections.
    """

    METHOD_CHOICES = [
        ('etransfer', 'Interac e-Transfer'),
        ('eft', 'EFT / Direct Deposit'),
        ('card_issuance', 'Card Issuance'),
        ('arrive_card', 'Arrive Card'),
    ]

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('processing', 'Processing'),
        ('completed', 'Completed'),
        ('failed', 'Failed'),
        ('returned', 'Returned'),
        ('cancelled', 'Cancelled'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    loan = models.ForeignKey(
        Loan,
        on_delete=models.CASCADE,
        related_name='funded_payments'
    )

    amount = models.DecimalField(max_digits=10, decimal_places=2)
    method = models.CharField(max_length=20, choices=METHOD_CHOICES)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')

    reference = models.CharField(max_length=100, blank=True, null=True)
    destination_snapshot = models.JSONField(default=dict, blank=True)
    collections_account_snapshot = models.JSONField(default=dict, blank=True)
    processor = models.CharField(max_length=40, default='zumrails', db_index=True)
    processor_transaction_id = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    zum_status = models.CharField(max_length=100, blank=True, null=True)
    event_history = models.JSONField(default=list, blank=True)
    initiated_at = models.DateTimeField(default=timezone.now)
    initiated_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='initiated_funded_payments'
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.TextField(blank=True, null=True)
    notes = models.TextField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'loans_funded_payment'
        ordering = ['-initiated_at', '-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['loan'],
                condition=models.Q(status__in=['processing', 'completed']),
                name='unique_active_funding_per_loan',
            ),
            models.UniqueConstraint(
                fields=['processor', 'processor_transaction_id'],
                condition=models.Q(processor_transaction_id__isnull=False),
                name='unique_funding_processor_tx',
            ),
        ]

    def __str__(self):
        return f"Funded payment ${self.amount} for Loan #{str(self.loan_id)[:8]}"

    def mark_completed(self):
        self.status = 'completed'
        if not self.completed_at:
            self.completed_at = timezone.now()
        self.save(update_fields=['status', 'zum_status', 'completed_at', 'updated_at'])

    def mark_failed(self, reason=''):
        self.status = 'failed'
        self.failure_reason = reason
        self.save(update_fields=['status', 'zum_status', 'failure_reason', 'updated_at'])

    def mark_returned(self, reason=''):
        self.status = 'returned'
        self.failure_reason = reason
        self.save(update_fields=['status', 'zum_status', 'failure_reason', 'updated_at'])


class CollectionPayment(ReceiptAllocationSnapshot):
    """
    Processor repayment attempt. Kept separate from scheduled Payment rows so
    Zūm settlement and retry history remain immutable.
    """

    STATUS_CHOICES = [
        ('processing', 'Processing'),
        ('completed', 'Completed'),
        ('failed', 'Failed'),
        ('returned', 'Returned'),
        ('rejected', 'Rejected'),
        ('cancelled', 'Cancelled'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    loan = models.ForeignKey(
        Loan,
        on_delete=models.CASCADE,
        related_name='collection_payments'
    )
    payment = models.ForeignKey(
        Payment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='collection_attempts',
        help_text='Optional scheduled payment this collection attempt is for'
    )
    processor = models.CharField(max_length=40, default='zumrails', db_index=True)
    processor_transaction_id = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='processing', db_index=True)
    zum_status = models.CharField(max_length=100, blank=True, null=True)
    account_snapshot = models.JSONField(default=dict, blank=True)
    initiated_at = models.DateTimeField(default=timezone.now, db_index=True)
    initiated_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='initiated_collection_payments'
    )
    settlement_due_at = models.DateTimeField(null=True, blank=True, db_index=True)
    settled_at = models.DateTimeField(null=True, blank=True)
    returned_at = models.DateTimeField(null=True, blank=True, db_index=True)
    failure_reason = models.TextField(blank=True, null=True)
    event_history = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'loans_collection_payment'
        ordering = ['-initiated_at', '-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['payment'],
                condition=models.Q(
                    payment__isnull=False,
                    status__in=['processing', 'completed'],
                ),
                name='unique_active_collection_per_payment',
            ),
            models.UniqueConstraint(
                fields=['processor', 'processor_transaction_id'],
                condition=models.Q(processor_transaction_id__isnull=False),
                name='unique_collection_processor_tx',
            ),
        ]

    def __str__(self):
        return f"Collection ${self.amount} for Loan #{str(self.loan_id)[:8]}"


class LoanCharge(models.Model):
    """A dated, non-interest-bearing charge, independent of collection scheduling."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    loan = models.ForeignKey(Loan, on_delete=models.CASCADE, related_name='charges')
    source_key = models.CharField(max_length=120)
    kind = models.CharField(max_length=30, default='nsf')
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    effective_date = models.DateField()
    description = models.TextField(blank=True)
    collection = models.ForeignKey(CollectionPayment, null=True, blank=True, on_delete=models.PROTECT)
    payment = models.ForeignKey(Payment, null=True, blank=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['loan', 'source_key'], name='unique_loan_charge_source'),
            models.CheckConstraint(condition=models.Q(amount__gte=0), name='loan_charge_nonnegative'),
        ]


class LoanAccountEntry(models.Model):
    """Persisted accounting allocations, with revisions retained after explicit corrections."""
    loan = models.ForeignKey(Loan, on_delete=models.CASCADE, related_name='account_entries')
    event_key = models.CharField(max_length=120)
    effective_date = models.DateField()
    kind = models.CharField(max_length=20)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    allocations = models.JSONField(default=dict)
    balance_after = models.DecimalField(max_digits=12, decimal_places=2)
    application_order = models.CharField(max_length=30, blank=True)
    processor = models.CharField(max_length=40, blank=True)
    reverses = models.CharField(max_length=120, blank=True)
    voided = models.BooleanField(default=False)
    revisions = models.JSONField(default=list)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['loan', 'event_key'], name='unique_loan_account_event')]
        ordering = ['effective_date', 'id']


class CollectionsAccountChangeAudit(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    loan = models.ForeignKey(
        Loan,
        on_delete=models.CASCADE,
        related_name='collections_account_changes'
    )
    previous_account = models.JSONField(default=dict, blank=True)
    new_account = models.JSONField(default=dict, blank=True)
    changed_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='collections_account_changes'
    )
    changed_at = models.DateTimeField(default=timezone.now)
    failed_payment = models.ForeignKey(
        CollectionPayment,
        on_delete=models.PROTECT,
        related_name='account_change_audits'
    )
    failure_reason = models.TextField(blank=True, null=True)

    class Meta:
        db_table = 'loans_collections_account_change_audit'
        ordering = ['-changed_at']

    def __str__(self):
        return f"Collections account change for Loan #{str(self.loan_id)[:8]}"


class WebhookEvent(models.Model):
    processor = models.CharField(max_length=40, default='zumrails', db_index=True)
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    processor_transaction_id = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    webhook_type = models.CharField(max_length=100, db_index=True)
    event_name = models.CharField(max_length=150, blank=True, null=True, db_index=True)
    payload = models.JSONField(default=dict, blank=True)
    payload_hash = models.CharField(max_length=64, unique=True)
    received_at = models.DateTimeField(default=timezone.now, db_index=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'loans_webhook_event'
        ordering = ['-received_at']

    def __str__(self):
        return f"{self.webhook_type} {self.event_name or ''} {self.processor_transaction_id or ''}".strip()



class LoanStateEvent(models.Model):
    """
    Immutable history of important loan state changes for analytics and audit.
    """

    EVENT_CHOICES = [
        ('pending_signature', 'Pending Signature'),
        ('contract_signed', 'Contract Signed'),
        ('id_requirement_disabled', 'ID Requirement Disabled'),

        ('ai_decision', 'AI Decision'),
        ('amount_updated', 'Amount Updated'),
        ('human_approved', 'Human Approved'),
        ('human_declined', 'Human Declined'),
        ('expired', 'Expired'),

        ('funded', 'Funded'),
        ('paid_off', 'Paid Off'),
        ('defaulted', 'Defaulted'),
        ('stopped', 'Stopped'),
        ('reactivated', 'Reactivated'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    loan = models.ForeignKey(
        Loan,
        on_delete=models.CASCADE,
        related_name='state_events'
    )
    event_type = models.CharField(max_length=30, choices=EVENT_CHOICES)
    previous_status = models.CharField(max_length=20, blank=True, null=True)
    new_status = models.CharField(max_length=20, blank=True, null=True)
    notes = models.TextField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='loan_state_events'
    )

    class Meta:
        db_table = 'loans_loan_state_event'
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.loan_id} - {self.event_type} - {self.created_at}"


class BankHoliday(models.Model):
    """Year-based Canadian bank holiday used for payment-date adjustment."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    date = models.DateField(unique=True)
    name = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_bank_holidays',
    )

    class Meta:
        db_table = 'loans_bank_holiday'
        ordering = ['date']

    def __str__(self):
        return f"{self.date} {self.name}"

    @property
    def year(self):
        return self.date.year
