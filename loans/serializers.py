"""
Simplified Loan Serializers.
"""
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from rest_framework import serializers
from .models import (
    CollectionPayment,
    CollectionsAccountChangeAudit,
    FundedPayment,
    Loan,
    LoanFormula,
    LoanStateEvent,
    Payment,
    WebhookEvent,
    FundingMethodRecommendation,
    BankHoliday,
)
from accounts.serializers import CustomerSerializer
from banking.serializers import BankAccountSerializer


def _payment_balance_after(obj, context):
    """
    Remaining loan total after this schedule row in display order.

    Failed/NSF collection rows are history only and do not reduce the balance.
    Completed payments (including Interac/manual) and remaining open rows
    reduce the displayed running balance in order.
    """
    from .services import LoanService

    loan = obj.loan
    cache = context.setdefault('_balance_after_by_loan', {})
    loan_key = str(loan.id)
    if loan_key not in cache:
        money = LoanService.money
        payments = list(
            loan.payments.exclude(status='cancelled')
            .order_by('scheduled_date', 'created_at', 'id')
            .only('id', 'amount', 'status', 'notes', 'scheduled_date', 'created_at')
        )
        completed_sum = sum(
            (
                money(payment.amount or Decimal('0.00'))
                for payment in payments
                if payment.status == 'completed' and not LoanService.is_deferral_fee_payment(payment)
            ),
            Decimal('0.00'),
        )
        running_balance = money(
            (loan.balance if loan.balance is not None else loan.total_amount or Decimal('0.00')) + completed_sum
        )
        charges_by_payment = {}
        payment_ids = {str(payment.id) for payment in payments}
        for charge in LoanService.recorded_collection_failure_charges(loan):
            payment_id = charge['payment_id']
            if payment_id not in payment_ids:
                continue
            amount = charge['nsf_fee'] + charge['extension_interest']
            charges_by_payment[payment_id] = charges_by_payment.get(payment_id, Decimal('0.00')) + amount
            running_balance -= amount
        mapping = {}
        before_mapping = {}
        for payment in payments:
            running_balance += charges_by_payment.get(str(payment.id), Decimal('0.00'))
            before_mapping[payment.id] = max(money(running_balance), Decimal('0.00'))
            amount = money(payment.amount or Decimal('0.00'))
            # Failed/NSF rows are history only. Completed (including Interac)
            # and remaining open rows reduce the displayed running balance.
            if payment.status not in ('failed', 'nsf') and not LoanService.is_deferral_fee_payment(payment):
                running_balance = money(running_balance - amount)
            mapping[payment.id] = max(running_balance, Decimal('0.00'))
        cache[loan_key] = mapping
        context.setdefault('_balance_before_by_loan', {})[loan_key] = before_mapping

    mapped = cache[loan_key].get(obj.id)
    if mapped is not None:
        return mapped
    return max(LoanService.money(loan.balance or Decimal('0.00')), Decimal('0.00'))


def _loan_holiday_warnings(obj):
    from .business_calendar import missing_holiday_warning, years_missing_holidays

    dates = [
        payment.original_date or payment.scheduled_date
        for payment in obj.payments.all()
    ]
    message = missing_holiday_warning(years_missing_holidays(dates))
    return [message] if message else []


def _loan_collected_amount(obj):
    from .services import LoanService

    return sum(
        (
            LoanService.money(payment.amount or Decimal('0.00'))
            for payment in obj.payments.all()
            if payment.status == 'completed'
        ),
        Decimal('0.00'),
    )


def _loan_disbursement_amount(obj):
    from .services import LoanService

    try:
        return LoanService.disbursement_amount(obj)
    except ValueError:
        return obj.principal


def _loan_early_renewal(obj):
    from loans.renewal import early_renewal_offer, eligible_early_renewal_loan

    eligible = eligible_early_renewal_loan(obj.customer)
    if eligible is None or eligible.id != obj.id:
        return None
    offer = early_renewal_offer(obj)
    if not offer.get('new_amount_covers_balance'):
        return None
    return offer


class LoanFormulaSerializer(serializers.ModelSerializer):
    brokerage_fee = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    subtotal = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    annual_interest_rate = serializers.DecimalField(max_digits=6, decimal_places=2, read_only=True)
    total_repayable = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)

    class Meta:
        model = LoanFormula
        fields = [
            'id',
            'lender',
            'name',
            'loan_type',
            'principal_amount',
            'brokerage_percent',
            'brokerage_fee',
            'subtotal',
            'repayment_percent',
            'annual_interest_rate',
            'default_number_of_payments',
            'default_frequency_days',
            'total_repayable',
            'is_active',
            'is_default',
            'notes',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'brokerage_fee',
            'subtotal',
            'annual_interest_rate',
            'total_repayable',
            'created_at',
            'updated_at',
        ]


class FundingMethodRecommendationSerializer(serializers.ModelSerializer):
    weekday_display = serializers.CharField(source='get_weekday_display', read_only=True)
    method_display = serializers.CharField(source='get_method_display', read_only=True)

    class Meta:
        model = FundingMethodRecommendation
        fields = [
            'id',
            'weekday',
            'weekday_display',
            'method',
            'method_display',
            'is_active',
            'notes',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class PaymentSerializer(serializers.ModelSerializer):
    """Payment serializer."""
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    type_display = serializers.CharField(source='get_type_display', read_only=True)
    balance_before = serializers.SerializerMethodField()
    balance_after = serializers.SerializerMethodField()
    instruction_send_at = serializers.SerializerMethodField()

    class Meta:
        model = Payment
        fields = [
            'id', 'loan', 'amount', 'type', 'type_display',
            'status', 'status_display', 'scheduled_date', 'original_date',
            'instruction_send_at',
            'processed_at', 'failure_reason', 'reference', 'notes',
            'balance_before', 'balance_after', 'created_at', 'created_by'
        ]
        read_only_fields = ['id', 'created_at', 'processed_at', 'instruction_send_at']

    def get_instruction_send_at(self, obj):
        from .business_calendar import instruction_send_at as send_at

        if not obj.scheduled_date:
            return None
        return send_at(obj.scheduled_date).isoformat()

    def get_balance_before(self, obj):
        _payment_balance_after(obj, self.context)
        return self.context['_balance_before_by_loan'][str(obj.loan_id)].get(obj.id)

    def get_balance_after(self, obj):
        return _payment_balance_after(obj, self.context)


class PaymentCreateSerializer(serializers.ModelSerializer):
    """Create payment."""
    class Meta:
        model = Payment
        fields = ['loan', 'amount', 'type', 'scheduled_date', 'notes']


class TrusteeStatementFeeSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=120, trim_whitespace=True)
    amount = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0.01"))
    date = serializers.DateField()


class TrusteeStatementSerializer(serializers.Serializer):
    fees = TrusteeStatementFeeSerializer(many=True, required=False, allow_empty=True)


class CustomerLoanPaymentSerializer(serializers.ModelSerializer):
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    method = serializers.SerializerMethodField()
    balance_before = serializers.SerializerMethodField()
    balance_after = serializers.SerializerMethodField()
    original_amount = serializers.SerializerMethodField()
    is_deferral_fee = serializers.SerializerMethodField()
    can_defer = serializers.SerializerMethodField()
    is_collection_failure_extra = serializers.SerializerMethodField()
    instruction_send_at = serializers.SerializerMethodField()
    projected_interest = serializers.SerializerMethodField()
    projected_principal = serializers.SerializerMethodField()
    projected_cash_principal = serializers.SerializerMethodField()
    projected_financed_brokerage = serializers.SerializerMethodField()
    projected_fees = serializers.SerializerMethodField()

    class Meta:
        model = Payment
        fields = [
            'id',
            'amount',
            'original_amount',
            'type',
            'status',
            'status_display',
            'scheduled_date',
            'original_date',
            'instruction_send_at',
            'processed_at',
            'failure_reason',
            'reference',
            'method',
            'balance_before',
            'balance_after',
            'is_deferral_fee',
            'can_defer',
            'is_collection_failure_extra',
            'projected_interest',
            'projected_principal',
            'projected_cash_principal',
            'projected_financed_brokerage',
            'projected_fees',
            'notes',
        ]

    def get_original_amount(self, obj):
        """Installment amount before the current edit session (defaults to amount)."""
        return obj.amount

    def get_method(self, obj):
        if obj.loan.collection_mode == 'interac' and obj.status in ('scheduled', 'unscheduled'):
            return 'Interac e-Transfer'
        return obj.get_type_display()

    def get_can_defer(self, obj):
        from .services import LoanService
        return (
            obj.loan.status in ('pending_signature', 'pending_id', 'pending', 'pending_funding', 'active', 'defaulted')
            and obj.status == 'scheduled'
            and obj.scheduled_date >= timezone.localdate()
            and not LoanService.is_non_installment_fee_payment(obj)
            and not obj.collection_attempts.filter(status__in=('processing', 'completed')).exists()
        )

    def get_is_deferral_fee(self, obj):
        from .services import LoanService
        return LoanService.is_deferral_fee_payment(obj)

    def get_is_collection_failure_extra(self, obj):
        from .services import LoanService
        return LoanService.is_collection_failure_extra_payment(obj)

    def get_instruction_send_at(self, obj):
        from .business_calendar import instruction_send_at as send_at

        if not obj.scheduled_date or obj.loan.collection_mode == 'interac':
            return None
        return send_at(obj.scheduled_date).isoformat()

    def get_balance_before(self, obj):
        _payment_balance_after(obj, self.context)
        return self.context['_balance_before_by_loan'][str(obj.loan_id)].get(obj.id)

    def get_balance_after(self, obj):
        # Flat-interest loans: open rows continue the daily-payoff running
        # total (what this debit would leave owing). Legacy loans and closed
        # rows keep the recorded schedule balance.
        from .services import LoanService
        if obj.status in ('scheduled', 'pending', 'unscheduled') and LoanService.uses_initial_balance_interest(obj.loan):
            projected = self._projection(obj).get('balance_after')
            if projected is not None:
                return Decimal(projected)
        return _payment_balance_after(obj, self.context)

    def _projection(self, obj):
        from .services import LoanService

        cache = self.context.setdefault('_projected_allocations_by_loan', {})
        loan_key = str(obj.loan_id)
        if loan_key not in cache:
            cache[loan_key] = LoanService.projected_open_payment_allocations(obj.loan)
        return cache[loan_key].get(str(obj.pk), {})

    def get_projected_interest(self, obj):
        return self._projection(obj).get('interest')

    def get_projected_principal(self, obj):
        return self._projection(obj).get('principal')

    def get_projected_cash_principal(self, obj):
        return self._projection(obj).get('cash_principal')

    def get_projected_financed_brokerage(self, obj):
        return self._projection(obj).get('financed_brokerage')

    def get_projected_fees(self, obj):
        return self._projection(obj).get('fees')


class FundedPaymentSerializer(serializers.ModelSerializer):
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    method_display = serializers.CharField(source='get_method_display', read_only=True)

    class Meta:
        model = FundedPayment
        fields = [
            'id',
            'loan',
            'amount',
            'method',
            'method_display',
            'status',
            'status_display',
            'reference',
            'processor_transaction_id', 'processor',
            'zum_status',
            'destination_snapshot',
            'collections_account_snapshot',
            'initiated_by',
            'initiated_at',
            'completed_at',
            'failure_reason',
            'notes',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'processor_transaction_id', 'processor',
            'zum_status',
            'destination_snapshot',
            'collections_account_snapshot',
            'initiated_by',
            'initiated_at',
            'completed_at',
            'created_at',
            'updated_at',
        ]


class CollectionPaymentSerializer(serializers.ModelSerializer):
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = CollectionPayment
        fields = [
            'id',
            'loan',
            'payment',
            'processor_transaction_id', 'processor',
            'amount',
            'status',
            'status_display',
            'zum_status',
            'account_snapshot',
            'initiated_at',
            'initiated_by',
            'settlement_due_at',
            'settled_at',
            'failure_reason',
            'event_history',
            'created_at',
            'updated_at',
        ]
        read_only_fields = fields


class CollectionExportRowSerializer(serializers.Serializer):
    id = serializers.UUIDField(allow_null=True)
    loan_id = serializers.UUIDField()
    customer_id = serializers.UUIDField()
    customer_name = serializers.CharField()
    customer_email = serializers.CharField(allow_blank=True)
    customer_phone = serializers.CharField(allow_blank=True)
    customer_source = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    is_arrive = serializers.BooleanField(required=False, default=False)
    reason = serializers.CharField(allow_blank=True, allow_null=True)
    missed_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        allow_null=True,
    )
    balance = serializers.DecimalField(max_digits=10, decimal_places=2)
    returned_at = serializers.DateTimeField(allow_null=True)
    status = serializers.CharField()
    is_problematic = serializers.BooleanField(required=False, default=False)
    risk_label = serializers.CharField(required=False, allow_blank=True)


class CollectionsAccountChangeAuditSerializer(serializers.ModelSerializer):
    class Meta:
        model = CollectionsAccountChangeAudit
        fields = [
            'id',
            'loan',
            'previous_account',
            'new_account',
            'changed_by',
            'changed_at',
            'failed_payment',
            'failure_reason',
        ]
        read_only_fields = fields


class WebhookEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = WebhookEvent
        fields = [
            'id',
            'processor_transaction_id', 'processor',
            'webhook_type',
            'event_name',
            'payload',
            'received_at',
            'processed_at',
        ]
        read_only_fields = fields


class CurrentApplicationSerializer(serializers.ModelSerializer):
    type_display = serializers.CharField(source='get_type_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    ai_decision_display = serializers.CharField(source='get_ai_decision_display', read_only=True)
    formula = LoanFormulaSerializer(read_only=True)
    contract_signed = serializers.BooleanField(read_only=True)
    government_id_required = serializers.BooleanField(read_only=True)
    has_government_id = serializers.BooleanField(read_only=True)
    collected_amount = serializers.SerializerMethodField()
    previous_loan = serializers.UUIDField(source='previous_loan_id', read_only=True, allow_null=True)
    disbursement_amount = serializers.SerializerMethodField()
    early_renewal = serializers.SerializerMethodField()

    class Meta:
        model = Loan
        fields = [
            'id',
            'type',
            'type_display',
            'status',
            'status_display',
            'ai_decision',
            'ai_decision_display',
            'formula',
            'principal',
            'fee',
            'total_amount',
            'balance',
            'collected_amount',
            'previous_loan',
            'renewal_payoff_amount',
            'disbursement_amount',
            'early_renewal',
            'is_active',
            'funded_at',
            'approved_at',
            'declined_at',
            'decline_reason',
            'contract_id',
            'contract_sent_at',
            'contract_signed',
            'contract_signed_at',
            'government_id_required',
            'has_government_id',
            'created_at',
            'updated_at',
        ]

    def get_collected_amount(self, obj):
        return _loan_collected_amount(obj)

    def get_disbursement_amount(self, obj):
        return _loan_disbursement_amount(obj)

    def get_early_renewal(self, obj):
        return _loan_early_renewal(obj)


class AccountingBalanceMixin:
    def get_balance(self, obj):
        # Keep the contractual schedule balance distinct from the early-payoff
        # quote. Consumers already receive payoff_today as its own field.
        return obj.balance


class CustomerLoanDetailSerializer(AccountingBalanceMixin, serializers.ModelSerializer):
    can_approve_without_ibv = serializers.SerializerMethodField()
    ibv_skipped_at = serializers.DateTimeField(read_only=True)

    def get_can_approve_without_ibv(self, loan):
        from loans.ibv_policy import policy_for
        return policy_for(loan) != 'mandatory'

    balance = serializers.SerializerMethodField()
    scheduled_balance = serializers.DecimalField(source='balance', max_digits=12, decimal_places=2, read_only=True)
    collection_mode = serializers.CharField(read_only=True)
    amount = serializers.DecimalField(source='total_amount', max_digits=10, decimal_places=2, read_only=True)
    collected_amount = serializers.SerializerMethodField()
    collectedAmount = serializers.SerializerMethodField(method_name='get_collected_amount')
    funded_at = serializers.SerializerMethodField()
    fundedAt = serializers.SerializerMethodField(method_name='get_funded_at')
    frequency = serializers.SerializerMethodField()
    twice_monthly_days = serializers.SerializerMethodField()
    paymentSchedule = CustomerLoanPaymentSerializer(source='payments', many=True, read_only=True)
    type_display = serializers.CharField(source='get_type_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    ai_decision_display = serializers.CharField(source='get_ai_decision_display', read_only=True)
    contract_signed = serializers.BooleanField(read_only=True)
    government_id_required = serializers.BooleanField(read_only=True)
    has_government_id = serializers.BooleanField(read_only=True)
    holiday_warnings = serializers.SerializerMethodField()
    payoff_today = serializers.SerializerMethodField()
    unused_daily_interest = serializers.SerializerMethodField()
    previous_loan = serializers.UUIDField(source='previous_loan_id', read_only=True, allow_null=True)
    disbursement_amount = serializers.SerializerMethodField()
    early_renewal = serializers.SerializerMethodField()

    class Meta:
        model = Loan
        fields = [
            'id', 'can_approve_without_ibv', 'ibv_skipped_at',
            'type',
            'type_display',
            'status',
            'status_display',
            'ai_decision',
            'ai_decision_display',
            'is_active',
            'amount',
            'principal',
            'fee',
            'balance',
            'scheduled_balance',
            'collected_amount',
            'collectedAmount',
            'previous_loan',
            'renewal_payoff_amount',
            'disbursement_amount',
            'early_renewal',
            'funded_at',
            'fundedAt',
            'frequency',
            'twice_monthly_days',
            'contract_signed',
            'contract_signed_at',
            'contract_sent_at',
            'government_id_required',
            'has_government_id',
            'declined_at',
            'decline_reason',
            'paymentSchedule', 'collection_mode',
            'holiday_warnings',
            'payoff_today',
            'unused_daily_interest',
            'created_at',
            'updated_at',
        ]

    def get_collected_amount(self, obj):
        return _loan_collected_amount(obj)

    def get_funded_at(self, obj):
        return obj.funded_at.isoformat() if obj.funded_at else None

    def get_frequency(self, obj):
        from loans.services import LoanService

        return LoanService.schedule_frequency_key(obj)

    def get_twice_monthly_days(self, obj):
        if obj.twice_monthly_day_1 and obj.twice_monthly_day_2:
            return [obj.twice_monthly_day_1, obj.twice_monthly_day_2]
        return []

    def get_holiday_warnings(self, obj):
        return _loan_holiday_warnings(obj)

    def _payoff_today_pair(self, obj):
        from .services import LoanService

        cache = self.context.setdefault('_payoff_today_by_loan', {})
        loan_key = str(obj.id)
        if loan_key not in cache:
            if not obj.funded_at:
                cache[loan_key] = (None, None)
            else:
                cache[loan_key] = LoanService.payoff_today_amount(obj)
        return cache[loan_key]

    def get_payoff_today(self, obj):
        payoff, _unused = self._payoff_today_pair(obj)
        return payoff

    def get_unused_daily_interest(self, obj):
        _payoff, unused = self._payoff_today_pair(obj)
        return unused

    def get_disbursement_amount(self, obj):
        return _loan_disbursement_amount(obj)

    def get_early_renewal(self, obj):
        return _loan_early_renewal(obj)


class LoanSerializer(AccountingBalanceMixin, serializers.ModelSerializer):
    can_approve_without_ibv = serializers.SerializerMethodField()
    ibv_skipped_at = serializers.DateTimeField(read_only=True)

    def get_can_approve_without_ibv(self, loan):
        from loans.ibv_policy import policy_for
        return policy_for(loan) != 'mandatory'

    balance = serializers.SerializerMethodField()
    scheduled_balance = serializers.DecimalField(source='balance', max_digits=12, decimal_places=2, read_only=True)
    collection_mode = serializers.CharField(read_only=True)
    """Full loan serializer with nested data."""
    customer = CustomerSerializer(read_only=True)
    customer_id = serializers.UUIDField(write_only=True, source='customer.id', required=False)
    formula = LoanFormulaSerializer(read_only=True)
    bank_account = BankAccountSerializer(read_only=True)
    collections_account = BankAccountSerializer(read_only=True)
    payments = PaymentSerializer(many=True, read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    ai_decision_display = serializers.CharField(source='get_ai_decision_display', read_only=True)
    type_display = serializers.CharField(source='get_type_display', read_only=True)
    contract_signed = serializers.BooleanField(read_only=True)
    government_id_required = serializers.BooleanField(read_only=True)
    has_government_id = serializers.BooleanField(read_only=True)
    holiday_warnings = serializers.SerializerMethodField()
    previous_loan = serializers.UUIDField(source='previous_loan_id', read_only=True, allow_null=True)
    disbursement_amount = serializers.SerializerMethodField()
    early_renewal = serializers.SerializerMethodField()

    class Meta:
        model = Loan
        fields = [
            'id', 'customer', 'customer_id', 'can_approve_without_ibv', 'ibv_skipped_at',
            'type', 'type_display', 'principal', 'fee', 'total_amount', 'balance', 'scheduled_balance',
            'status', 'status_display', 'is_active', 'collection_mode',
            'ai_decision', 'ai_decision_display',
            'formula',
            'bank_account',
            'collections_account',
            'funding_method', 'funding_reference', 'funded_at',
            'funding_destination',
            'funding_destination_locked_at',
            'collections_account_locked_at',
            'contract_id', 'contract_sent_at', 'contract_signed', 'contract_signed_at',
            'government_id_required',
            'has_government_id',
            'approved_at', 'approved_by', 'declined_at', 'decline_reason',
            'notes', 'payments', 'holiday_warnings',
            'previous_loan', 'renewal_payoff_amount', 'disbursement_amount', 'early_renewal',
            'schedule_frequency', 'twice_monthly_day_1', 'twice_monthly_day_2',
            'created_at', 'updated_at'
        ]
        read_only_fields = [
            'id', 'total_amount', 'balance', 'funded_at',
            'funding_destination_locked_at',
            'collections_account_locked_at',
            'contract_sent_at', 'contract_signed_at',
            'approved_at', 'approved_by', 'declined_at',
            'created_at', 'updated_at'
        ]

    def get_holiday_warnings(self, obj):
        return _loan_holiday_warnings(obj)

    def get_disbursement_amount(self, obj):
        return _loan_disbursement_amount(obj)

    def get_early_renewal(self, obj):
        return _loan_early_renewal(obj)


class LoanListSerializer(AccountingBalanceMixin, serializers.ModelSerializer):
    balance = serializers.SerializerMethodField()
    """List serializer aligned with current loans page."""
    customer_name = serializers.SerializerMethodField()
    customer_email = serializers.EmailField(source='customer.email', read_only=True)
    customer_phone = serializers.CharField(source='customer.phone', read_only=True)
    customer_province = serializers.SerializerMethodField()
    customer_banking_verified = serializers.BooleanField(source='customer.banking_verified', read_only=True)
    customer_source = serializers.CharField(source='customer.source', read_only=True)
    is_arrive = serializers.SerializerMethodField()
    amount = serializers.DecimalField(source='total_amount', max_digits=10, decimal_places=2, read_only=True)
    formula = LoanFormulaSerializer(read_only=True)
    funded_date = serializers.SerializerMethodField()
    due_date = serializers.SerializerMethodField()
    collected_amount = serializers.SerializerMethodField()
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    ai_decision_display = serializers.CharField(source='get_ai_decision_display', read_only=True)
    ibv_status = serializers.SerializerMethodField()
    ibv_status_display = serializers.SerializerMethodField()
    contract_signed = serializers.SerializerMethodField()
    government_id_required = serializers.BooleanField(read_only=True)
    has_government_id = serializers.BooleanField(read_only=True)
    has_funding_failure = serializers.SerializerMethodField()
    funding_failure_reason = serializers.SerializerMethodField()

    class Meta:
        model = Loan
        fields = [
            'id',
            'customer_id',
            'customer_name',
            'customer_email',
            'customer_phone',
            'customer_province',
            'customer_banking_verified',
            'customer_source',
            'is_arrive',
            'type',
            'amount',
            'principal',
            'total_amount',
            'balance',
            'formula',
            'funded_date',
            'due_date',
            'collected_amount',
            'status',
            'status_display',
            'ai_decision',
            'ai_decision_display',
            'ibv_status',
            'ibv_status_display',
            'contract_signed',
            'contract_signed_at',
            'government_id_required',
            'has_government_id',
            'is_active',
            'decline_reason',
            'has_funding_failure',
            'funding_failure_reason',
            'created_at',
        ]

    def get_customer_name(self, obj):
        return getattr(obj.customer, 'full_name', None) or f"{obj.customer.first_name} {obj.customer.last_name}".strip()

    def get_customer_province(self, obj):
        return getattr(obj.customer, 'province', None)

    def get_is_arrive(self, obj):
        customer = obj.customer
        return bool(
            getattr(customer, 'source', None) == 'arrive'
            or getattr(customer, 'arrive_application_id', None)
        )

    def get_funded_date(self, obj):
        if not obj.funded_at:
            return None
        return obj.funded_at.date().isoformat()

    def get_due_date(self, obj):
        payment = obj.payments.order_by('-scheduled_date').first()
        if payment and payment.scheduled_date:
            return payment.scheduled_date.isoformat()
        return None

    def get_collected_amount(self, obj):
        return _loan_collected_amount(obj)

    def get_ibv_status(self, obj):
        return 'completed' if obj.customer.banking_verified else 'pending'

    def get_ibv_status_display(self, obj):
        return 'IBV Completed' if obj.customer.banking_verified else 'Pending IBV'

    def get_contract_signed(self, obj):
        return bool(obj.contract_signed_at or obj.contracts.filter(status='signed').exists())

    def get_has_funding_failure(self, obj):
        # Only surface on loans still awaiting funding (not after a later success).
        if obj.status != 'pending_funding':
            return False
        status_value = getattr(obj, 'funding_failure_status', None)
        reason = getattr(obj, 'funding_failure_reason', None)
        return bool(status_value or reason)

    def get_funding_failure_reason(self, obj):
        if obj.status != 'pending_funding':
            return None
        reason = getattr(obj, 'funding_failure_reason', None)
        status_value = getattr(obj, 'funding_failure_status', None)
        if reason:
            return reason
        if status_value:
            return str(status_value).capitalize()
        return None


class LoanCreateSerializer(serializers.ModelSerializer):
    """Create loan."""
    class Meta:
        model = Loan
        fields = ['customer', 'type', 'principal', 'fee', 'bank_account', 'notes', 'formula']

    @transaction.atomic
    def create(self, validated_data):
        from accounts.models import Customer
        from .services import LoanService

        customer = validated_data['customer']
        Customer.objects.select_for_update().get(pk=customer.pk)
        if customer.loans.filter(status__in=LoanService.BLOCKING_APPLICATION_STATUSES).exists():
            raise serializers.ValidationError({
                'customer': 'This customer already has an open loan or application. Use the renewal or refinance action when eligible.'
            })
        principal = validated_data.get('principal', 0)
        fee = validated_data.get('fee', 0)
        validated_data['total_amount'] = principal + fee
        validated_data['balance'] = principal + fee
        customer = validated_data.get('customer')
        if customer and not validated_data.get('status'):
            if not customer.banking_verified:
                validated_data['status'] = 'ibv_pending'
            elif not customer.contract_completed:
                validated_data['status'] = 'pending_signature'
            else:
                from accounts.models import CustomerDocument
                has_id = CustomerDocument.objects.filter(
                    customer=customer,
                    document_type=CustomerDocument.TYPE_GOVERNMENT_ID,
                ).exists()
                validated_data['status'] = 'pending' if has_id else 'pending_id'
        return super().create(validated_data)


class LoanStateEventSerializer(serializers.ModelSerializer):
    event_type_display = serializers.CharField(source='get_event_type_display', read_only=True)
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = LoanStateEvent
        fields = [
            'id',
            'event_type',
            'event_type_display',
            'previous_status',
            'new_status',
            'notes',
            'created_at',
            'created_by',
            'created_by_name',
        ]

    def get_created_by_name(self, obj):
        if obj.created_by:
            return getattr(obj.created_by, 'full_name', None) or getattr(obj.created_by, 'email', None)
        return None


class LoanReactivateSerializer(serializers.Serializer):
    notes = serializers.CharField(required=False, allow_blank=True)
    start_date = serializers.DateField()
    frequency = serializers.ChoiceField(
        choices=['weekly', 'bi-weekly', 'monthly', 'twice-monthly']
    )
    payment_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.01'),
    )
    month_days = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=31),
        required=False,
        allow_empty=True,
    )

    def validate(self, attrs):
        if attrs.get('start_date') and attrs['start_date'] < timezone.localdate():
            raise serializers.ValidationError({
                'start_date': 'Start date cannot be earlier than today.'
            })
        if attrs.get('frequency') != 'twice-monthly':
            return attrs
        days = attrs.get('month_days') or []
        unique = []
        for day in days:
            if day not in unique:
                unique.append(day)
        if len(unique) != 2:
            raise serializers.ValidationError({
                'month_days': 'Twice a month requires two different days of the current month (1–31).'
            })
        attrs['month_days'] = sorted(unique)
        return attrs


# ----- Action Serializers -----

class LoanApproveSerializer(serializers.Serializer):
    """Approve loan."""
    bank_account_id = serializers.UUIDField(required=False)
    collections_account_id = serializers.UUIDField(required=False)


class LoanDeclineSerializer(serializers.Serializer):
    """Decline loan with a fixed reason label (+ optional staff comment)."""

    ALLOWED_REASONS = (
        'too many loans',
        'already rejected',
        'no job',
        'too many NSF',
        'in collection',
        'see comments',
        'no capacity',
        'loan already in progress',
        'stopped payments',
        'new bank account',
        'new job',
        'Unacceptable bank',
        'Unsupported bank',
        'withdrawal all',
    )

    reason = serializers.ChoiceField(choices=[(r, r) for r in ALLOWED_REASONS])
    comment = serializers.CharField(required=False, allow_blank=True, max_length=2000)


class LoanAmountUpdateSerializer(serializers.Serializer):
    """Update approved loan principal before funding."""
    principal = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal('0.01'))
    notes = serializers.CharField(required=False, allow_blank=True)


class LoanScheduleAdjustSerializer(serializers.Serializer):
    """Reprice and replace the scheduled repayment calendar."""
    calculation_mode = serializers.ChoiceField(
        choices=['payment_amount', 'number_of_payments'],
        required=False,
        default='payment_amount',
    )
    payment_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.01'),
        required=False,
    )
    number_of_payments = serializers.IntegerField(
        min_value=1,
        max_value=260,
        required=False,
    )
    frequency = serializers.ChoiceField(
        choices=['weekly', 'bi-weekly', 'monthly', 'twice-monthly']
    )
    start_date = serializers.DateField()
    month_days = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=31),
        required=False,
        allow_empty=True,
    )
    notes = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        if attrs.get('start_date') and attrs['start_date'] < timezone.localdate():
            raise serializers.ValidationError({
                'start_date': 'Start date cannot be earlier than today.'
            })
        mode = attrs.get('calculation_mode') or 'payment_amount'
        if mode == 'payment_amount' and attrs.get('payment_amount') is None:
            raise serializers.ValidationError({
                'payment_amount': 'Payment amount is required when adjusting by amount.'
            })
        if mode == 'number_of_payments' and attrs.get('number_of_payments') is None:
            raise serializers.ValidationError({
                'number_of_payments': 'Number of payments is required when adjusting by payment count.'
            })
        if attrs.get('frequency') == 'twice-monthly':
            days = attrs.get('month_days') or []
            unique = []
            for day in days:
                if day not in unique:
                    unique.append(day)
            if len(unique) != 2:
                raise serializers.ValidationError({
                    'month_days': 'Twice a month requires two different days of the current month (1–31).'
                })
            attrs['month_days'] = sorted(unique)
        else:
            attrs['month_days'] = None
        return attrs


class PaymentScheduleItemUpdateSerializer(serializers.Serializer):
    """Edit a single open installment (date and/or amount)."""
    scheduled_date = serializers.DateField(required=False)
    amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.01'),
        required=False,
    )

    def validate(self, attrs):
        if attrs.get('scheduled_date') is None and attrs.get('amount') is None:
            raise serializers.ValidationError(
                'Provide scheduled_date and/or amount to update.'
            )
        return attrs


class PaymentDeferSerializer(serializers.Serializer):
    """Body is optional; defer always creates a scheduled $35 fee payment."""


class PaymentMarkPaidSerializer(serializers.Serializer):
    """Mark a $35 deferral-fee payment as paid."""
    method = serializers.ChoiceField(
        choices=['etransfer', 'manual'],
        required=False,
        default='etransfer',
    )
    reference = serializers.CharField(required=False, allow_blank=True)


class LoanFundSerializer(serializers.Serializer):
    method = serializers.ChoiceField(choices=['etransfer', 'eft', 'card_issuance'])
    reference = serializers.CharField(required=False, allow_blank=True, max_length=100)
    funding_destination = serializers.DictField(required=False)
    collections_account_id = serializers.UUIDField(required=False)
    schedule_confirmed = serializers.BooleanField(required=True)
    override_confirmed = serializers.BooleanField(required=False, default=False)

    def validate_schedule_confirmed(self, value):
        if not value:
            raise serializers.ValidationError(
                'Schedule must be confirmed before funding.'
            )
        return value


class LoanFundingConfigurationSerializer(serializers.Serializer):
    emt_email = serializers.EmailField(required=False)
    emt_source = serializers.ChoiceField(
        choices=['application', 'flinks'],
        required=False,
    )
    eft_bank_account_id = serializers.UUIDField(required=False)
    collections_account_id = serializers.UUIDField(required=False)


class RecordPaymentSerializer(serializers.Serializer):
    """Record a received Interac payment."""
    amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.01'),
    )
    type = serializers.ChoiceField(choices=['manual', 'etransfer'], default='etransfer')
    received_date = serializers.DateField(required=False)
    reference = serializers.CharField(required=False, max_length=100, allow_blank=True)
    notes = serializers.CharField(required=False, allow_blank=True)

    def validate_received_date(self, value):
        from .services import LoanService

        try:
            return LoanService.normalize_received_payment_date(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))


class ApplyRebateSerializer(serializers.Serializer):
    """Staff credit against the remaining balance (NSF discount or similar)."""
    amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.01'),
    )
    reason = serializers.ChoiceField(
        choices=['nsf_discount', 'courtesy', 'other'],
        default='nsf_discount',
    )
    applied_date = serializers.DateField(required=False)
    notes = serializers.CharField(required=False, allow_blank=True)


class RecordedPaymentUpdateSerializer(serializers.Serializer):
    """Correct a staff-recorded Interac/manual payment."""
    amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.01'),
        required=False,
    )
    received_date = serializers.DateField(required=False)

    def validate(self, attrs):
        if attrs.get('amount') is None and attrs.get('received_date') is None:
            raise serializers.ValidationError(
                'Provide amount and/or received_date to update.'
            )
        return attrs


class CollectionInitiateSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=10, decimal_places=2)
    payment_id = serializers.UUIDField(required=False)


class CollectionsAccountUpdateSerializer(serializers.Serializer):
    bank_account_id = serializers.UUIDField(required=True)
    failed_payment_id = serializers.UUIDField(required=True)


class BankHolidaySerializer(serializers.ModelSerializer):
    year = serializers.IntegerField(read_only=True)

    class Meta:
        model = BankHoliday
        fields = ['id', 'date', 'name', 'year', 'created_at', 'updated_at']
        read_only_fields = ['id', 'year', 'created_at', 'updated_at']


class BankHolidayUploadRowSerializer(serializers.Serializer):
    """Upload rows may repeat a date that is already on the calendar."""

    date = serializers.DateField()
    name = serializers.CharField(max_length=255, trim_whitespace=True)


class BankHolidayUploadSerializer(serializers.Serializer):
    holidays = BankHolidayUploadRowSerializer(many=True)


class CollectionSettingsSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(choices=['manual', 'after_missed'])
    missed_count = serializers.IntegerField(min_value=1, max_value=20, required=False)


class LendingSettingsSerializer(serializers.Serializer):
    require_government_id = serializers.BooleanField(required=False)
    nsf_fee_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.00'),
    )
    brokerage_percent = serializers.DecimalField(
        max_digits=6,
        decimal_places=2,
        min_value=Decimal('0.00'),
        max_value=Decimal('100.00'),
    )
    interest_percent = serializers.DecimalField(
        max_digits=6,
        decimal_places=2,
        min_value=Decimal('0.00'),
        max_value=Decimal('100.00'),
    )
    payment_application_order = serializers.ChoiceField(
        choices=['fees_interest_first', 'principal_first'],
        required=False,
    )
    applications_ibv_policy = serializers.ChoiceField(choices=['mandatory', 'optional', 'not_required'], required=False)
    renewal_ibv_policy = serializers.ChoiceField(choices=['mandatory', 'optional'], required=False)
    renewals_enabled = serializers.BooleanField(required=False)
    renewal_max_remaining_payments = serializers.IntegerField(
        min_value=1,
        max_value=2,
        required=False,
    )
    renewal_min_repayment_percent = serializers.DecimalField(
        max_digits=6,
        decimal_places=2,
        min_value=Decimal('1.00'),
        max_value=Decimal('100.00'),
        required=False,
    )
    renewal_min_cash_brokerage_repayment_percent = serializers.DecimalField(
        max_digits=6,
        decimal_places=2,
        min_value=Decimal('0.00'),
        max_value=Decimal('100.00'),
        required=False,
    )
    renewal_stop_payment_policy = serializers.ChoiceField(
        choices=['block', 'allow'],
        required=False,
    )
    renewal_history_scope = serializers.ChoiceField(
        choices=['current_loan', 'all_loans'],
        required=False,
    )
    renewal_processing_policy = serializers.ChoiceField(
        choices=['block', 'allow'],
        required=False,
    )
    renewal_rule_operators = serializers.DictField(
        child=serializers.ChoiceField(choices=['and', 'or']),
        required=False,
    )

    def validate_renewal_rule_operators(self, value):
        from loans.renewal import RENEWAL_RULES, normalize_rule_operators

        unknown = set(value) - {key for key, _label in RENEWAL_RULES[1:]}
        if unknown:
            raise serializers.ValidationError(f'Unknown renewal rules: {", ".join(sorted(unknown))}.')
        return normalize_rule_operators(value)
